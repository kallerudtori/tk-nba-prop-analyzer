"""
Correlation-aware parlay pricing.

The existing NBA parlay builder multiplies marginal probabilities:

    P(parlay) = P(leg1) x P(leg2) x ...

That is only correct when legs are independent, and same-game legs never are.
A QB's passing-yards over and his WR1's receptions over are close to the same
bet: the parlay's true probability is far higher than the product, and its
true EV far lower than the product implies, because the book prices the
correlation and the naive calculation does not. Without this adjustment
parlay EV is wildly overstated — and overstated most on exactly the parlays
that look most attractive.

The model here is a Gaussian copula. Each leg's marginal probability is
mapped to a latent normal, a correlation matrix is imposed on those latents,
and the joint probability is estimated by simulation. That captures
dependence without needing a joint distribution for the underlying stats,
which we do not have.

Correlations are assigned by relationship rather than estimated per pair:
there is nowhere near enough graded history to fit a pair-level matrix, and
pretending otherwise would be the same error as fitting a threshold to noise.
The values below are deliberately conservative — overstating correlation
understates EV, which is the safe direction to be wrong in.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

from core.odds_math import american_to_decimal, expected_value

logger = logging.getLogger(__name__)

# Correlation by leg relationship. Positive means the legs tend to win
# together, which makes the parlay likelier than independence implies.
CORRELATION = {
    # Same player, same game: two slices of one performance.
    "same_player": 0.75,
    # QB passing production and his receivers' production.
    "qb_receiver_same_team": 0.55,
    # Two pass-catchers on the same team compete for the same targets, so
    # their overs are mildly ANTI-correlated once volume is fixed, even though
    # both rise with team passing volume. Small positive on net.
    "same_team_receivers": 0.15,
    # Team total / spread and its own players' production.
    "team_total_same_team": 0.45,
    # A running back's volume rises when his team leads, which is the same
    # event as his team covering.
    "rb_volume_team_favoured": 0.40,
    # Opposing offences in a shootout both benefit from pace.
    "same_game_opposing_offense": 0.20,
    # Opposing sides of the same market cannot both win.
    "same_game_opposing_sides": -0.85,
    # Different games in the same sport share only league-wide conditions.
    "different_game": 0.0,
    # NBA and NFL legs are effectively unrelated.
    "cross_sport": 0.0,
}

DEFAULT_SIMULATIONS = 40_000


@dataclass
class Leg:
    """One parlay leg, already priced against the market."""
    label: str
    probability: float          # model probability this leg wins
    american_odds: int
    game_id: str | None = None
    team: str | None = None
    player: str | None = None
    market: str | None = None
    side: str | None = None
    sport: str = "nfl"
    is_provisional: bool = True


@dataclass
class ParlayQuote:
    legs: list
    independent_probability: float
    joint_probability: float
    decimal_odds: float
    expected_value: float
    expected_value_independent: float
    correlation_matrix: list = field(default_factory=list)
    correlation_dominates: bool = False
    warnings: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "n_legs": len(self.legs),
            "independent_probability": round(self.independent_probability, 5),
            "joint_probability": round(self.joint_probability, 5),
            "decimal_odds": round(self.decimal_odds, 4),
            "expected_value": round(self.expected_value, 4),
            "expected_value_independent": round(self.expected_value_independent, 4),
            "correlation_dominates": self.correlation_dominates,
            "warnings": self.warnings,
        }


def relationship(a: Leg, b: Leg) -> str:
    """Classify a leg pair, most specific relationship first."""
    if a.sport != b.sport:
        return "cross_sport"
    if a.game_id != b.game_id or a.game_id is None:
        return "different_game"

    # Same game from here.
    #
    # Opposing sides of one market must be tested BEFORE same_player: an over
    # and an under on the same prop share a player, and classifying them as
    # "same_player" (+0.75) instead of mutually exclusive (-0.85) prices a
    # bet that cannot win as though it were nearly a lock.
    opposing_sides = (
        a.market == b.market
        and a.side and b.side and a.side != b.side
        and (a.player or a.team) == (b.player or b.team)
    )
    if opposing_sides:
        return "same_game_opposing_sides"

    if a.player and a.player == b.player:
        return "same_player"

    if a.team and b.team and a.team == b.team:
        markets = {(a.market or ""), (b.market or "")}
        if any("pass" in m for m in markets) and any(
            "rec" in m or "target" in m for m in markets
        ):
            return "qb_receiver_same_team"
        if all("rec" in m or "target" in m for m in markets):
            return "same_team_receivers"
        if any(m in ("spread", "total", "moneyline") for m in markets):
            if any("rush" in m for m in markets):
                return "rb_volume_team_favoured"
            return "team_total_same_team"
        return "same_team_receivers"

    return "same_game_opposing_offense"


def correlation_matrix(legs: list[Leg]) -> np.ndarray:
    """Pairwise correlation, built from leg relationships."""
    n = len(legs)
    m = np.eye(n)
    for i in range(n):
        for j in range(i + 1, n):
            rho = CORRELATION.get(relationship(legs[i], legs[j]), 0.0)
            m[i, j] = m[j, i] = rho
    return m


def _nearest_psd(m: np.ndarray) -> np.ndarray:
    """
    Project onto the nearest positive semi-definite matrix.

    Hand-assigned pairwise correlations need not be internally consistent —
    three legs can each be 0.75 correlated in a way no joint distribution
    allows — and the simulation needs a valid covariance.
    """
    vals, vecs = np.linalg.eigh((m + m.T) / 2.0)
    vals = np.clip(vals, 1e-8, None)
    out = vecs @ np.diag(vals) @ vecs.T
    d = np.sqrt(np.diag(out))
    return out / np.outer(d, d)


def joint_probability(
    legs: list[Leg], *, simulations: int = DEFAULT_SIMULATIONS, seed: int = 7
) -> tuple[float, np.ndarray]:
    """
    Estimate P(all legs win) under a Gaussian copula.

    Each marginal is mapped to a latent normal threshold; correlated latents
    are drawn and the fraction of draws clearing every threshold is the joint
    probability.
    """
    if not legs:
        return 0.0, np.zeros((0, 0))
    probs = np.array([max(min(l.probability, 1 - 1e-9), 1e-9) for l in legs])
    if len(legs) == 1:
        return float(probs[0]), np.eye(1)

    corr = _nearest_psd(correlation_matrix(legs))

    # Threshold t such that P(Z > t) equals the leg's marginal probability.
    # NormalDist.inv_cdf(1 - p) gives exactly that; math has no erfinv.
    from statistics import NormalDist

    normal = NormalDist()
    thresholds = np.array([normal.inv_cdf(1.0 - p) for p in probs])

    rng = np.random.default_rng(seed)
    draws = rng.multivariate_normal(np.zeros(len(legs)), corr, size=simulations,
                                    method="cholesky")
    wins = np.all(draws > thresholds, axis=1)
    return float(wins.mean()), corr


def price(
    legs: list[Leg], *, stake: float = 1.0, simulations: int = DEFAULT_SIMULATIONS
) -> ParlayQuote:
    """
    Price a parlay with and without the correlation adjustment.

    Both numbers are returned deliberately: the gap between them is the size
    of the error the naive calculation makes, and seeing it is the point.
    """
    if not legs:
        raise ValueError("a parlay needs at least one leg")

    independent = float(np.prod([l.probability for l in legs]))
    joint, corr = joint_probability(legs, simulations=simulations)

    decimal = float(np.prod([american_to_decimal(l.american_odds) for l in legs]))
    ev = joint * (decimal - 1.0) * stake - (1.0 - joint) * stake
    ev_naive = independent * (decimal - 1.0) * stake - (1.0 - independent) * stake

    warnings: list[str] = []

    # Correlation "doing more work than edge": the parlay only looks positive
    # because the legs move together, not because any leg beats its price.
    leg_edges = [
        expected_value(l.probability, l.american_odds) for l in legs
    ]
    correlation_dominates = ev > 0 and all(e <= 0 for e in leg_edges)
    if correlation_dominates:
        warnings.append(
            "Correlation is doing more work than edge: every leg is "
            "individually -EV and the parlay is only positive because the "
            "legs are correlated. That is a bet on the correlation estimate, "
            "not on the model."
        )

    if any(l.is_provisional for l in legs):
        warnings.append(
            "One or more legs come from a model whose confidence is not yet "
            "calibrated; this EV is indicative only."
        )

    off_diagonal = corr[~np.eye(len(legs), dtype=bool)] if len(legs) > 1 else []
    same_game = any(
        legs[i].game_id and legs[i].game_id == legs[j].game_id
        for i in range(len(legs)) for j in range(i + 1, len(legs))
    )
    if len(off_diagonal) and float(np.max(np.abs(off_diagonal))) >= 0.5:
        shift = (joint - independent) / max(independent, 1e-9)
        direction = "understates" if shift > 0 else "overstates"
        warnings.append(
            f"Highly correlated legs: treating them as independent "
            f"{direction} the win probability by {abs(shift):.0%}."
        )
    if same_game:
        warnings.append(
            "SAME-GAME LEGS: the payout here is the product of the individual "
            "leg prices, which no book offers on a same-game parlay. Books "
            "price these as a single correlated market at materially shorter "
            "odds, so this EV is an upper bound and not an achievable one. "
            "Use the book's own same-game price before acting on it."
        )

    return ParlayQuote(
        legs=legs,
        independent_probability=independent,
        joint_probability=joint,
        decimal_odds=decimal,
        expected_value=ev,
        expected_value_independent=ev_naive,
        correlation_matrix=corr.tolist(),
        correlation_dominates=correlation_dominates,
        warnings=warnings,
    )
