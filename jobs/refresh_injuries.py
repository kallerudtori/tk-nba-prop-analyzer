"""
Injury refresh — Wednesday, Thursday and Friday.

Each run stores one observation per player, keyed by practice day. Three runs
reconstruct the Wed/Thu/Fri trajectory that nflverse does not publish
retrospectively (it collapses each week to a single value). This is the same
approach as closing-line capture: the history cannot be bought, so it is
built going forward.

    Wed/Thu/Fri 23:30 UTC   python -m jobs.refresh_injuries --season 2026 --week 14
"""
from __future__ import annotations

import argparse
import logging
import sys

from core.db import session_scope
from nfl import injuries, nflverse

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("refresh_injuries")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--season", type=int, required=True)
    ap.add_argument("--week", type=int, required=True)
    args = ap.parse_args()

    rows = nflverse.load_injuries(args.season, force=True)
    with session_scope() as session:
        written = injuries.ingest_week(
            session, rows, season=args.season, week=args.week
        )
    logger.info("stored %d injury observations for %s week %s",
                written, args.season, args.week)
    return 0


if __name__ == "__main__":
    sys.exit(main())
