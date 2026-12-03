"""
Weekly grading job — runs after Monday Night Football.

Grades the week's picks, recomputes CLV and calibration, evaluates whether
the challenger has earned promotion, and writes a changelog entry.

Scheduled on Railway as a cron job rather than an in-process scheduler, so a
hung or crashed run cannot take the web service down with it:

    Tuesday 09:00 UTC   python -m jobs.weekly_grade --sport nfl
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from core.config import NFL
from core.db import session_scope
from core.learning import evaluate_promotion, log, weekly_report

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("weekly_grade")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sport", default=NFL)
    args = ap.parse_args()

    with session_scope() as session:
        report = weekly_report(session, sport=args.sport)
        promotion = evaluate_promotion(session, sport=args.sport, kind="game")
        report.promotion = promotion

        log(session, sport=args.sport, event="refit",
            summary=(
                f"weekly report: {report.graded} graded, "
                f"beat-close {report.clv.get('beat_close_rate')}, "
                f"calibration error {report.calibration.get('calibration_error')}"
            ),
            detail=report.as_dict())

    print(json.dumps(report.as_dict(), indent=2, default=str))
    for note in report.notes:
        logger.warning("%s", note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
