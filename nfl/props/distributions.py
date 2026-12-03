"""
Stat distributions for player props.

Projecting a mean is not enough. A prop is a bet on where a line sits inside
a distribution, so the shape determines whether a line is beatable at all —
two players with identical 4.5-reception projections are different bets if one
is a steady target-share possession receiver and the other is a boom-or-bust
deep threat.

The NBA model this repo started from used a Normal distribution for every
stat. That is defensible for points over 36 minutes; it is wrong in ways that
matter for NFL props:

  - **Receptions** are counts, bounded below at zero, and overdispersed
    relative to Poisson because target share varies by game script. Negative
    binomial.
  - **Touchdowns** are rare counts, usually 0, occasionally 1, rarely 2+. A
    Normal puts real probability mass below zero and badly misprices the
    "anytime TD" style of line. Poisson.
  - **Yardage** is continuous, non-negative, right-skewed — a receiver's big
    game is much further from the median than his bad game. Gamma.
  - **Attempts** (carries, pass attempts) are the most stable volume stat and
    are reasonably symmetric once a role is known. Normal is acceptable.

Each distribution exposes the same two methods, so the pricing layer does not
branch on stat type.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

# Stat -> distribution family. Anything unmapped falls back to normal, which
# is flagged by `is_fallback` so a projection never silently claims a shape it
# has not been given.
STAT_FAMILY = {
    "receptions": "negbinom",
    "receiving_yards": "gamma",
    "rushing_yards": "gamma",
    "passing_yards": "gamma",
    "rushing_attempts": "normal",
    "pass_attempts": "normal",
    "completions": "normal",
    "anytime_td": "poisson",
    "passing_tds": "poisson",
    "rushing_tds": "poisson",
    "receiving_tds": "poisson",
    "interceptions": "poisson",
}


def _log_gamma(x: float) -> float:
    return math.lgamma(x)


@dataclass(frozen=True)
class Projection:
    """A projected stat distribution. No market data by construction."""
    family: str
    mean: float
    variance: float
    params: dict
    is_fallback: bool = False

    def as_dict(self) -> dict:
        return {
            "family": self.family,
            "mean": round(self.mean, 4),
            "variance": round(self.variance, 4),
            "params": {k: round(v, 6) for k, v in self.params.items()},
            "is_fallback": self.is_fallback,
        }

    # ── Pricing ─────────────────────────────────────────────────────────
    def prob_over(self, line: float) -> float:
        """
        P(stat > line).

        Prop lines sit on the half (4.5 receptions), so there is no push to
        handle. Where a line is a whole number the convention here is strict
        inequality, matching how books grade an over.
        """
        return 1.0 - self.cdf(line)

    def cdf(self, x: float) -> float:
        if self.family == "poisson":
            return _poisson_cdf(math.floor(x), self.params["lam"])
        if self.family == "negbinom":
            return _negbinom_cdf(math.floor(x), self.params["r"], self.params["p"])
        if self.family == "gamma":
            return _gamma_cdf(x, self.params["shape"], self.params["scale"])
        return _normal_cdf((x - self.mean) / max(math.sqrt(self.variance), 1e-9))


# ── Builders ─────────────────────────────────────────────────────────────────

def build(stat: str, mean: float, *, variance: float | None = None,
          dispersion: float = 1.35) -> Projection:
    """
    Build the appropriate distribution for a stat from its projected mean.

    `dispersion` is the variance-to-mean ratio for counts. Above 1 means
    overdispersed relative to Poisson, which receptions reliably are because
    target share swings with game script.
    """
    family = STAT_FAMILY.get(stat)
    is_fallback = family is None
    family = family or "normal"
    mean = max(float(mean), 1e-6)

    if family == "poisson":
        return Projection("poisson", mean, mean, {"lam": mean})

    if family == "negbinom":
        # var = mean * dispersion, with dispersion > 1.
        var = mean * max(dispersion, 1.0001)
        p = mean / var
        r = mean * p / (1.0 - p)
        return Projection("negbinom", mean, var, {"r": r, "p": p})

    if family == "gamma":
        # Yardage: coefficient of variation shrinks as volume grows, which is
        # why a 90-yard projection is proportionally tighter than a 30-yard one.
        var = variance if variance is not None else (mean ** 1.5)
        shape = (mean ** 2) / max(var, 1e-9)
        scale = max(var, 1e-9) / mean
        return Projection("gamma", mean, var, {"shape": shape, "scale": scale})

    var = variance if variance is not None else max(mean, 1.0)
    return Projection("normal", mean, var, {"sd": math.sqrt(var)},
                      is_fallback=is_fallback)


# ── CDFs ─────────────────────────────────────────────────────────────────────

def _normal_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _poisson_cdf(k: int, lam: float) -> float:
    if k < 0:
        return 0.0
    total, term = 0.0, math.exp(-lam)
    for i in range(0, k + 1):
        if i:
            term *= lam / i
        total += term
    return min(1.0, total)


def _negbinom_cdf(k: int, r: float, p: float) -> float:
    if k < 0:
        return 0.0
    total = 0.0
    for i in range(0, k + 1):
        log_pmf = (
            _log_gamma(i + r) - _log_gamma(r) - _log_gamma(i + 1)
            + r * math.log(p) + i * math.log(1.0 - p)
        )
        total += math.exp(log_pmf)
    return min(1.0, total)


def _lower_incomplete_gamma_regularised(s: float, x: float) -> float:
    """Regularised P(s, x), by series for small x and continued fraction above."""
    if x <= 0:
        return 0.0
    if x < s + 1.0:
        term = 1.0 / s
        total = term
        n = 1
        while n < 500:
            term *= x / (s + n)
            total += term
            if abs(term) < abs(total) * 1e-12:
                break
            n += 1
        return total * math.exp(-x + s * math.log(x) - _log_gamma(s))

    # Continued fraction for Q(s, x), then P = 1 - Q.
    tiny = 1e-300
    b = x + 1.0 - s
    c = 1.0 / tiny
    d = 1.0 / b
    h = d
    for i in range(1, 500):
        an = -i * (i - s)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-12:
            break
    q = math.exp(-x + s * math.log(x) - _log_gamma(s)) * h
    return 1.0 - q


def _gamma_cdf(x: float, shape: float, scale: float) -> float:
    if x <= 0:
        return 0.0
    return _lower_incomplete_gamma_regularised(shape, x / scale)
