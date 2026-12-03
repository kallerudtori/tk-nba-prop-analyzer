"""
Join prop projections to the market and generate picks.

Runs after jobs.project_week, and strictly after it: every projection it
reads was committed before any line was fetched, which is the anti-anchoring
guarantee the whole system is built on. This job never projects — it only
joins, prices and selects.

Unlike the game model, props MAY produce picks. The distinction is not
arbitrary: the game model was backtested over 4,630 games and found no edge,
so acting on it would be acting against evidence. The prop model has never
been backtested because no historical prop lines are cheaply available, so
there is no evidence either way — and a cold-start model with honestly
provisional confidence is allowed to suggest, as long as the label is literal
and the stake is zero.

    python -m jobs.prop_picks --season 2026 --week 14
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone

from sqlalchemy import select

from core.calibration import evaluate, calibration_scale
from core.config import NFL
from core.credits import BudgetExceeded
from core.db import session_scope
from core.models import Game, Grade, Pick, Prediction
from core.odds_client import OddsApiError, OddsClient
from core.picks import MarketQuote, build_pick, fair_probability
from core.snapshots import PICK, parse_event_payload, record_snapshots
from nfl.props import distributions, markets

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("prop_picks")

# Minimum probability edge over the de-vigged market before a prop is worth
# surfacing. Deliberately wide for a model with no track record: a narrow
# threshold on an unvalidated model produces volume, not edge.
MIN_PROB_EDGE = 0.06


def _calibration_scale(session) -> float:
    """
    Current prop-model calibration, which scales every Kelly stake.

    Zero until the model has enough graded predictions — Kelly on an
    unchecked model overbets badly, and the honest size for an unproven
    model is none.
    """
    pairs = [
        (float(p), 1 if o == "win" else 0)
        for p, o in session.execute(
            select(Pick.model_probability, Grade.outcome)
            .join(Grade, Grade.pick_id == Pick.id)
            .where(Pick.sport == NFL, Pick.market.like("player_%"),
                   Pick.model_probability.isnot(None),
                   Grade.outcome.in_(("win", "loss")))
        ).all()
    ]
    return calibration_scale(evaluate(pairs))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--season", type=int, required=True)
    ap.add_argument("--week", type=int, required=True)
    ap.add_argument("--max-events", type=int, default=16,
                    help="cap on events swept, to bound credit spend")
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would be fetched and spent, then stop")
    args = ap.parse_args()

    with session_scope() as session:
        games = session.execute(
            select(Game).where(
                Game.sport == NFL, Game.season == args.season,
                Game.week == args.week, Game.odds_event_id.isnot(None),
            ).order_by(Game.kickoff_utc).limit(args.max_events)
        ).scalars().all()

        if not games:
            logger.warning(
                "no games for %s week %s carry an odds_event_id; run "
                "jobs.project_week first so the slate is matched to the "
                "Odds API", args.season, args.week,
            )
            return 0

        cost = len(games) * markets.CREDITS_PER_EVENT
        logger.info("%d events x %d markets = %d credits",
                    len(games), markets.CREDITS_PER_EVENT, cost)
        if args.dry_run:
            return 0

        client = OddsClient(session)
        scale = _calibration_scale(session)
        if scale == 0.0:
            logger.info("prop model is uncalibrated; all stakes will be zero")

        total_picks = 0
        for game in games:
            try:
                response = client.get_event_odds(
                    NFL, game.odds_event_id, markets.MARKETS_PARAM
                )
            except BudgetExceeded as exc:
                logger.error("%s", exc)
                return 2
            except OddsApiError as exc:
                logger.warning("skipping %s: %s", game.source_game_id, exc)
                continue

            rows = parse_event_payload(response.data or {}, book_filter="draftkings")
            if not rows:
                continue
            snapshots = record_snapshots(
                session, sport=NFL, odds_event_id=game.odds_event_id,
                rows=rows, snapshot_type=PICK, game=game,
                api_call_id=response.call_id,
                captured_at=datetime.now(timezone.utc),
            )
            total_picks += _price_event(session, game, snapshots, scale)

        logger.info("created %d prop picks", total_picks)
    return 0


def _price_event(session, game, snapshots, calibration) -> int:
    """Price every stored projection for this game against the captured lines."""
    predictions = session.execute(
        select(Prediction).where(
            Prediction.game_id == game.id, Prediction.target == "prop"
        ).order_by(Prediction.created_at.desc())
    ).scalars().all()

    # Most recent projection per (player, stat); predictions are append-only.
    latest: dict[tuple, Prediction] = {}
    for pred in predictions:
        latest.setdefault((pred.subject, pred.stat), pred)

    by_coord: dict[tuple, list] = {}
    for snap in snapshots:
        by_coord.setdefault((snap.selection, snap.market), []).append(snap)

    created = 0
    for (player, stat), pred in latest.items():
        market_key = markets.STAT_TO_MARKET.get(stat)
        if not market_key:
            continue
        sides = by_coord.get((player, market_key))
        if not sides:
            continue

        dist_params = pred.distribution or {}
        family = dist_params.get("family")
        if not family:
            continue
        projection = distributions.build(stat, float(pred.projection))

        over = next((s for s in sides if s.side == "over"), None)
        under = next((s for s in sides if s.side == "under"), None)
        lineless = next((s for s in sides if s.side is None), None)

        for snap, side in ((over, "over"), (under, "under"), (lineless, None)):
            if snap is None or snap.price is None:
                continue

            if side is None:
                # Anytime TD: a yes/no market. P(at least one) is 1 - P(zero),
                # not P(> 0.0) against a line that does not exist.
                model_prob = 1.0 - projection.cdf(0)
                line = None
            else:
                if snap.line is None:
                    continue
                line = float(snap.line)
                p_over = projection.prob_over(line)
                model_prob = p_over if side == "over" else 1.0 - p_over

            opposite = under if side == "over" else (over if side == "under" else None)
            quote = MarketQuote(
                market=market_key, selection=player, side=side,
                line=line, price=snap.price, book=snap.book,
                opposite_price=opposite.price if opposite else None,
                snapshot_id=snap.id,
            )
            # De-vigged market probability. Without both sides we cannot
            # remove the margin, and comparing against the raw implied
            # probability would manufacture roughly half the vig as edge on
            # every single prop.
            fair = fair_probability(quote)
            if fair is None:
                continue
            if model_prob - fair < MIN_PROB_EDGE:
                continue      # no edge worth surfacing; most props end here

            pick = build_pick(
                session, prediction=pred, quote=quote,
                model_probability=model_prob,
                calibration_scale=calibration,
                thresholds={"prop": 0.0},   # edge gate already applied above
                is_provisional=True,
                force=True,
            )
            if pick:
                created += 1
    return created


if __name__ == "__main__":
    sys.exit(main())
