"""
Injury report ingestion, with practice participation.

**A departure from the build spec, and why.**

The spec asks for DNP/LP/FP across Wednesday, Thursday and Friday, on the
grounds that the three-day trajectory predicts availability and effectiveness
far better than the Friday game designation alone. That reasoning is right.
The data to do it retrospectively does not exist in nflverse: the injuries
release carries exactly one row per player per week — a single
`practice_status` and a single `report_status`, with zero player-weeks having
more than one row across all of 2025.

So the three-day series cannot be backfilled. It can be *built*, the same way
closing lines are: by snapshotting the feed ourselves as the week progresses.
The NFL injury report is republished each practice day, and nflverse tracks
it, so polling Wednesday, Thursday and Friday and storing each observation
reconstructs the progression going forward.

That means:

  - Going forward, a full Wed/Thu/Fri trajectory per player, from our own
    snapshots.
  - Historically, only the final weekly status. Any backtest that uses a
    practice-trajectory feature is therefore limited to the period after we
    started capturing, and `InjurySnapshot.observed_at` makes that boundary
    explicit rather than implicit.

The alternative — treating the single weekly value as if it were Friday's and
inventing the other two days — would produce a feature that looks right,
backtests well, and means nothing. The table below stores what was actually
observed and when.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone

from sqlalchemy.orm import Session

from core.models import InjurySnapshot
from nfl.teams import canonical_code

logger = logging.getLogger(__name__)

# Practice participation, normalised. Ordered worst to best so the trajectory
# can be compared numerically.
DNP = "DNP"
LIMITED = "LP"
FULL = "FP"
PRACTICE_RANK = {DNP: 0, LIMITED: 1, FULL: 2}

_PRACTICE_MAP = {
    "did not participate in practice": DNP,
    "limited participation in practice": LIMITED,
    "full participation in practice": FULL,
}

# Game-day designation.
OUT = "Out"
DOUBTFUL = "Doubtful"
QUESTIONABLE = "Questionable"
ACTIVE = "Active"

_REPORT_MAP = {
    "out": OUT,
    "doubtful": DOUBTFUL,
    "questionable": QUESTIONABLE,
    "": ACTIVE,
}

# Rough availability priors by designation. Used only as a starting point —
# once we have graded outcomes these get fitted, and until then any projection
# leaning on them is flagged provisional.
PLAY_PROBABILITY_PRIOR = {
    OUT: 0.0,
    DOUBTFUL: 0.06,
    QUESTIONABLE: 0.72,
    ACTIVE: 0.98,
}


def normalise_practice(raw: str | None) -> str | None:
    if not raw:
        return None
    return _PRACTICE_MAP.get(raw.strip().lower())


def normalise_report(raw: str | None) -> str:
    return _REPORT_MAP.get((raw or "").strip().lower(), ACTIVE)


def practice_day(observed: date) -> str | None:
    """
    Which practice day an observation belongs to.

    Monday and Tuesday are walk-throughs or off days and are not part of the
    Wed-Fri report cycle; Saturday/Sunday observations are final updates and
    are filed under Friday so a week always has at most three slots.
    """
    weekday = observed.weekday()  # Mon=0
    if weekday == 2:
        return "wed"
    if weekday == 3:
        return "thu"
    if weekday in (4, 5, 6):
        return "fri"
    return None


def ingest_week(
    session: Session,
    rows: list[dict],
    *,
    season: int,
    week: int,
    observed_at: datetime | None = None,
) -> int:
    """
    Store one observation of the injury report for a given week.

    Append-only by design: calling this on Wednesday, Thursday and Friday
    produces three rows per player, which is exactly the trajectory the model
    wants. Re-running on the same day is deduplicated on
    (season, week, gsis_id, practice_day) so a retried job does not inflate
    the series.
    """
    observed_at = observed_at or datetime.now(timezone.utc)
    day = practice_day(observed_at.date())
    written = 0

    for row in rows:
        if _as_int(row.get("season")) != season or _as_int(row.get("week")) != week:
            continue
        gsis = (row.get("gsis_id") or "").strip()
        if not gsis:
            continue

        existing = session.query(InjurySnapshot).filter_by(
            season=season, week=week, gsis_id=gsis, practice_day=day,
        ).one_or_none()
        if existing is None:
            existing = InjurySnapshot(
                season=season, week=week, gsis_id=gsis, practice_day=day
            )
            session.add(existing)

        existing.team = canonical_code(row.get("team"))
        existing.player_name = (row.get("full_name") or "").strip() or None
        existing.position = (row.get("position") or "").strip() or None
        existing.report_status = normalise_report(row.get("report_status"))
        existing.practice_status = normalise_practice(row.get("practice_status"))
        existing.primary_injury = (row.get("report_primary_injury") or "").strip() or None
        existing.secondary_injury = (
            row.get("report_secondary_injury") or "").strip() or None
        existing.observed_at = observed_at
        written += 1

    session.flush()
    logger.info(
        "ingested %d injury rows for %s week %s (practice day: %s)",
        written, season, week, day or "off-cycle",
    )
    return written


def trajectory(snapshots: list[InjurySnapshot]) -> dict:
    """
    Collapse a player's week of snapshots into trajectory features.

    `practice_trend` is the signal the spec is really after: a player who goes
    DNP -> LP -> FP is trending toward playing a normal workload, while
    FP -> LP -> DNP is trending the other way, and both read as the same
    "Questionable" on Friday.

    `days_observed` is reported so a consumer can tell a genuine three-day
    trajectory from a single backfilled weekly value. A feature built on one
    observation is not the same feature, and the model should not pretend
    otherwise.
    """
    by_day = {s.practice_day: s for s in snapshots if s.practice_day}
    ordered = [by_day.get(d) for d in ("wed", "thu", "fri")]
    ranks = [
        PRACTICE_RANK.get(s.practice_status) if s and s.practice_status else None
        for s in ordered
    ]
    present = [r for r in ranks if r is not None]

    trend = None
    if len(present) >= 2:
        trend = present[-1] - present[0]

    latest = next((s for s in reversed(ordered) if s is not None), None)
    report = latest.report_status if latest else None

    return {
        "practice_wed": ranks[0],
        "practice_thu": ranks[1],
        "practice_fri": ranks[2],
        "practice_trend": trend,
        "practice_days_observed": len(present),
        "practice_min": min(present) if present else None,
        "report_status": report,
        "play_probability_prior": PLAY_PROBABILITY_PRIOR.get(report)
        if report else None,
        # True only when we have a real multi-day series; a single weekly
        # value cannot support a trajectory feature and says so.
        "trajectory_is_complete": len(present) >= 2,
    }


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
