"""
Player usage profiles — the volume layer the prop model multiplies.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from nfl.props.usage import _name_key, _weighted, build_profiles, top_by_usage


class TestNameJoin:
    """
    Play-by-play abbreviates to "K.Hunt"; snap counts spell "Kareem Hunt".
    Without normalising both, the join matches nothing and snap share — a
    core model input the spec names explicitly — comes back null for every
    player while every other field looks correct.
    """

    @pytest.mark.parametrize("pbp,snaps", [
        ("K.Hunt", "Kareem Hunt"),
        ("A.Brown", "A.J. Brown"),
        ("J.Hurts", "Jalen Hurts"),
        ("O.Beckham", "Odell Beckham Jr."),
        ("D.Smith", "DeVonta Smith"),
    ])
    def test_both_spellings_resolve_to_one_key(self, pbp, snaps):
        assert _name_key(pbp) == _name_key(snaps)

    def test_different_players_do_not_collide(self):
        assert _name_key("A.Brown") != _name_key("M.Brown")

    def test_empty_input(self):
        assert _name_key("") == ""
        assert _name_key(None) == ""


class TestWeighting:
    def test_values_carry_their_own_weights(self):
        """
        A player can have targets in five weeks and carries in eight. Zipping
        both against one shared weights list misaligns the decay — or raises,
        which is how the bug was found.
        """
        assert _weighted([(1.0, 1.0), (3.0, 1.0)]) == pytest.approx(2.0)
        assert _weighted([(1.0, 1.0), (3.0, 3.0)]) == pytest.approx(2.5)

    def test_empty_returns_none_not_zero(self):
        """A player with no carries has no carry share — not a share of zero."""
        assert _weighted([]) is None

    def test_zero_weights_return_none(self):
        assert _weighted([(1.0, 0.0)]) is None


def _pbp(rows):
    return pd.DataFrame(rows)


def _play(week, team, **kw):
    base = {
        "week": week, "season": 2026, "posteam": team,
        "pass_attempt": 0.0, "rush_attempt": 0.0, "complete_pass": 0.0,
        "yards_gained": 0.0, "yardline_100": 50.0, "touchdown": 0.0,
        "receiver_player_id": None, "receiver_player_name": None,
        "rusher_player_id": None, "rusher_player_name": None,
        "passer_player_id": None,
    }
    base.update(kw)
    return base


class TestProfiles:
    def _frame(self):
        rows = []
        for week in (1, 2):
            # 10 team pass attempts: 4 to WR1, 6 to WR2.
            for i in range(4):
                rows.append(_play(week, "KC", pass_attempt=1.0, complete_pass=1.0,
                                  yards_gained=12.0, receiver_player_id="wr1",
                                  receiver_player_name="A.One", passer_player_id="qb1"))
            for i in range(6):
                rows.append(_play(week, "KC", pass_attempt=1.0, complete_pass=1.0,
                                  yards_gained=8.0, receiver_player_id="wr2",
                                  receiver_player_name="B.Two", passer_player_id="qb1"))
            # 10 team rushes, all to RB1.
            for i in range(10):
                rows.append(_play(week, "KC", rush_attempt=1.0, yards_gained=4.0,
                                  rusher_player_id="rb1", rusher_player_name="C.Three"))
        return _pbp(rows)

    def test_target_share_is_of_team_attempts(self):
        p = build_profiles(self._frame())
        assert p["wr1"].target_share == pytest.approx(0.4)
        assert p["wr2"].target_share == pytest.approx(0.6)

    def test_carry_share(self):
        p = build_profiles(self._frame())
        assert p["rb1"].carry_share == pytest.approx(1.0)

    def test_efficiency_is_computed(self):
        p = build_profiles(self._frame())
        assert p["wr1"].yards_per_target == pytest.approx(12.0)
        assert p["rb1"].yards_per_carry == pytest.approx(4.0)
        assert p["wr1"].catch_rate == pytest.approx(1.0)

    def test_through_week_excludes_the_game_being_predicted(self):
        """
        Building a profile from games that include the one being predicted is
        leakage — the kind that makes a prop model look brilliant in testing
        and useless live.
        """
        full = build_profiles(self._frame())
        partial = build_profiles(self._frame(), through_week=2)
        assert full["wr1"].games_observed == 2
        assert partial["wr1"].games_observed == 1

    def test_quarterbacks_are_identified_from_the_passer_column(self):
        """
        Inferring position from targets and carries alone labels a rushing QB
        a running back, which applies the wrong efficiency prior.
        """
        rows = []
        for week in (1, 2):
            for i in range(15):
                rows.append(_play(week, "PHI", pass_attempt=1.0,
                                  receiver_player_id="wr9",
                                  receiver_player_name="X.Nine",
                                  passer_player_id="qb9"))
            for i in range(5):
                rows.append(_play(week, "PHI", rush_attempt=1.0, yards_gained=6.0,
                                  rusher_player_id="qb9",
                                  rusher_player_name="J.Hurts"))
        p = build_profiles(_pbp(rows))
        assert p["qb9"].position == "QB"

    def test_snap_share_joins_on_the_normalised_name(self):
        snaps = [
            {"week": "1", "player": "Aaron One", "team": "KC",
             "position": "WR", "offense_pct": "0.88"},
            {"week": "2", "player": "Aaron One", "team": "KC",
             "position": "WR", "offense_pct": "0.92"},
        ]
        p = build_profiles(self._frame(), snaps)
        assert p["wr1"].snap_share == pytest.approx(0.90)
        assert p["wr1"].position == "WR"

    def test_empty_play_by_play_returns_no_profiles(self):
        assert build_profiles(pd.DataFrame()) == {}

    def test_top_by_usage_ranks_by_opportunity_share(self):
        p = build_profiles(self._frame())
        top = top_by_usage(p, "KC", limit=2)
        assert top[0].player_id == "rb1"        # 100% carry share
        assert len(top) == 2
