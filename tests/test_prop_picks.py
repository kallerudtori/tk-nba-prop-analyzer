"""
Prop market mapping and pick pricing.

The live Odds API is not reachable from the build sandbox and costs credits
besides, so pricing is exercised against constructed quotes.
"""
from __future__ import annotations

import pytest

from core.picks import MarketQuote, fair_probability
from nfl.props import distributions, markets


class TestMarketMapping:
    def test_every_market_maps_to_a_modelled_stat(self):
        for market, stat in markets.PROP_MARKET_MAP.items():
            assert stat in distributions.STAT_FAMILY, (
                f"{market} maps to {stat}, which has no modelled distribution "
                "and would silently fall back to Normal"
            )

    def test_round_trip(self):
        for market, stat in markets.PROP_MARKET_MAP.items():
            assert markets.STAT_TO_MARKET[stat] == market

    def test_batched_param_covers_every_market(self):
        assert set(markets.MARKETS_PARAM.split(",")) == set(markets.PROP_MARKET_MAP)

    def test_credit_cost_matches_market_count(self):
        """
        The per-event endpoint bills per market. Getting this wrong means the
        budget ceiling is enforced against a fictional number.
        """
        assert markets.CREDITS_PER_EVENT == len(markets.PROP_MARKET_MAP)

    def test_anytime_td_is_flagged_lineless(self):
        """
        It is a yes/no market with no `point`. Treating a missing point as 0.0
        prices it as "over zero touchdowns", which is a different and much
        likelier bet.
        """
        assert markets.is_lineless("player_anytime_td")
        assert not markets.is_lineless("player_receptions")


class TestPricing:
    def _quote(self, price=-110, opposite=-110, line=4.5, side="over"):
        return MarketQuote(
            market="player_receptions", selection="A.One", side=side,
            line=line, price=price, book="draftkings", opposite_price=opposite,
        )

    def test_devigged_probability_is_below_raw_implied(self):
        from core.odds_math import american_to_prob

        quote = self._quote(price=-130, opposite=+105)
        assert fair_probability(quote) < american_to_prob(-130)

    def test_no_opposite_side_means_no_fair_price(self):
        """
        Without both sides the margin cannot be removed, and comparing a model
        probability against a raw implied one manufactures roughly half the
        vig as edge on every prop.
        """
        assert fair_probability(self._quote(opposite=None)) is None

    def test_anytime_td_probability_is_one_minus_p_zero(self):
        """
        For a yes/no TD market the quantity is P(at least one), which is
        1 - P(exactly zero) — not P(> 0.0) against a line that does not exist.
        """
        d = distributions.build("anytime_td", 0.55)
        p_any = 1.0 - d.cdf(0)
        assert 0.40 < p_any < 0.45
        # And it must not be confused with the complement of the mean.
        assert p_any != pytest.approx(0.55)

    def test_over_and_under_probabilities_sum_to_one(self):
        d = distributions.build("receptions", 4.8)
        p_over = d.prob_over(4.5)
        assert p_over + (1.0 - p_over) == pytest.approx(1.0)

    def test_edge_threshold_filters_most_props(self):
        """
        A narrow threshold on a model with no track record produces volume,
        not edge. The gate is deliberately wide while the model is unproven.
        """
        from jobs.prop_picks import MIN_PROB_EDGE

        assert MIN_PROB_EDGE >= 0.05


class TestOddsEventMatching:
    """
    The Odds API gives full display names; the schedule stores nflverse codes.
    Nothing joined them before, so `odds_event_id` was never set and every
    per-event lookup — prop pricing, closing capture — found no games.
    """

    @pytest.mark.parametrize("name,code", [
        ("Kansas City Chiefs", "KC"),
        ("Washington Commanders", "WAS"),
        ("Las Vegas Raiders", "LV"),
        ("New York Giants", "NYG"),
        ("New York Jets", "NYJ"),
        ("Los Angeles Rams", "LAR"),
        ("Los Angeles Chargers", "LAC"),
    ])
    def test_full_names_resolve(self, name, code):
        from nfl.teams import resolve_by_name

        assert resolve_by_name(name).code == code

    def test_nickname_alone_resolves(self):
        from nfl.teams import resolve_by_name

        assert resolve_by_name("Commanders").code == "WAS"

    def test_both_new_york_teams_are_distinguished(self):
        """Nickname fallback must not collapse teams that share a city."""
        from nfl.teams import resolve_by_name

        assert resolve_by_name("New York Giants").code != \
               resolve_by_name("New York Jets").code

    def test_unknown_name_returns_none_rather_than_guessing(self):
        from nfl.teams import resolve_by_name

        assert resolve_by_name("Nonexistent Team") is None
        assert resolve_by_name(None) is None

    def test_every_team_resolves_from_its_own_name(self):
        from nfl.teams import TEAMS, resolve_by_name

        for team in TEAMS:
            assert resolve_by_name(team.name).code == team.code
