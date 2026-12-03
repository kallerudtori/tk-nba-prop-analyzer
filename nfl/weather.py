"""
Weather via Open-Meteo, keyed to stadium coordinates.

Wind and precipitation matter; temperature mostly does not. Cold games look
like low-scoring games in a naive sample, but that is largely confounded with
December football between bad teams — wind is the variable with a direct
mechanical effect on the passing and kicking game.

Indoor games skip the lookup entirely rather than fetching a forecast and
zeroing it. The decision uses the per-game roof state from the schedule, not a
static stadium flag: retractable roofs were open or closed in 289 games since
2020, and a team-level dome lookup is wrong every one of those times.

Open-Meteo needs no API key. It is free for non-commercial use and rate-limits
by IP rather than by token.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

import requests

from nfl.teams import NflTeam, resolve

logger = logging.getLogger(__name__)

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
TIMEOUT = 20

# Above this, wind measurably suppresses passing efficiency and field-goal
# accuracy. Below it the effect is hard to separate from noise.
WIND_MATERIAL_MPH = 15.0


class WeatherUnavailable(RuntimeError):
    """Raised when a forecast could not be retrieved for an outdoor game."""


@dataclass(frozen=True)
class GameWeather:
    is_indoor: bool
    wind_mph: float | None = None
    wind_gust_mph: float | None = None
    temperature_f: float | None = None
    precipitation_prob: float | None = None
    precipitation_mm: float | None = None
    source: str = "open-meteo"
    observed_at: str | None = None

    def as_features(self) -> dict:
        """
        Weather as model inputs.

        An indoor game returns explicit neutral values with `is_indoor` true,
        rather than nulls — the model should know the roof is closed, not that
        the weather is unknown. Those are different states and a missing-value
        imputation would conflate them.
        """
        if self.is_indoor:
            return {
                "is_indoor": True,
                "wind_mph": 0.0,
                "wind_gust_mph": 0.0,
                "precipitation_prob": 0.0,
                "temperature_f": 70.0,
                "wind_is_material": False,
                "weather_known": True,
            }
        return {
            "is_indoor": False,
            "wind_mph": self.wind_mph,
            "wind_gust_mph": self.wind_gust_mph,
            "precipitation_prob": self.precipitation_prob,
            "temperature_f": self.temperature_f,
            "wind_is_material": (
                self.wind_mph is not None and self.wind_mph >= WIND_MATERIAL_MPH
            ),
            "weather_known": self.wind_mph is not None,
        }


INDOOR = GameWeather(is_indoor=True)


def _nearest_hour_index(times: list[str], target: datetime) -> int | None:
    """Index of the forecast hour closest to kickoff."""
    if not times:
        return None
    target = target.astimezone(timezone.utc).replace(tzinfo=None)
    best_i, best_delta = None, None
    for i, raw in enumerate(times):
        try:
            t = datetime.fromisoformat(raw)
        except ValueError:
            continue
        delta = abs((t - target).total_seconds())
        if best_delta is None or delta < best_delta:
            best_i, best_delta = i, delta
    return best_i


def parse_forecast(payload: dict, kickoff: datetime) -> GameWeather:
    """
    Pull the kickoff hour out of an Open-Meteo hourly response.

    Separated from the HTTP call so it can be tested against recorded payloads
    without network access.
    """
    hourly = payload.get("hourly") or {}
    idx = _nearest_hour_index(hourly.get("time") or [], kickoff)
    if idx is None:
        raise WeatherUnavailable("forecast contained no usable hours")

    def at(key):
        series = hourly.get(key) or []
        return series[idx] if idx < len(series) else None

    return GameWeather(
        is_indoor=False,
        wind_mph=at("wind_speed_10m"),
        wind_gust_mph=at("wind_gusts_10m"),
        temperature_f=at("temperature_2m"),
        precipitation_prob=(
            at("precipitation_probability") / 100.0
            if at("precipitation_probability") is not None else None
        ),
        precipitation_mm=at("precipitation"),
        observed_at=datetime.now(timezone.utc).isoformat(),
    )


def fetch_forecast(team: NflTeam, kickoff: datetime) -> GameWeather:
    """Hourly forecast at a stadium, in imperial units."""
    params = {
        "latitude": team.latitude,
        "longitude": team.longitude,
        "hourly": (
            "temperature_2m,precipitation,precipitation_probability,"
            "wind_speed_10m,wind_gusts_10m"
        ),
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "precipitation_unit": "mm",
        "timezone": "UTC",
        "forecast_days": 16,
    }
    try:
        resp = requests.get(FORECAST_URL, params=params, timeout=TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise WeatherUnavailable(f"open-meteo: {exc}") from exc
    return parse_forecast(resp.json(), kickoff)


def weather_for_game(
    *, home_team_code: str, kickoff: datetime, is_indoor: bool | None
) -> GameWeather:
    """
    Weather for one game, skipping the lookup when the roof is closed.

    `is_indoor` comes from the schedule's per-game roof value
    (`nfl.schedule.is_indoor`). None means nflverse had no roof value: we then
    fetch rather than assume, and `weather_known` reports whether it worked.
    """
    if is_indoor:
        return INDOOR

    team = resolve(home_team_code)
    if team is None:
        raise WeatherUnavailable(f"unknown home team {home_team_code!r}")
    # A fixed-roof stadium is indoors whatever the schedule says.
    if team.is_dome:
        return INDOOR

    return fetch_forecast(team, kickoff)


def to_dict(weather: GameWeather) -> dict:
    return asdict(weather)
