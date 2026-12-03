"""
Proper scoring rules for probabilistic forecasts.

Deliberately market-free. These were originally in `core.odds_math`, which is
registered in `core.anchoring.MARKET_MODULES` because every other function
there takes a price. That meant anything scoring a probability — including the
backtest and the calibration tracker — transitively imported a market module,
and the anti-anchoring test correctly rejected it.

Scoring a forecast against an outcome has nothing to do with the market, so it
belongs here where projection and evaluation code can both reach it.
"""
from __future__ import annotations

import math


def brier_score(prob: float, outcome: int) -> float:
    """Squared error of a probabilistic forecast. Lower is better; 0.25 = coin flip."""
    return (prob - outcome) ** 2


def log_loss(prob: float, outcome: int, clip: float = 1e-6) -> float:
    """Negative log likelihood, clipped so a confident miss is not infinite."""
    p = max(clip, min(1.0 - clip, prob))
    return -(math.log(p) if outcome else math.log(1.0 - p))
