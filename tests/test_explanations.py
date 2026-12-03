"""
Explanation generation.

The failure mode under test is post-hoc rationalisation: a model produces a
number and prose is written to justify it. These assert that the prose can
only say what the attribution object already said, and that every explanation
carries the two sections that make it reviewable later.
"""
from __future__ import annotations

import pytest

from core.anchoring import MarketDataLeak
from core.explanations import (
    Explanation, build, check_prose_is_market_free, polish,
    ExplanationUnavailable,
)

ATTRIBUTION = {
    "baseline": 2.1,
    "total": 6.4,
    "factors": {
        "epa_pass_advantage": 3.2,
        "rest_differential": 1.4,
        "explosive_rate_advantage": 0.9,
        "wind_mph": -1.1,
        "away_short_week": -0.4,
        "is_divisional": -0.02,     # immaterial; should not be cited
    },
}
FEATURES = {"epa_pass_advantage": 0.14, "wind_mph": 17.0, "is_indoor": False}


class TestStructure:
    def test_every_explanation_has_all_three_sections(self):
        e = build(ATTRIBUTION, FEATURES, subject="Kansas City")
        assert e.read and e.counter_argument and e.falsifier

    def test_read_cites_the_largest_supporting_factors(self):
        e = build(ATTRIBUTION, FEATURES, subject="Kansas City")
        assert "passing-game matchup" in e.read
        assert "+3.2" in e.read

    def test_counter_argument_is_built_from_opposing_factors(self):
        """
        The case against is not rhetoric — it is the factors the model itself
        scored against the pick.
        """
        e = build(ATTRIBUTION, FEATURES, subject="Kansas City")
        assert "wind" in e.counter_argument
        assert "-1.1" in e.counter_argument

    def test_immaterial_factors_are_not_cited(self):
        e = build(ATTRIBUTION, FEATURES)
        assert "divisional" not in (e.read + e.counter_argument).lower()

    def test_factors_cited_are_all_real_attribution_keys(self):
        """Prose may only name factors the model actually produced."""
        e = build(ATTRIBUTION, FEATURES)
        assert set(e.factors_cited) <= set(ATTRIBUTION["factors"])


class TestHonestyAboutWeakPicks:
    def test_a_projection_with_no_material_factor_says_so(self):
        flat = {"baseline": 1.0, "total": 1.05, "factors": {"epa_advantage": 0.05}}
        e = build(flat, {})
        assert "not a reason to bet" in e.read
        assert "nothing to falsify" in e.falsifier

    def test_a_one_sided_read_is_flagged_as_suspicious(self):
        """
        No opposing factor is not reassuring — it usually means the model is
        blind to something rather than that nothing counts against the pick.
        """
        one_sided = {
            "baseline": 2.0, "total": 7.0,
            "factors": {"epa_pass_advantage": 3.0, "epa_rush_advantage": 2.0},
        }
        e = build(one_sided, {})
        assert "warning" in e.counter_argument.lower()


class TestAntiAnchoring:
    def test_market_data_in_attribution_is_rejected(self):
        poisoned = dict(ATTRIBUTION, factors={"closing_spread": 3.0})
        with pytest.raises(MarketDataLeak):
            build(poisoned, FEATURES)

    def test_market_data_in_features_is_rejected(self):
        with pytest.raises(MarketDataLeak):
            build(ATTRIBUTION, {"dk_line": -3.5})

    def test_generated_prose_contains_no_market_language(self):
        e = build(ATTRIBUTION, FEATURES, subject="Kansas City")
        text = e.read + e.counter_argument + e.falsifier
        assert check_prose_is_market_free(text) == []

    @pytest.mark.parametrize("sentence", [
        "the market is undervaluing Kansas City",
        "the spread looks too low",
        "DraftKings has this at -3.5",
        "this line is mispriced",
    ])
    def test_detector_blocks_invented_market_claims(self, sentence):
        """
        The generator is never shown a line, so market language in its output
        is fabricated — and it is the most persuasive kind of sentence in a
        betting write-up, which is why it cannot pass unchecked.
        """
        assert check_prose_is_market_free(sentence)

    @pytest.mark.parametrize("sentence", [
        "they controlled the line of scrimmage",
        "the offensive line held up well",
        "a goal line stand ended the drive",
        "their defensive line generated pressure",
    ])
    def test_detector_allows_football_use_of_line(self, sentence):
        """Football says 'line' constantly; the check must not fire on it."""
        assert check_prose_is_market_free(sentence) == []


class TestLlmPath:
    def test_missing_key_fails_loudly_rather_than_degrading(self, monkeypatch):
        """
        A silent downgrade to weaker prose is indistinguishable from success
        and would never be noticed, so it raises instead.
        """
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        e = build(ATTRIBUTION, FEATURES)
        with pytest.raises(ExplanationUnavailable):
            polish(e, ATTRIBUTION, FEATURES)

    def test_deterministic_output_is_usable_on_its_own(self):
        """Without an LLM the content is identical, only the prose is plainer."""
        e = build(ATTRIBUTION, FEATURES, subject="Kansas City")
        assert e.generator == "deterministic"
        assert len(e.read) > 50 and len(e.counter_argument) > 50
