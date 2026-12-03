"""
Live nflverse fetch. Skipped without network access.

These assert the shape of the upstream feed rather than its contents, so they
fail loudly if nflverse renames a column the ingestion depends on — which is
the realistic upstream break, and one that would otherwise surface as silently
empty features.
"""
from __future__ import annotations

import os

import pytest

from nfl import nflverse

pytestmark = pytest.mark.skipif(
    os.getenv("SKIP_NETWORK_TESTS") == "1", reason="network tests disabled"
)


@pytest.fixture(scope="module")
def schedules():
    try:
        return nflverse.load_schedules()
    except nflverse.NflverseError as exc:
        pytest.skip(f"nflverse unreachable: {exc}")


def test_schedule_covers_the_backtest_window(schedules):
    """Walk-forward validation needs 2006-2025 (see docs/backtest_protocol.md)."""
    seasons = set(nflverse.seasons_in(schedules))
    assert {2006, 2015, 2020, 2024, 2025} <= seasons


def test_schedule_carries_the_columns_ingestion_depends_on(schedules):
    required = {
        "game_id", "season", "week", "gameday", "gametime",
        "home_team", "away_team", "home_score", "away_score",
        "home_rest", "away_rest", "div_game", "roof", "surface",
        "home_qb_id", "away_qb_id",
        # Backtest baseline — read, never written to a feature snapshot.
        "spread_line", "total_line", "home_moneyline", "away_moneyline",
    }
    missing = required - set(schedules[0].keys())
    assert not missing, f"nflverse schedule dropped columns: {sorted(missing)}"


def test_closing_lines_are_densely_populated(schedules):
    """
    The free closing-line history is what makes the backtest possible at all.
    If coverage collapses, Phase 4 needs to know before it reports a number.
    """
    recent = [r for r in schedules if r.get("season") and int(r["season"]) == 2024]
    with_spread = [r for r in recent if r.get("spread_line") not in (None, "", "NA")]
    assert len(with_spread) / max(1, len(recent)) > 0.95


def test_every_schedule_team_code_resolves(schedules):
    """
    An unresolvable abbreviation silently drops games from ingestion. This
    catches a franchise move or rename the alias table has not learned yet.
    """
    from nfl.teams import resolve

    codes = {r["home_team"] for r in schedules} | {r["away_team"] for r in schedules}
    unresolved = sorted(c for c in codes if c and resolve(c) is None)
    assert not unresolved, f"unmapped team codes: {unresolved}"


def test_injuries_feed_shape():
    try:
        rows = nflverse.load_injuries(2025)
    except nflverse.NflverseError as exc:
        pytest.skip(f"nflverse unreachable: {exc}")
    required = {"season", "week", "team", "gsis_id", "full_name",
                "report_status", "practice_status"}
    assert required <= set(rows[0].keys())


def test_injuries_remain_one_row_per_player_week():
    """
    Documents the constraint that forced the snapshot design: nflverse
    collapses the week to a single practice status. If this ever starts
    failing, upstream has begun publishing per-day rows and the Wed/Thu/Fri
    trajectory could then be backfilled instead of only captured forward.
    """
    try:
        rows = nflverse.load_injuries(2025)
    except nflverse.NflverseError as exc:
        pytest.skip(f"nflverse unreachable: {exc}")
    import collections

    counts = collections.Counter(
        (r["season"], r["week"], r["team"], r["gsis_id"]) for r in rows
    )
    assert max(counts.values()) == 1
