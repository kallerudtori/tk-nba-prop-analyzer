"""
Prop distributions, prop projections, and correlation-aware parlay pricing.
"""
from __future__ import annotations

import pytest

from core.anchoring import MarketDataLeak
from core.parlay import Leg, correlation_matrix, joint_probability, price, relationship
from nfl.props import distributions
from nfl.props.model import UsageProfile, project


class TestDistributions:
    """
    The NBA model this repo grew from used a Normal for every stat. That is
    defensible for points over 36 minutes and wrong for NFL counts.
    """

    @pytest.mark.parametrize("stat,family", [
        ("receptions", "negbinom"),
        ("anytime_td", "poisson"),
        ("receiving_yards", "gamma"),
        ("rushing_attempts", "normal"),
    ])
    def test_stat_maps_to_the_right_family(self, stat, family):
        assert distributions.build(stat, 5.0).family == family

    def test_normal_misprices_a_touchdown_prop(self):
        """
        The concrete cost of the wrong shape: on a 0.55 expected-TD player a
        Normal says the over is better than a coin flip and a Poisson says it
        is clearly not.
        """
        poisson = distributions.build("anytime_td", 0.55)
        normal = distributions.Projection("normal", 0.55, 0.55, {"sd": 0.55 ** 0.5})
        assert poisson.prob_over(0.5) < 0.45
        assert normal.prob_over(0.5) > 0.50
        # And the Normal puts impossible mass below zero.
        assert normal.cdf(0.0) > 0.15
        assert poisson.cdf(-0.5) == 0.0

    def test_count_distributions_assign_no_mass_below_zero(self):
        for stat in ("receptions", "anytime_td"):
            assert distributions.build(stat, 3.0).cdf(-0.5) == 0.0

    def test_gamma_is_non_negative_and_right_skewed(self):
        d = distributions.build("receiving_yards", 60.0)
        assert d.cdf(0.0) == 0.0
        # Right skew: the mean sits above the median.
        assert d.prob_over(60.0) < 0.5

    def test_cdf_is_monotone(self):
        d = distributions.build("receptions", 5.0)
        values = [d.cdf(x) for x in range(0, 15)]
        assert all(b >= a - 1e-12 for a, b in zip(values, values[1:]))

    def test_unknown_stat_falls_back_and_says_so(self):
        d = distributions.build("fumbles_recovered_on_special_teams", 0.3)
        assert d.is_fallback is True

    def test_overdispersion_widens_receptions(self):
        """Target share swings with game script, so receptions beat Poisson variance."""
        d = distributions.build("receptions", 5.0)
        assert d.variance > d.mean


def _usage(**kw) -> UsageProfile:
    base = dict(
        player_id="00-0036322", player_name="Example WR", position="WR", team="KC",
        snap_share=0.86, route_participation=0.81, target_share=0.26,
        catch_rate=0.68, yards_per_target=9.1, red_zone_share=0.22,
        games_observed=9,
    )
    base.update(kw)
    return UsageProfile(**base)


class TestPropProjection:
    def test_projection_scales_with_volume(self):
        low = project(_usage(target_share=0.12), "receptions")
        high = project(_usage(target_share=0.30), "receptions")
        assert high.projection.mean > low.projection.mean

    def test_efficiency_is_regressed_toward_a_positional_prior(self):
        """
        A receiver with three games at 18 yards per target has told you very
        little, so the projection must not take it at face value.
        """
        hot_small = project(_usage(yards_per_target=18.0, games_observed=3),
                            "receiving_yards")
        hot_large = project(_usage(yards_per_target=18.0, games_observed=16),
                            "receiving_yards")
        assert hot_small.projection.mean < hot_large.projection.mean

    def test_availability_scales_the_projection(self):
        full = project(_usage(), "receptions", availability=1.0)
        doubtful = project(_usage(), "receptions", availability=0.5)
        assert doubtful.projection.mean < full.projection.mean

    def test_everything_is_provisional_at_cold_start(self):
        p = project(_usage(), "receptions", graded_predictions=0)
        assert p.is_provisional
        assert "uncalibrated" in p.provisional_reason

    def test_calibrated_model_with_solid_usage_is_not_provisional(self):
        p = project(_usage(games_observed=12), "receptions",
                    availability=1.0, graded_predictions=100)
        assert p.is_provisional is False

    def test_thin_usage_sample_is_flagged_even_when_calibrated(self):
        p = project(_usage(games_observed=2), "receptions", graded_predictions=100)
        assert p.is_provisional
        assert "2 games" in p.provisional_reason

    def test_features_are_market_free(self):
        p = project(_usage(), "receptions")
        from core.anchoring import assert_market_free
        assert_market_free(p.features, context="prop features")

    def test_attribution_exists_before_any_prose(self):
        p = project(_usage(), "receptions")
        assert "factors" in p.attribution and p.attribution["factors"]


