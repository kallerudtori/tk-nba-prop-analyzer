"""
NFL team reference: identity, aliases, and stadium geography.

Two things live here that the rest of the NFL layer depends on.

**Aliases.** Franchises move, and nflverse uses the abbreviation that was
current at the time: STL/LA/LAR are the same franchise, as are SD/LAC and
OAK/LV. A backtest spanning 1999-2026 joins across all of them, so every
historical code resolves to one canonical team.

**Stadium coordinates**, for the weather lookup. Note what is deliberately
*not* here: a static dome flag used to decide whether weather matters. Roof
state is a property of the game, not the stadium — retractable roofs were
open or closed in 289 games since 2020 alone — so the authoritative signal is
the per-game `roof` value from the schedule (see `nfl.schedule`). The
`is_retractable` flag below only says which stadiums can vary.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class NflTeam:
    code: str
    name: str
    stadium: str
    latitude: float
    longitude: float
    altitude_ft: int
    timezone: str
    # Fixed roof: weather never applies.
    is_dome: bool = False
    # Roof can open or close; the per-game `roof` value decides.
    is_retractable: bool = False
    aliases: tuple = field(default_factory=tuple)


# Coordinates are stadium-centre to ~3 decimal places, which is far finer than
# any weather model's grid resolution.
TEAMS: tuple[NflTeam, ...] = (
    NflTeam("ARI", "Arizona Cardinals", "State Farm Stadium", 33.528, -112.263, 1070, "America/Phoenix", is_retractable=True),
    NflTeam("ATL", "Atlanta Falcons", "Mercedes-Benz Stadium", 33.755, -84.401, 1050, "America/New_York", is_retractable=True),
    NflTeam("BAL", "Baltimore Ravens", "M&T Bank Stadium", 39.278, -76.623, 30, "America/New_York"),
    NflTeam("BUF", "Buffalo Bills", "Highmark Stadium", 42.774, -78.787, 600, "America/New_York"),
    NflTeam("CAR", "Carolina Panthers", "Bank of America Stadium", 35.226, -80.853, 750, "America/New_York"),
    NflTeam("CHI", "Chicago Bears", "Soldier Field", 41.862, -87.617, 595, "America/Chicago"),
    NflTeam("CIN", "Cincinnati Bengals", "Paycor Stadium", 39.095, -84.516, 490, "America/New_York"),
    NflTeam("CLE", "Cleveland Browns", "Huntington Bank Field", 41.506, -81.699, 580, "America/New_York"),
    NflTeam("DAL", "Dallas Cowboys", "AT&T Stadium", 32.748, -97.093, 600, "America/Chicago", is_retractable=True),
    NflTeam("DEN", "Denver Broncos", "Empower Field at Mile High", 39.744, -105.020, 5280, "America/Denver"),
    NflTeam("DET", "Detroit Lions", "Ford Field", 42.340, -83.046, 600, "America/New_York", is_dome=True),
    NflTeam("GB", "Green Bay Packers", "Lambeau Field", 44.501, -88.062, 640, "America/Chicago"),
    NflTeam("HOU", "Houston Texans", "NRG Stadium", 29.685, -95.411, 50, "America/Chicago", is_retractable=True),
    NflTeam("IND", "Indianapolis Colts", "Lucas Oil Stadium", 39.760, -86.164, 715, "America/Indiana/Indianapolis", is_retractable=True),
    NflTeam("JAX", "Jacksonville Jaguars", "EverBank Stadium", 30.324, -81.637, 15, "America/New_York", aliases=("JAC",)),
    NflTeam("KC", "Kansas City Chiefs", "GEHA Field at Arrowhead", 39.049, -94.484, 890, "America/Chicago"),
    NflTeam("LAC", "Los Angeles Chargers", "SoFi Stadium", 33.953, -118.339, 115, "America/Los_Angeles", is_dome=True, aliases=("SD",)),
    NflTeam("LAR", "Los Angeles Rams", "SoFi Stadium", 33.953, -118.339, 115, "America/Los_Angeles", is_dome=True, aliases=("LA", "STL")),
    NflTeam("LV", "Las Vegas Raiders", "Allegiant Stadium", 36.091, -115.184, 2030, "America/Los_Angeles", is_dome=True, aliases=("OAK",)),
    NflTeam("MIA", "Miami Dolphins", "Hard Rock Stadium", 25.958, -80.239, 10, "America/New_York"),
    NflTeam("MIN", "Minnesota Vikings", "U.S. Bank Stadium", 44.974, -93.258, 840, "America/Chicago", is_dome=True),
    NflTeam("NE", "New England Patriots", "Gillette Stadium", 42.091, -71.264, 290, "America/New_York"),
    NflTeam("NO", "New Orleans Saints", "Caesars Superdome", 29.951, -90.081, 3, "America/Chicago", is_dome=True),
    NflTeam("NYG", "New York Giants", "MetLife Stadium", 40.814, -74.074, 20, "America/New_York"),
    NflTeam("NYJ", "New York Jets", "MetLife Stadium", 40.814, -74.074, 20, "America/New_York"),
    NflTeam("PHI", "Philadelphia Eagles", "Lincoln Financial Field", 39.901, -75.168, 40, "America/New_York"),
    NflTeam("PIT", "Pittsburgh Steelers", "Acrisure Stadium", 40.447, -80.016, 730, "America/New_York"),
    NflTeam("SEA", "Seattle Seahawks", "Lumen Field", 47.595, -122.332, 20, "America/Los_Angeles"),
    NflTeam("SF", "San Francisco 49ers", "Levi's Stadium", 37.403, -121.970, 20, "America/Los_Angeles"),
    NflTeam("TB", "Tampa Bay Buccaneers", "Raymond James Stadium", 27.976, -82.503, 25, "America/New_York"),
    NflTeam("TEN", "Tennessee Titans", "Nissan Stadium", 36.166, -86.771, 400, "America/Chicago"),
    NflTeam("WAS", "Washington Commanders", "Northwest Stadium", 38.908, -76.864, 200, "America/New_York", aliases=("WSH", "WFT")),
)

BY_CODE: dict[str, NflTeam] = {}
for _t in TEAMS:
    BY_CODE[_t.code] = _t
    for _a in _t.aliases:
        BY_CODE[_a] = _t


# Full-name lookup, for joining The Odds API (which says "Kansas City
# Chiefs") to nflverse (which says "KC"). Built from the table above so the
# two can never drift apart.
BY_NAME: dict[str, NflTeam] = {t.name.lower(): t for t in TEAMS}
# Nickname alone, which some feeds use.
BY_NICKNAME: dict[str, NflTeam] = {t.name.rsplit(" ", 1)[-1].lower(): t for t in TEAMS}


def resolve_by_name(name: str | None) -> NflTeam | None:
    """
    Team from a full display name, as The Odds API returns it.

    Falls back to the nickname so "Washington Commanders" and "Commanders"
    both resolve. Without this the odds feed cannot be joined to the schedule
    at all, and every game silently has no market.
    """
    if not name:
        return None
    key = name.strip().lower()
    if key in BY_NAME:
        return BY_NAME[key]
    nickname = key.rsplit(" ", 1)[-1]
    return BY_NICKNAME.get(nickname)


def resolve(code: str | None) -> NflTeam | None:
    """Canonical team for any historical or current abbreviation."""
    if not code:
        return None
    return BY_CODE.get(code.strip().upper())


def canonical_code(code: str | None) -> str | None:
    team = resolve(code)
    return team.code if team else None
