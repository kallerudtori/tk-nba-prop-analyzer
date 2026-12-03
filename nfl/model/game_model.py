"""
The game model: projected margin, total and win probability.

Predicts the home team's margin from opponent-adjusted efficiency, situational
rest, travel, altitude and weather. Fitted by ridge regression on completed
games.

**The market line is not an input, and cannot become one.** This module is in
`nfl/model/`, which `tests/test_anti_anchoring.py` scans: importing
`nfl.market` or any odds module fails the build. `predict()` takes a feature
dict and asserts it is market-free before using it.

**Home-field advantage is fitted, not assumed.** It has fallen from roughly 3
points historically to under 2 today. A model carrying a stale constant gives
away most of the edge it is hunting, since the whole target is about one point
of information the closing line lacks.

**Margin is modelled directly, with squared-error loss.** Not "did they
cover" — a classifier throws away the magnitude information that selectivity
depends on, and selectivity is where this system expects to find its edge.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

from core.anchoring import assert_market_free

logger = logging.getLogger(__name__)

MODEL_KIND = "game"
MODEL_VERSION = "0.1.0"

# Standard deviation of NFL game margin around a good prediction. Used to turn
# a projected margin into a win probability and a cover probability. Fitted
# from residuals during training; this is the starting value.
DEFAULT_MARGIN_SIGMA = 13.2

# Features the margin model consumes, in a fixed order so a stored coefficient
# vector always means the same thing.
FEATURE_ORDER = (
    "epa_advantage",
    "epa_pass_advantage",
    "epa_rush_advantage",
    "epa_early_advantage",
    "success_advantage",
    "explosive_rate_advantage",
    "rest_differential",
    "home_short_week",
    "away_short_week",
    "home_extended_rest",
    "away_extended_rest",
    "travel_miles_scaled",
    "altitude_gain_scaled",
    "wind_mph",
    "is_indoor",
    "is_divisional",
)


@dataclass
class GameModel:
    """
    A fitted margin model.

    `means` and `scales` standardise the inputs before the ridge penalty is
    applied. Without this the model is unusable: EPA advantages have a spread
    of about 0.05, so moving margin by a touchdown needs a coefficient near
    140, and an L2 penalty treats that as enormous. Unstandardised, ridge
    crushed every efficiency term and handed the model to sparse situational
    dummies, which then fit noise — "home on a short week" came out at +4.7
    points, with the sign backwards.
    """
    coefficients: np.ndarray = field(default_factory=lambda: np.zeros(len(FEATURE_ORDER)))
    intercept: float = 0.0          # fitted home-field advantage, in points
    sigma: float = DEFAULT_MARGIN_SIGMA
    n_train: int = 0
    version: str = MODEL_VERSION
    means: np.ndarray = field(default_factory=lambda: np.zeros(len(FEATURE_ORDER)))
    scales: np.ndarray = field(default_factory=lambda: np.ones(len(FEATURE_ORDER)))

    def as_params(self) -> dict:
        """
        Serialise for storage on a ModelVersion row.

        The standardisation vectors travel with the coefficients: without
        them the coefficients are meaningless, and a model reloaded without
        them would produce confident nonsense rather than failing.
        """
        return {
            "version": self.version,
            "intercept_home_field": round(self.intercept, 6),
            "sigma": round(self.sigma, 6),
            "n_train": self.n_train,
            "feature_order": list(FEATURE_ORDER),
            "coefficients": {
                name: float(c) for name, c in zip(FEATURE_ORDER, self.coefficients)
            },
            "means": {name: float(m) for name, m in zip(FEATURE_ORDER, self.means)},
            "scales": {name: float(v) for name, v in zip(FEATURE_ORDER, self.scales)},
        }

    @classmethod
    def from_params(cls, params: dict) -> "GameModel":
        """
        Rebuild a stored model.

        Reads by feature NAME rather than position, so adding a feature to
        FEATURE_ORDER cannot silently shift an old model's coefficients onto
        the wrong inputs — it just leaves the new feature at zero weight,
        which is the correct behaviour for a model that never saw it.
        """
        coefficients = params.get("coefficients", {})
        means = params.get("means", {})
        scales = params.get("scales", {})
        return cls(
            coefficients=np.array([float(coefficients.get(n, 0.0)) for n in FEATURE_ORDER]),
            intercept=float(params.get("intercept_home_field", 0.0)),
            sigma=float(params.get("sigma", DEFAULT_MARGIN_SIGMA)),
            n_train=int(params.get("n_train", 0)),
            version=params.get("version", MODEL_VERSION),
            means=np.array([float(means.get(n, 0.0)) for n in FEATURE_ORDER]),
            scales=np.array([float(scales.get(n, 1.0)) or 1.0 for n in FEATURE_ORDER]),
        )


def build_feature_vector(features: dict) -> np.ndarray:
    """
    Order a feature dict into the model's fixed vector.

    Missing values become 0, which after centring means "league average" —
    the right default for a team we know nothing about, and better than
    dropping the game.
    """
    assert_market_free(features, context="game model features")
    out = np.zeros(len(FEATURE_ORDER))
    for i, name in enumerate(FEATURE_ORDER):
        value = features.get(name)
        if value is None:
            continue
        if isinstance(value, bool):
            out[i] = 1.0 if value else 0.0
        else:
            try:
                out[i] = float(value)
            except (TypeError, ValueError):
                out[i] = 0.0
    return out


def normalise_features(raw: dict) -> dict:
    """
    Map raw matchup + situational inputs onto the model's feature names.

    Travel and altitude are scaled to roughly unit range so the ridge penalty
    treats them comparably to the EPA terms rather than crushing them for
    being measured in thousands.
    """
    out = {
        "epa_advantage": raw.get("epa_advantage"),
        "epa_pass_advantage": raw.get("epa_pass_advantage"),
        "epa_rush_advantage": raw.get("epa_rush_advantage"),
        "epa_early_advantage": raw.get("epa_early_advantage"),
        "success_advantage": raw.get("success_advantage"),
        "explosive_rate_advantage": raw.get("explosive_rate_advantage"),
        "rest_differential": raw.get("rest_differential"),
        "home_short_week": raw.get("home_short_week"),
        "away_short_week": raw.get("away_short_week"),
        "home_extended_rest": raw.get("home_extended_rest"),
        "away_extended_rest": raw.get("away_extended_rest"),
        "is_divisional": raw.get("is_divisional"),
        "is_indoor": raw.get("is_indoor"),
        "wind_mph": raw.get("wind_mph") or 0.0,
    }
    travel = raw.get("travel_miles")
    out["travel_miles_scaled"] = (travel / 1000.0) if travel is not None else 0.0
    gain = raw.get("altitude_gain_ft")
    out["altitude_gain_scaled"] = (gain / 1000.0) if gain is not None else 0.0
    return out


def fit(
    feature_rows: list[dict], margins: list[float], *, lam: float = 1.0
) -> GameModel:
    """
    Fit the margin model by ridge regression on standardised features.

    The intercept is left unpenalised and absorbs home-field advantage, so HFA
    is read off the fit rather than assumed — it has fallen from roughly 3
    points to under 2 over this sample, and a stale constant would give away
    most of the edge the model is hunting.
    """
    if not feature_rows:
        return GameModel()

    X_raw = np.vstack([build_feature_vector(f) for f in feature_rows])
    y = np.asarray(margins, dtype=float)

    means = X_raw.mean(axis=0)
    scales = X_raw.std(axis=0)
    # A constant column carries no information; leave it at zero rather than
    # dividing by ~0 and manufacturing a huge standardised value.
    scales[scales < 1e-8] = 1.0
    X = (X_raw - means) / scales

    X_aug = np.hstack([X, np.ones((X.shape[0], 1))])
    penalty = np.eye(X_aug.shape[1]) * lam
    penalty[-1, -1] = 0.0

    try:
        beta = np.linalg.solve(X_aug.T @ X_aug + penalty, X_aug.T @ y)
    except np.linalg.LinAlgError:
        logger.warning("margin fit failed; returning an empty model")
        return GameModel(n_train=len(y))

    residuals = y - X_aug @ beta
    sigma = float(np.std(residuals)) if len(residuals) > 1 else DEFAULT_MARGIN_SIGMA

    return GameModel(
        coefficients=beta[:-1],
        intercept=float(beta[-1]),
        sigma=max(sigma, 1.0),
        n_train=len(y),
        means=means,
        scales=scales,
    )


# ── Prediction ───────────────────────────────────────────────────────────────

@dataclass
class GameProjection:
    """
    The model's own view of a game. No market data — by construction.

    `margin` is positive when the home team is favoured, matching the
    convention of nflverse's `spread_line`, so the downstream edge computation
    is a plain subtraction with no sign juggling.
    """
    margin: float
    win_probability: float
    sigma: float
    attribution: dict
    features: dict


def _normal_cdf(z: float) -> float:
    from math import erf, sqrt

    return 0.5 * (1.0 + erf(z / sqrt(2.0)))


def predict(model: GameModel, raw_features: dict) -> GameProjection:
    """
    Project a game, emitting the attribution object alongside the number.

    The attribution is produced here, by the quantitative model, before any
    prose exists. Each factor's signed contribution in points is the actual
    coefficient times the actual feature value — so an explanation generated
    from it can only state reasons the model really used.
    """
    features = normalise_features(raw_features)
    assert_market_free(features, context="game model prediction")

    x_raw = build_feature_vector(features)
    x = (x_raw - model.means) / model.scales
    contributions = model.coefficients * x
    margin = float(contributions.sum() + model.intercept)

    # Win probability from the margin and the fitted residual spread.
    win_prob = _normal_cdf(margin / model.sigma) if model.sigma > 0 else 0.5

    factors = {
        name: round(float(c), 4)
        for name, c in zip(FEATURE_ORDER, contributions)
        if abs(c) >= 0.01     # drop terms that round to nothing in points
    }

    attribution = {
        "baseline": round(model.intercept, 4),
        "baseline_meaning": "fitted home-field advantage, in points",
        "factors": factors,
        "total": round(margin, 4),
        "model_version": model.version,
        "sigma": round(model.sigma, 3),
    }

    return GameProjection(
        margin=margin,
        win_probability=win_prob,
        sigma=model.sigma,
        attribution=attribution,
        features=features,
    )


def cover_probability(projection: GameProjection, spread: float) -> float:
    """
    P(home team covers `spread`), where spread is the home line.

    Used only downstream of the projection, in the edge computation — never to
    form the projection itself.
    """
    if projection.sigma <= 0:
        return 0.5
    return _normal_cdf((projection.margin + spread) / projection.sigma)
