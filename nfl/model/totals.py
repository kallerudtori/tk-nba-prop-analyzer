"""
Total-points model.

The pre-registered fallback when the sides model finds no edge, and the one
worth trying first: the totals market is thinner than the sides market, and
wind has a direct mechanical effect on passing and kicking that is plausibly
underpriced.

Predicts combined points from both offences' efficiency, both defences',
pace, and conditions. Three differences from the margin model, each because
totals behave differently from margins:

**Efficiency enters additively, not as a differential.** A margin depends on
the gap between two teams; a total depends on the sum. Two good offences
produce a high total even when they are evenly matched, which a differential
cannot express at all.

**Pace is a first-class input.** Plays per game varies far more than most
people assume, and a total is points-per-play times plays. The margin model
can ignore pace because it affects both sides roughly equally.

**Wind is modelled with a threshold, not linearly.** Below roughly 10 mph it
does almost nothing; above 15 it suppresses the deep passing game and field
goals materially. A linear term averages those regimes into a coefficient
that is wrong in both.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

from core.anchoring import assert_market_free

logger = logging.getLogger(__name__)

MODEL_KIND = "total"
MODEL_VERSION = "0.1.0"
DEFAULT_TOTAL_SIGMA = 13.0

# Wind below this does nothing measurable; the feature is the excess above it.
WIND_FLOOR_MPH = 10.0

FEATURE_ORDER = (
    "combined_off_epa",
    "combined_def_epa",
    "combined_pass_epa",
    "combined_rush_epa",
    "combined_explosive",
    "combined_pace",
    "wind_excess",
    "is_indoor",
    "precipitation_prob",
    "is_divisional",
    "combined_rest",
)


@dataclass
class TotalsModel:
    coefficients: np.ndarray = field(
        default_factory=lambda: np.zeros(len(FEATURE_ORDER)))
    intercept: float = 44.0        # fitted league-average total, in points
    sigma: float = DEFAULT_TOTAL_SIGMA
    n_train: int = 0
    version: str = MODEL_VERSION
    means: np.ndarray = field(default_factory=lambda: np.zeros(len(FEATURE_ORDER)))
    scales: np.ndarray = field(default_factory=lambda: np.ones(len(FEATURE_ORDER)))

    def as_params(self) -> dict:
        return {
            "version": self.version,
            "intercept_league_total": round(self.intercept, 6),
            "sigma": round(self.sigma, 6),
            "n_train": self.n_train,
            "feature_order": list(FEATURE_ORDER),
            "coefficients": {n: float(c) for n, c in zip(FEATURE_ORDER, self.coefficients)},
            "means": {n: float(m) for n, m in zip(FEATURE_ORDER, self.means)},
            "scales": {n: float(s) for n, s in zip(FEATURE_ORDER, self.scales)},
        }

    @classmethod
    def from_params(cls, params: dict) -> "TotalsModel":
        c, m, s = (params.get(k, {}) for k in ("coefficients", "means", "scales"))
        return cls(
            coefficients=np.array([float(c.get(n, 0.0)) for n in FEATURE_ORDER]),
            intercept=float(params.get("intercept_league_total", 44.0)),
            sigma=float(params.get("sigma", DEFAULT_TOTAL_SIGMA)),
            n_train=int(params.get("n_train", 0)),
            version=params.get("version", MODEL_VERSION),
            means=np.array([float(m.get(n, 0.0)) for n in FEATURE_ORDER]),
            scales=np.array([float(s.get(n, 1.0)) or 1.0 for n in FEATURE_ORDER]),
        )


def normalise_features(ratings, home: str, away: str, situational: dict) -> dict:
    """
    Build the totals feature row.

    Offence and defence are SUMMED across the two teams rather than
    differenced, because a total is about how much scoring both sides
    generate together.
    """
    def off(team, metric):
        return ratings.team_rating(team, metric, "off")

    def dfn(team, metric):
        return ratings.team_rating(team, metric, "def")

    wind = situational.get("wind_mph") or 0.0
    indoor = bool(situational.get("is_indoor"))

    features = {
        "combined_off_epa": off(home, "off_epa") + off(away, "off_epa"),
        # Defensive ratings suppress scoring, so a larger sum means MORE
        # points allowed between them.
        "combined_def_epa": dfn(home, "off_epa") + dfn(away, "off_epa"),
        "combined_pass_epa": off(home, "off_epa_pass") + off(away, "off_epa_pass"),
        "combined_rush_epa": off(home, "off_epa_rush") + off(away, "off_epa_rush"),
        "combined_explosive": (
            off(home, "off_explosive_rate") + off(away, "off_explosive_rate")
        ),
        "combined_pace": situational.get("combined_pace") or 0.0,
        # Only the excess above the floor matters; a 6 mph breeze is not wind.
        "wind_excess": 0.0 if indoor else max(0.0, float(wind) - WIND_FLOOR_MPH),
        "is_indoor": 1.0 if indoor else 0.0,
        "precipitation_prob": (
            0.0 if indoor else float(situational.get("precipitation_prob") or 0.0)
        ),
        "is_divisional": 1.0 if situational.get("is_divisional") else 0.0,
        "combined_rest": (
            (situational.get("home_rest_days") or 7)
            + (situational.get("away_rest_days") or 7)
        ),
    }
    assert_market_free(features, context="totals model features")
    return features


def build_feature_vector(features: dict) -> np.ndarray:
    assert_market_free(features, context="totals feature vector")
    out = np.zeros(len(FEATURE_ORDER))
    for i, name in enumerate(FEATURE_ORDER):
        v = features.get(name)
        if v is None:
            continue
        out[i] = 1.0 if isinstance(v, bool) and v else (0.0 if isinstance(v, bool) else float(v))
    return out


def fit(feature_rows: list[dict], totals: list[float], *, lam: float = 1.0) -> TotalsModel:
    """Ridge on standardised features; the intercept carries the league total."""
    if not feature_rows:
        return TotalsModel()

    X_raw = np.vstack([build_feature_vector(f) for f in feature_rows])
    y = np.asarray(totals, dtype=float)

    means = X_raw.mean(axis=0)
    scales = X_raw.std(axis=0)
    scales[scales < 1e-8] = 1.0
    X = (X_raw - means) / scales

    X_aug = np.hstack([X, np.ones((X.shape[0], 1))])
    penalty = np.eye(X_aug.shape[1]) * lam
    penalty[-1, -1] = 0.0
    try:
        beta = np.linalg.solve(X_aug.T @ X_aug + penalty, X_aug.T @ y)
    except np.linalg.LinAlgError:
        logger.warning("totals fit failed; returning an empty model")
        return TotalsModel(n_train=len(y))

    residuals = y - X_aug @ beta
    return TotalsModel(
        coefficients=beta[:-1], intercept=float(beta[-1]),
        sigma=max(float(np.std(residuals)), 1.0), n_train=len(y),
        means=means, scales=scales,
    )


@dataclass
class TotalProjection:
    total: float
    sigma: float
    attribution: dict
    features: dict


def predict(model: TotalsModel, features: dict) -> TotalProjection:
    assert_market_free(features, context="totals prediction")
    x_raw = build_feature_vector(features)
    x = (x_raw - model.means) / model.scales
    contributions = model.coefficients * x
    total = float(contributions.sum() + model.intercept)

    attribution = {
        "baseline": round(model.intercept, 4),
        "baseline_meaning": "fitted league-average total, in points",
        "factors": {
            n: round(float(c), 4)
            for n, c in zip(FEATURE_ORDER, contributions) if abs(c) >= 0.01
        },
        "total": round(total, 4),
        "model_version": model.version,
        "sigma": round(model.sigma, 3),
    }
    return TotalProjection(total=total, sigma=model.sigma,
                           attribution=attribution, features=features)


def prob_over(projection: TotalProjection, line: float) -> float:
    """P(combined points > line). Downstream of the projection, never inside it."""
    from math import erf, sqrt

    if projection.sigma <= 0:
        return 0.5
    z = (projection.total - line) / projection.sigma
    return 0.5 * (1.0 + erf(z / sqrt(2.0)))
