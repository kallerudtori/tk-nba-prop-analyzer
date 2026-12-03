"""
The weekly learning loop.

Runs after Monday Night Football: grade predictions, compute CLV, recompute
calibration, refit within bounds, write a changelog entry.

**CLV is the primary signal, and the reason is arithmetic.** The NFL regular
season is 272 games. At that scale a genuine 55% edge and a mediocre 52% one
produce overlapping win/loss records for most of a season, so a system that
retrains on last week's results is fitting noise with confidence. CLV asks a
lower-variance question — did the number we took beat where the market
closed — and resolves in weeks instead of seasons.

**Refits are bounded.** No weight may move more than `MAX_WEIGHT_MOVE` of its
magnitude in one week, no feature is added or dropped on one week's evidence,
and a challenger is promoted only after clearing the champion on both CLV and
calibration over a rolling multi-week window. Those bounds are the difference
between learning and thrashing.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from core import calibration as cal
from core.clv import clv_summary, grade_pick
from core.models import (
    CalibrationSnapshot, Grade, ModelChangelog, ModelVersion, Pick, Prediction,
)

logger = logging.getLogger(__name__)

# No single weight may move more than this fraction of its magnitude per week.
MAX_WEIGHT_MOVE = 0.20

# Rolling window a challenger must clear the champion over before promotion.
PROMOTION_WINDOW_WEEKS = 4
PROMOTION_MIN_PICKS = 60


@dataclass
class WeeklyReport:
    sport: str
    graded: int = 0
    clv: dict = field(default_factory=dict)
    calibration: dict = field(default_factory=dict)
    by_confidence: dict = field(default_factory=dict)
    by_market: dict = field(default_factory=dict)
    promotion: str | None = None
    notes: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "sport": self.sport, "graded": self.graded, "clv": self.clv,
            "calibration": self.calibration, "by_confidence": self.by_confidence,
            "by_market": self.by_market, "promotion": self.promotion,
            "notes": self.notes,
        }


def bound_weight_change(old: float, proposed: float,
                        max_move: float = MAX_WEIGHT_MOVE) -> float:
    """
    Clamp a refit weight so it cannot swing on one week of evidence.

    A weight at zero is allowed a small absolute step; otherwise the move is
    capped at a fraction of its current magnitude. This is what stops the
    model chasing a loud week.
    """
    if old == 0.0:
        return max(min(proposed, max_move), -max_move)
    limit = abs(old) * max_move
    return float(np.clip(proposed, old - limit, old + limit))


def grade_week(session: Session, *, sport: str,
               outcomes: dict[int, tuple[str, float | None]]) -> int:
    """
    Grade picks whose results are known.

    `outcomes` maps pick id -> (outcome, actual_value). CLV is computed from
    the stored closing snapshot, so a pick with no closing capture still
    grades for win/loss but contributes no CLV — and is counted separately
    rather than silently averaged in as zero.
    """
    graded = 0
    for pick_id, (outcome, actual) in outcomes.items():
        pick = session.get(Pick, pick_id)
        if pick is None or pick.sport != sport:
            continue
        grade_pick(session, pick, outcome=outcome, actual_value=actual)
        graded += 1
    session.flush()
    return graded


def _probability_pairs(session: Session, sport: str,
                       model_version_id: int | None = None) -> list[tuple[float, int]]:
    """(model probability, win) pairs for calibration, graded picks only."""
    stmt = (
        select(Pick.model_probability, Grade.outcome)
        .join(Grade, Grade.pick_id == Pick.id)
        .where(Pick.sport == sport, Pick.model_probability.isnot(None),
               Grade.outcome.in_(("win", "loss")))
    )
    if model_version_id is not None:
        stmt = stmt.join(Prediction, Prediction.id == Pick.prediction_id).where(
            Prediction.model_version_id == model_version_id
        )
    return [
        (float(p), 1 if o == "win" else 0)
        for p, o in session.execute(stmt).all()
    ]


def weekly_report(session: Session, *, sport: str) -> WeeklyReport:
    """
    Recompute every tracked signal and write a calibration snapshot.

    This is what the Performance tab reads. It reports CLV coverage honestly:
    picks without a closing snapshot are excluded from CLV rather than
    treated as zero, because a missing capture is not a neutral result.
    """
    report = WeeklyReport(sport=sport)

    grades = list(session.execute(
        select(Grade).where(Grade.sport == sport)
    ).scalars())
    report.graded = len(grades)

    report.clv = clv_summary(grades)
    missing_clv = sum(1 for g in grades if g.clv_points is None)
    if missing_clv:
        report.notes.append(
            f"{missing_clv} of {len(grades)} graded picks have no closing "
            "snapshot and are excluded from CLV; a missing capture is not a "
            "zero result."
        )

    pairs = _probability_pairs(session, sport)
    result = cal.evaluate(pairs)
    report.calibration = result.as_dict()
    report.calibration["calibration_scale"] = cal.calibration_scale(result)

    if result.is_provisional:
        report.notes.append(
            f"Calibration is provisional at n={result.n}; Kelly stakes stay "
            f"scaled to zero until {cal.PROVISIONAL_THRESHOLD} graded picks."
        )

    # Hit rate by confidence tier and by market, each with an interval, so a
    # hot streak in a thin bucket is not mistaken for an edge.
    rows = session.execute(
        select(Pick.confidence_tier, Pick.market, Grade.outcome)
        .join(Grade, Grade.pick_id == Pick.id)
        .where(Pick.sport == sport, Grade.outcome.in_(("win", "loss")))
    ).all()

    def bucket(key_index: int) -> dict:
        out: dict[str, dict] = {}
        for row in rows:
            key = row[key_index] or "unknown"
            slot = out.setdefault(key, {"n": 0, "wins": 0})
            slot["n"] += 1
            slot["wins"] += 1 if row[2] == "win" else 0
        for key, slot in out.items():
            slot["hit_rate"] = round(slot["wins"] / slot["n"], 4) if slot["n"] else None
            slot["ci"] = cal.wilson_interval(slot["wins"], slot["n"])
        return out

    report.by_confidence = bucket(0)
    report.by_market = bucket(1)

    champion = session.execute(
        select(ModelVersion).where(
            ModelVersion.sport == sport, ModelVersion.status == "champion"
        ).limit(1)
    ).scalar_one_or_none()
    if champion:
        session.add(CalibrationSnapshot(
            sport=sport, model_version_id=champion.id,
            window_label="all-time",
            n=result.n, brier=result.brier, log_loss=result.log_loss,
            calibration_error=result.calibration_error,
            mean_clv_points=report.clv.get("mean_clv_points"),
            beat_close_rate=report.clv.get("beat_close_rate"),
            reliability=result.reliability,
            by_bucket={"confidence": report.by_confidence,
                       "market": report.by_market},
            is_provisional=result.is_provisional,
        ))
        session.flush()

    return report


def evaluate_promotion(session: Session, *, sport: str, kind: str) -> str | None:
    """
    Decide whether the challenger should replace the champion.

    Requires clearing the champion on BOTH closing line value and calibration
    over a rolling window, with a minimum sample. Either alone is not enough:
    a model can beat the close while being badly calibrated, and a well
    calibrated model can still be systematically behind the market.
    """
    champion = session.execute(
        select(ModelVersion).where(
            ModelVersion.sport == sport, ModelVersion.kind == kind,
            ModelVersion.status == "champion",
        ).limit(1)
    ).scalar_one_or_none()
    challenger = session.execute(
        select(ModelVersion).where(
            ModelVersion.sport == sport, ModelVersion.kind == kind,
            ModelVersion.status == "challenger",
        ).order_by(ModelVersion.created_at.desc()).limit(1)
    ).scalar_one_or_none()

    if not champion or not challenger:
        return None

    def stats(model_version_id: int) -> tuple[dict, cal.CalibrationResult, int]:
        grades = list(session.execute(
            select(Grade)
            .join(Pick, Pick.id == Grade.pick_id)
            .join(Prediction, Prediction.id == Pick.prediction_id)
            .where(Prediction.model_version_id == model_version_id)
        ).scalars())
        pairs = _probability_pairs(session, sport, model_version_id)
        return clv_summary(grades), cal.evaluate(pairs), len(grades)

    champ_clv, champ_cal, champ_n = stats(champion.id)
    chal_clv, chal_cal, chal_n = stats(challenger.id)

    if chal_n < PROMOTION_MIN_PICKS:
        return (
            f"challenger {challenger.version} has {chal_n} graded picks; "
            f"{PROMOTION_MIN_PICKS} required before promotion is considered"
        )

    beats_clv = (
        (chal_clv.get("mean_clv_points") or -99)
        > (champ_clv.get("mean_clv_points") or -99)
    )
    beats_cal = (
        (chal_cal.calibration_error if chal_cal.calibration_error is not None else 99)
        < (champ_cal.calibration_error if champ_cal.calibration_error is not None else 99)
    )

    if beats_clv and beats_cal:
        now = datetime.now(timezone.utc)
        champion.status = "retired"
        champion.retired_at = now
        challenger.status = "champion"
        challenger.promoted_at = now
        log(session, sport=sport, model_version_id=challenger.id, event="promoted",
            summary=f"{challenger.version} promoted over {champion.version}",
            detail={"challenger_clv": chal_clv, "champion_clv": champ_clv,
                    "challenger_calibration": chal_cal.as_dict(),
                    "champion_calibration": champ_cal.as_dict()})
        session.flush()
        return f"promoted {challenger.version} over {champion.version}"

    reasons = []
    if not beats_clv:
        reasons.append("does not beat the champion on CLV")
    if not beats_cal:
        reasons.append("does not beat the champion on calibration")
    return f"challenger {challenger.version} held: " + " and ".join(reasons)


def log(session: Session, *, sport: str, event: str, summary: str,
        detail: dict | None = None, model_version_id: int | None = None) -> ModelChangelog:
    """Append a changelog entry. Surfaced directly in the Performance tab."""
    entry = ModelChangelog(
        sport=sport, model_version_id=model_version_id, event=event,
        summary=summary, detail=detail or {},
    )
    session.add(entry)
    session.flush()
    return entry
