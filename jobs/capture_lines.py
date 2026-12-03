"""
Line snapshotting job.

Three schedules, all Railway cron, tuned to the credit budget:

    periodic   every 4h Tue-Sat, hourly Sunday  — routine movement
    closing    every 15m inside a kickoff window — the CLV benchmark
    props      once Thursday, once Sunday morning — the expensive path

The per-event prop endpoint bills per market per event, so a five-market
sweep of a 14-game slate costs 70 credits. Polling it hourly would burn the
monthly tier in days, which is why props are scheduled deliberately rather
than refreshed on a timer.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from core.config import NFL
from core.credits import BudgetExceeded
from core.db import session_scope
from core.models import Game
from core.odds_client import OddsClient, OddsApiError
from core.snapshots import CLOSING, PERIODIC, PICK, parse_event_payload, \
    promote_closing_snapshots, record_snapshots

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("capture_lines")

# Games kicking off inside this window are in the closing-capture period.
CLOSING_WINDOW_MINUTES = 45


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sport", default=NFL)
    ap.add_argument("--mode", choices=["periodic", "closing"], default="periodic")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    with session_scope() as session:
        client = OddsClient(session)
        try:
            response = client.get_game_lines(args.sport)
        except BudgetExceeded as exc:
            logger.error("%s", exc)
            return 2
        except OddsApiError as exc:
            logger.error("odds fetch failed: %s", exc)
            return 1

        snapshot_type = CLOSING if args.mode == "closing" else PERIODIC
        written = 0
        for event in response.data or []:
            game = session.execute(
                select(Game).where(
                    Game.sport == args.sport,
                    Game.odds_event_id == event.get("id"),
                )
            ).scalar_one_or_none()
            rows = parse_event_payload(event, book_filter="draftkings")
            if not rows:
                continue
            record_snapshots(
                session, sport=args.sport, odds_event_id=event["id"], rows=rows,
                snapshot_type=snapshot_type, game=game,
                api_call_id=response.call_id, captured_at=now,
            )
            written += len(rows)

        if args.mode == "closing":
            # Promote the latest pre-kickoff snapshot for games about to start.
            soon = session.execute(
                select(Game).where(
                    Game.sport == args.sport,
                    Game.kickoff_utc.isnot(None),
                    Game.kickoff_utc <= now + timedelta(minutes=CLOSING_WINDOW_MINUTES),
                    Game.kickoff_utc >= now - timedelta(hours=1),
                )
            ).scalars().all()
            for game in soon:
                promote_closing_snapshots(session, sport=args.sport, game=game)

        logger.info("captured %d snapshots (%s), %d credits, %d remaining",
                    written, snapshot_type, response.credits_charged,
                    response.budget.remaining if response.budget else -1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
