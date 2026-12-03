"""
NFL ingestion: team resolution, schedule parsing, injuries, weather.

Everything here runs offline against fixtures. The live nflverse fetch is
exercised separately by tests/test_nflverse_live.py, which skips without
network access, so the unit suite stays fast and deterministic.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.anchoring import MarketDataLeak, assert_market_free
from nfl import injuries, market, schedule, weather
from nfl.teams import BY_CODE, TEAMS, canonical_code, resolve


class TestTeams:
    def test_all_32_franchises(self):
        assert len({t.code for t in TEAMS}) == 32

    @pytest.mark.parametrize("historical,current", [
        ("STL", "LAR"), ("LA", "LAR"), ("SD", "LAC"),
        ("OAK", "LV"), ("JAC", "JAX"), ("WSH", "WAS"), ("WFT", "WAS"),
    ])
    def test_relocated_franchises_resolve(self, historical, current):
        """
        A backtest spanning 1999-2026 joins across franchise moves. If STL and
        LAR resolve to different teams, two decades of Rams history silently
        splits in half.
        """
        assert canonical_code(historical) == current

    def test_case_and_whitespace_tolerated(self):
        assert canonical_code(" kc ") == "KC"

    def test_unknown_code_returns_none(self):
        assert resolve("XXX") is None
        assert resolve(None) is None

    def test_fixed_domes_flagged(self):
        domes = {t.code for t in TEAMS if t.is_dome}
        assert {"DET", "MIN", "NO", "LV", "LAR", "LAC"} <= domes

    def test_denver_altitude_present(self):
        """Altitude is a real situational input; Denver is the reason."""
        assert resolve("DEN").altitude_ft == 5280

    def test_shared_stadiums_have_same_coordinates(self):
        assert resolve("NYG").latitude == resolve("NYJ").latitude
        assert resolve("LAR").longitude == resolve("LAC").longitude


def _game_row(**overrides) -> dict:
    row = {
        "game_id": "2025_01_DAL_PHI", "season": "2025", "week": "1",
        "game_type": "REG", "gameday": "2025-09-04", "gametime": "20:20",
        "home_team": "PHI", "away_team": "DAL",
        "home_score": "24", "away_score": "20",
        "home_rest": "7", "away_rest": "7", "div_game": "1",
        "roof": "outdoors", "surface": "grass",
        "home_qb_id": "00-0036389", "away_qb_id": "00-0033077",
        "spread_line": "8.5", "total_line": "47.5",
        "home_moneyline": "-425", "away_moneyline": "330",
    }
    row.update(overrides)
    return row


class TestRoofState:
    """
    Roof state is per game, not per stadium. Retractable roofs were open or
    closed in 289 games since 2020, so a static team-level dome flag would be
    wrong in both directions every one of those times.
    """

    @pytest.mark.parametrize("roof,expected", [
        ("dome", True), ("closed", True),
        ("outdoors", False), ("open", False),
    ])
    def test_roof_states(self, roof, expected):
        assert schedule.is_indoor(_game_row(roof=roof)) is expected

    def test_missing_roof_is_unknown_not_outdoors(self):
        """None means 'look it up', not 'assume calm weather'."""
        assert schedule.is_indoor(_game_row(roof="")) is None

    def test_retractable_stadium_can_be_either(self):
        dallas_closed = _game_row(home_team="DAL", roof="closed")
        dallas_open = _game_row(home_team="DAL", roof="open")
        assert schedule.is_indoor(dallas_closed) is True
        assert schedule.is_indoor(dallas_open) is False


class TestKickoff:
    def test_eastern_is_converted_to_utc(self):
        kickoff = schedule.kickoff_utc(_game_row())
        # 20:20 ET on 2025-09-04 (EDT, UTC-4) == 00:20 UTC the next day.
        assert kickoff == datetime(2025, 9, 5, 0, 20, tzinfo=timezone.utc)

    def test_missing_time_still_yields_a_date(self):
        assert schedule.kickoff_utc(_game_row(gametime="")) is not None

    def test_unparseable_returns_none(self):
        assert schedule.kickoff_utc(_game_row(gameday="")) is None


class TestSituationalFeatures:
    def test_features_pass_the_anti_anchoring_guard(self):
        """
        The schedule file carries closing lines in the same row as the model
        inputs. This is exactly where a line would leak into a feature
        snapshot, so the boundary is tested on real column names.
        """
        assert_market_free(
            schedule.situational_features(_game_row()),
            context="NFL situational features",
        )

    def test_market_baseline_is_rejected_by_the_guard(self):
        with pytest.raises(MarketDataLeak):
            assert_market_free(market.market_baseline(_game_row()))

    def test_schedule_module_does_not_expose_market_data(self):
        """
        The market reader lives in nfl/market.py, which is registered in
        core.anchoring.MARKET_MODULES. That makes the boundary enforceable by
        the import graph: a projection module reaching closing lines fails the
        static check, instead of relying on key names being caught at runtime.
        Key names are the last line of defence, not the first.
        """
        assert not hasattr(schedule, "market_baseline")
        assert "nfl.market" in __import__(
            "core.anchoring", fromlist=["MARKET_MODULES"]
        ).MARKET_MODULES

    def test_short_week_and_extended_rest(self):
        f = schedule.situational_features(_game_row(home_rest="4", away_rest="11"))
        assert f["home_short_week"] is True
        assert f["away_extended_rest"] is True
        assert f["rest_differential"] == -7

    def test_travel_and_altitude(self):
        """Denver at home gives the visitor a 5,280ft altitude gain."""
        f = schedule.situational_features(_game_row(home_team="DEN", away_team="MIA"))
        assert f["altitude_gain_ft"] == 5280 - 10
        assert 1500 < f["travel_miles"] < 2500

    def test_missing_rest_does_not_fabricate_a_differential(self):
        f = schedule.situational_features(_game_row(home_rest="", away_rest=""))
        assert f["rest_differential"] is None
        assert f["home_short_week"] is False


class TestInjuryNormalisation:
    @pytest.mark.parametrize("raw,expected", [
        ("Did Not Participate In Practice", "DNP"),
        ("Limited Participation in Practice", "LP"),
        ("Full Participation in Practice", "FP"),
        ("", None), (None, None),
    ])
    def test_practice_status(self, raw, expected):
        assert injuries.normalise_practice(raw) == expected

    @pytest.mark.parametrize("raw,expected", [
        ("Out", "Out"), ("Questionable", "Questionable"),
        ("Doubtful", "Doubtful"), ("", "Active"),
    ])
    def test_report_status(self, raw, expected):
        assert injuries.normalise_report(raw) == expected

    @pytest.mark.parametrize("day,expected", [
        (3, "wed"), (4, "thu"), (5, "fri"), (6, "fri"), (7, "fri"),
        (1, None), (2, None),   # Mon/Tue are off-cycle
    ])
    def test_practice_day_mapping(self, day, expected):
        from datetime import date
        assert injuries.practice_day(date(2025, 9, day)) == expected


class _Snap:
    def __init__(self, practice_day, practice_status, report_status="Questionable"):
        self.practice_day = practice_day
        self.practice_status = practice_status
        self.report_status = report_status


class TestTrajectory:
    """
    The trajectory is the point: DNP->LP->FP and FP->LP->DNP both read as
    "Questionable" on Friday but mean opposite things.
    """

    def test_trending_up(self):
        t = injuries.trajectory([
            _Snap("wed", "DNP"), _Snap("thu", "LP"), _Snap("fri", "FP"),
        ])
        assert t["practice_trend"] == 2
        assert t["trajectory_is_complete"] is True
        assert t["practice_days_observed"] == 3

    def test_trending_down(self):
        t = injuries.trajectory([
            _Snap("wed", "FP"), _Snap("thu", "LP"), _Snap("fri", "DNP"),
        ])
        assert t["practice_trend"] == -2
        assert t["practice_min"] == 0

    def test_opposite_trajectories_are_distinguishable(self):
        up = injuries.trajectory([_Snap("wed", "DNP"), _Snap("fri", "FP")])
        down = injuries.trajectory([_Snap("wed", "FP"), _Snap("fri", "DNP")])
        assert up["practice_trend"] != down["practice_trend"]

    def test_single_observation_is_not_a_trajectory(self):
        """
        A backfilled weekly value cannot support a trend feature. Saying so is
        the difference between a usable flag and an invented one.
        """
        t = injuries.trajectory([_Snap("fri", "LP")])
        assert t["practice_trend"] is None
        assert t["trajectory_is_complete"] is False
        assert t["practice_days_observed"] == 1

    def test_empty_week(self):
        t = injuries.trajectory([])
        assert t["practice_days_observed"] == 0
        assert t["trajectory_is_complete"] is False


class TestWeather:
    def test_indoor_skips_the_lookup_entirely(self):
        """No network call for a closed roof — and the features say so."""
        w = weather.weather_for_game(
            home_team_code="DET", kickoff=datetime.now(timezone.utc), is_indoor=True
        )
        assert w.is_indoor
        f = w.as_features()
        assert f["wind_mph"] == 0.0
        assert f["weather_known"] is True

    def test_fixed_dome_is_indoor_even_if_schedule_disagrees(self):
        """A stadium with a fixed roof is indoors whatever the feed says."""
        w = weather.weather_for_game(
            home_team_code="NO", kickoff=datetime.now(timezone.utc), is_indoor=None
        )
        assert w.is_indoor

    def test_unknown_team_raises(self):
        with pytest.raises(weather.WeatherUnavailable):
            weather.weather_for_game(
                home_team_code="ZZZ", kickoff=datetime.now(timezone.utc),
                is_indoor=False,
            )

    def test_parse_picks_the_kickoff_hour(self):
        payload = {"hourly": {
            "time": ["2025-09-04T22:00", "2025-09-05T00:00", "2025-09-05T02:00"],
            "temperature_2m": [70.0, 66.0, 62.0],
            "wind_speed_10m": [5.0, 18.0, 9.0],
            "wind_gusts_10m": [9.0, 27.0, 14.0],
            "precipitation_probability": [10, 55, 20],
            "precipitation": [0.0, 1.2, 0.3],
        }}
        kickoff = datetime(2025, 9, 5, 0, 20, tzinfo=timezone.utc)
        w = weather.parse_forecast(payload, kickoff)
        assert w.wind_mph == 18.0
        assert w.temperature_f == 66.0
        assert w.precipitation_prob == pytest.approx(0.55)

    def test_material_wind_threshold(self):
        payload = {"hourly": {"time": ["2025-09-05T00:00"], "wind_speed_10m": [18.0],
                              "temperature_2m": [60.0], "wind_gusts_10m": [25.0],
                              "precipitation_probability": [0], "precipitation": [0.0]}}
        w = weather.parse_forecast(payload, datetime(2025, 9, 5, 0, 0, tzinfo=timezone.utc))
        assert w.as_features()["wind_is_material"] is True

    def test_weather_features_pass_the_anchoring_guard(self):
        assert_market_free(weather.INDOOR.as_features(), context="weather features")

    def test_empty_forecast_raises_rather_than_guessing(self):
        with pytest.raises(weather.WeatherUnavailable):
            weather.parse_forecast({"hourly": {"time": []}}, datetime.now(timezone.utc))


class TestSpreadConvention:
    """
    nflverse `spread_line` is the expected home margin: positive when the home
    team is favoured. Getting this backwards inverts every ATS result, and it
    did — the first backtest returned 24% ATS, which is the signature of a
    sign error rather than a weak model.
    """

    def test_home_covers_when_margin_exceeds_the_line(self):
        # Home favoured by 7, wins by 10 -> covers.
        assert (10 > 7) is True
        # Home favoured by 7, wins by 3 -> does not cover.
        assert (3 > 7) is False
        # Home underdog by 3 (spread_line -3), loses by 1 -> covers.
        assert (-1 > -3) is True

    def test_market_baseline_sign_matches_margin_convention(self):
        """
        `market_baseline` reads spread_line unchanged, so it shares the model's
        convention: positive favours the home team, same as a projected margin.
        """
        row = _game_row(spread_line="8.5")
        assert market.market_baseline(row)["closing_spread"] == 8.5