class TestParlayRelationships:
    def _leg(self, **kw):
        base = dict(label="l", probability=0.55, american_odds=-110,
                    game_id="g1", sport="nfl")
        base.update(kw)
        return Leg(**base)

    def test_opposing_sides_are_classified_before_same_player(self):
        """
        An over and an under on the same prop share a player. Classifying
        that as "same_player" (+0.75) rather than mutually exclusive (-0.85)
        prices a bet that cannot win as though it were nearly a lock.
        """
        over = self._leg(player="X", market="receptions", side="over")
        under = self._leg(player="X", market="receptions", side="under")
        assert relationship(over, under) == "same_game_opposing_sides"
        joint, _ = joint_probability([over, under])
        assert joint < 0.55 * 0.55     # far below independence

    def test_qb_and_his_receiver_are_correlated(self):
        qb = self._leg(team="KC", player="QB", market="passing_yards", side="over")
        wr = self._leg(team="KC", player="WR", market="receptions", side="over")
        assert relationship(qb, wr) == "qb_receiver_same_team"
        assert correlation_matrix([qb, wr])[0, 1] > 0.4

    def test_different_games_are_independent(self):
        a = self._leg(game_id="g1", player="A")
        b = self._leg(game_id="g2", player="B")
        assert relationship(a, b) == "different_game"
        assert correlation_matrix([a, b])[0, 1] == 0.0

    def test_cross_sport_is_independent(self):
        a = self._leg(sport="nfl", game_id="g1")
        b = self._leg(sport="nba", game_id="g2")
        assert relationship(a, b) == "cross_sport"


class TestParlayPricing:
    def test_independent_legs_reproduce_the_product(self):
        legs = [Leg("A", 0.60, -110, game_id="g1"), Leg("B", 0.55, -110, game_id="g2")]
        joint, _ = joint_probability(legs)
        assert joint == pytest.approx(0.60 * 0.55, abs=0.01)

    def test_correlated_same_game_legs_beat_the_product(self):
        legs = [
            Leg("QB over", 0.54, -110, game_id="g1", team="KC",
                player="QB", market="passing_yards", side="over"),
            Leg("WR over", 0.53, -115, game_id="g1", team="KC",
                player="WR", market="receptions", side="over"),
        ]
        q = price(legs)
        assert q.joint_probability > q.independent_probability

    def test_same_game_parlay_warns_the_payout_is_unobtainable(self):
        """
        The naive payout is the product of leg prices, which no book offers on
        a same-game parlay. Without this the EV is an upper bound presented as
        a number you could collect.
        """
        legs = [
            Leg("QB over", 0.54, -110, game_id="g1", team="KC",
                player="QB", market="passing_yards", side="over"),
            Leg("WR over", 0.53, -115, game_id="g1", team="KC",
                player="WR", market="receptions", side="over"),
        ]
        q = price(legs)
        assert any("SAME-GAME LEGS" in w for w in q.warnings)

    def test_flags_when_correlation_rather_than_edge_drives_ev(self):
        legs = [
            Leg("A", 0.50, -130, game_id="g1", team="KC",
                player="QB", market="passing_yards", side="over"),
            Leg("B", 0.50, -130, game_id="g1", team="KC",
                player="WR", market="receptions", side="over"),
        ]
        q = price(legs)
        if q.expected_value > 0:
            assert q.correlation_dominates
            assert any("Correlation is doing more work" in w for w in q.warnings)

    def test_provisional_legs_are_flagged(self):
        q = price([Leg("A", 0.6, -110, game_id="g1", is_provisional=True)])
        assert any("not yet calibrated" in w for w in q.warnings)

    def test_empty_parlay_rejected(self):
        with pytest.raises(ValueError):
            price([])

    def test_correlation_matrix_is_usable_as_a_covariance(self):
        """
        Hand-assigned pairwise values need not be internally consistent, so
        the simulation must still get a valid (positive semi-definite) matrix.
        """
        import numpy as np
        legs = [
            Leg(f"l{i}", 0.55, -110, game_id="g1", team="KC",
                player=f"P{i}", market="receptions", side="over")
            for i in range(4)
        ]
        joint, corr = joint_probability(legs)
        assert np.all(np.linalg.eigvalsh(corr) > -1e-8)
        assert 0.0 <= joint <= 1.0
