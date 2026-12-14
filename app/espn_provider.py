from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx

logger = logging.getLogger("scorelive.espn")

ESPN_SITE_BASE = "https://site.api.espn.com"
ESPN_WEB_BASE = "https://site.web.api.espn.com"


@dataclass(frozen=True)
class LeagueDef:
    tournament_id: int
    season_id: int
    app_sport: str
    espn_sport: str
    espn_league: str
    name: str
    country: str
    featured: bool = True
    logo_url: Optional[str] = None


# All 21 ScoreLive sports mapped to ScoreLive metadata.
SPORTS_CATALOG: List[Dict[str, Any]] = [
    {"slug": "football", "name": "Football", "score_family": "football", "espn_sport": "soccer"},
    {"slug": "basketball", "name": "Basketball", "score_family": "periods", "espn_sport": "basketball"},
    {"slug": "tennis", "name": "Tennis", "score_family": "sets", "espn_sport": "tennis"},
    {"slug": "ice-hockey", "name": "Ice Hockey", "score_family": "periods", "espn_sport": "hockey"},
    {"slug": "baseball", "name": "Baseball", "score_family": "innings", "espn_sport": "baseball"},
    {"slug": "american-football", "name": "American Football", "score_family": "periods", "espn_sport": "football"},
    {"slug": "mma", "name": "MMA", "score_family": "fight", "espn_sport": "mma"},
    {"slug": "rugby", "name": "Rugby", "score_family": "periods", "espn_sport": "rugby"},
    {"slug": "aussie-rules", "name": "Aussie Rules", "score_family": "periods", "espn_sport": "australian-football"},
    {"slug": "cricket", "name": "Cricket", "score_family": "cricket", "espn_sport": "cricket"},
    {"slug": "handball", "name": "Handball", "score_family": "periods", "espn_sport": None},
    {"slug": "volleyball", "name": "Volleyball", "score_family": "sets", "espn_sport": None},
    {"slug": "table-tennis", "name": "Table Tennis", "score_family": "sets", "espn_sport": None},
    {"slug": "badminton", "name": "Badminton", "score_family": "sets", "espn_sport": None},
    {"slug": "esports", "name": "E-sports", "score_family": "sets", "espn_sport": None},
    {"slug": "futsal", "name": "Futsal", "score_family": "periods", "espn_sport": None},
    {"slug": "minifootball", "name": "Minifootball", "score_family": "periods", "espn_sport": None},
    {"slug": "floorball", "name": "Floorball", "score_family": "periods", "espn_sport": None},
    {"slug": "waterpolo", "name": "Water Polo", "score_family": "periods", "espn_sport": None},
    {"slug": "padel", "name": "Padel", "score_family": "sets", "espn_sport": None},
    {"slug": "snooker", "name": "Snooker", "score_family": "sets", "espn_sport": None},
]

APP_TO_ESPN_SPORT: Dict[str, str] = {
    s["slug"]: s["espn_sport"] for s in SPORTS_CATALOG if s["espn_sport"]
}
ESPN_TO_APP_SPORT: Dict[str, str] = {
    v: k for k, v in APP_TO_ESPN_SPORT.items()
}

SCORE_FAMILY_BY_APP_SPORT: Dict[str, str] = {
    s["slug"]: s["score_family"] for s in SPORTS_CATALOG
}

# Verified ESPN League Catalog (season_id = tournament_id + 10000 for unambiguous mapping)
LEAGUE_CATALOG: List[LeagueDef] = [
    LeagueDef(
        17,
        10017,
        "football",
        "soccer",
        "eng.1",
        "Premier League",
        "England",
        True,
        "https://a.espncdn.com/i/leaguelogos/soccer/500/23.png",
    ),
    LeagueDef(
        7,
        10007,
        "football",
        "soccer",
        "uefa.champions",
        "UEFA Champions League",
        "Europe",
        True,
        "https://a.espncdn.com/i/leaguelogos/soccer/500/2.png",
    ),
    LeagueDef(
        8,
        10008,
        "football",
        "soccer",
        "esp.1",
        "La Liga",
        "Spain",
        True,
        "https://a.espncdn.com/i/leaguelogos/soccer/500/15.png",
    ),
    LeagueDef(
        23,
        10023,
        "football",
        "soccer",
        "ita.1",
        "Serie A",
        "Italy",
        True,
        "https://a.espncdn.com/i/leaguelogos/soccer/500/12.png",
    ),
    LeagueDef(
        35,
        10035,
        "football",
        "soccer",
        "ger.1",
        "Bundesliga",
        "Germany",
        True,
        "https://a.espncdn.com/i/leaguelogos/soccer/500/10.png",
    ),
    LeagueDef(
        34,
        10034,
        "football",
        "soccer",
        "fra.1",
        "Ligue 1",
        "France",
        True,
        "https://a.espncdn.com/i/leaguelogos/soccer/500/9.png",
    ),
    LeagueDef(
        679,
        10679,
        "football",
        "soccer",
        "uefa.europa",
        "UEFA Europa League",
        "Europe",
        True,
        "https://a.espncdn.com/i/leaguelogos/soccer/500/2310.png",
    ),
    LeagueDef(
        242,
        10242,
        "football",
        "soccer",
        "usa.1",
        "MLS",
        "USA",
        True,
        "https://a.espncdn.com/i/leaguelogos/soccer/500/19.png",
    ),
    LeagueDef(
        352,
        10352,
        "football",
        "soccer",
        "mex.1",
        "Liga MX",
        "Mexico",
        False,
        "https://a.espncdn.com/i/leaguelogos/soccer/500/22.png",
    ),
    LeagueDef(
        16,
        10016,
        "football",
        "soccer",
        "fifa.world",
        "FIFA World Cup",
        "World",
        False,
        "https://a.espncdn.com/i/leaguelogos/soccer/500/4.png",
    ),
    LeagueDef(
        132,
        10132,
        "basketball",
        "basketball",
        "nba",
        "NBA",
        "USA",
        True,
        "https://a.espncdn.com/i/teamlogos/leagues/500/nba.png",
    ),
    LeagueDef(
        486,
        10486,
        "basketball",
        "basketball",
        "wnba",
        "WNBA",
        "USA",
        False,
        "https://a.espncdn.com/i/teamlogos/leagues/500/wnba.png",
    ),
    LeagueDef(
        2300,
        12300,
        "tennis",
        "tennis",
        "atp",
        "ATP Tour",
        "World",
        True,
        None,
    ),
    LeagueDef(
        2301,
        12301,
        "tennis",
        "tennis",
        "wta",
        "WTA Tour",
        "World",
        True,
        None,
    ),
    LeagueDef(
        234,
        10234,
        "ice-hockey",
        "hockey",
        "nhl",
        "NHL",
        "North America",
        True,
        "https://a.espncdn.com/i/teamlogos/leagues/500/nhl.png",
    ),
    LeagueDef(
        11205,
        21205,
        "baseball",
        "baseball",
        "mlb",
        "MLB",
        "USA",
        True,
        "https://a.espncdn.com/i/teamlogos/leagues/500/mlb.png",
    ),
    LeagueDef(
        9464,
        19464,
        "american-football",
        "football",
        "nfl",
        "NFL",
        "USA",
        True,
        "https://a.espncdn.com/i/teamlogos/leagues/500/nfl.png",
    ),
    LeagueDef(
        24501,
        34501,
        "mma",
        "mma",
        "ufc",
        "UFC",
        "World",
        True,
        "https://a.espncdn.com/i/teamlogos/leagues/500/ufc.png",
    ),
    LeagueDef(
        267979,
        277979,
        "rugby",
        "rugby",
        "267979",
        "Premiership Rugby",
        "England",
        False,
        None,
    ),
]


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    if isinstance(val, str):
        digits = re.findall(r"\d+", val)
        if digits:
            try:
                return int(digits[0])
            except ValueError:
                return default
    return default


def _extract_id_from_url(url: Optional[str]) -> Optional[int]:
    if not url:
        return None
    m = re.search(r"/(\d+)\.png", url)
    if m:
        return int(m.group(1))
    m2 = re.search(r"(\d+)(?:$|\?)", url)
    if m2:
        return int(m2.group(1))
    return None


def _parse_num_score(raw: Any) -> Optional[int]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, dict):
        if "value" in raw:
            return _parse_num_score(raw["value"])
        if "displayValue" in raw:
            return _parse_num_score(raw["displayValue"])
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            return int(float(stripped))
        except ValueError:
            return None
    return None


def _map_status(status_obj: Dict[str, Any]) -> Tuple[str, str]:
    """Maps ESPN status object into (normalized_status, display_clock)."""
    st_type = status_obj.get("type") or {}
    state = str(st_type.get("state") or "").lower()
    name = str(st_type.get("name") or "").upper()
    short_detail = str(st_type.get("shortDetail") or "").strip()
    display_clock = str(status_obj.get("displayClock") or "").strip()

    if "POSTPONE" in name:
        return "postponed", short_detail or "Postponed"
    if "CANCEL" in name:
        return "canceled", short_detail or "Canceled"
    if state == "in":
        clock = display_clock or short_detail or "LIVE"
        if clock and not clock.endswith("'") and clock.isdigit():
            clock = f"{clock}'"
        return "live", clock
    if state == "post" or st_type.get("completed") is True:
        return "finished", short_detail or display_clock or "FT"
    return "scheduled", short_detail or ""


def _to_espn_date(iso_or_ymd: Optional[str]) -> Optional[str]:
    if not iso_or_ymd:
        return None
    cleaned = iso_or_ymd.strip()
    if len(cleaned) >= 10:
        ymd = cleaned[:10].replace("-", "")
        if len(ymd) == 8 and ymd.isdigit():
            return ymd
    if len(cleaned) == 8 and cleaned.isdigit():
        return cleaned
    return None


class _TTLCache:
    """Simple bounded monotonic TTL cache for ESPN responses."""

    def __init__(self, max_entries: int = 512) -> None:
        self._max_entries = max_entries
        self._store: Dict[str, Tuple[float, Any]] = {}

    def get(self, key: str, ttl_seconds: float) -> Optional[Any]:
        entry = self._store.get(key)
        if entry is None:
            return None
        ts, value = entry
        if time.monotonic() - ts > ttl_seconds:
            self._store.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any) -> None:
        if len(self._store) >= self._max_entries:
            oldest_key = min(self._store.items(), key=lambda item: item[1][0])[0]
            self._store.pop(oldest_key, None)
        self._store[key] = (time.monotonic(), value)


class EspnProvider:
    """Async ESPN JSON API adapter normalized to ScoreLive gateway schemas."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        scoreboard_ttl: float = 20.0,
        static_ttl: float = 300.0,
    ) -> None:
        self._client = client
        self._scoreboard_ttl = scoreboard_ttl
        self._static_ttl = static_ttl
        self._cache = _TTLCache(max_entries=800)

        self._leagues_by_tid: Dict[int, LeagueDef] = {
            lg.tournament_id: lg for lg in LEAGUE_CATALOG
        }
        self._leagues_by_sid: Dict[int, LeagueDef] = {
            lg.season_id: lg for lg in LEAGUE_CATALOG
        }
        self._leagues_by_key: Dict[Tuple[str, str], LeagueDef] = {
            (lg.espn_sport, lg.espn_league): lg for lg in LEAGUE_CATALOG
        }

        # Context indexes so detail endpoints know which ESPN sport/league owns an ID
        self._event_context: Dict[int, Tuple[str, str, Dict[str, Any]]] = {}
        self._team_context: Dict[int, Tuple[str, str]] = {}
        self._player_context: Dict[int, Tuple[str, str]] = {}

    async def _fetch_json(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        ttl: float,
    ) -> Optional[Dict[str, Any]]:
        param_str = "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()) if v is not None)
        cache_key = f"{url}?{param_str}" if param_str else url
        cached = self._cache.get(cache_key, ttl)
        if cached is not None:
            return cached
        cleaned_params = {k: v for k, v in (params or {}).items() if v is not None}
        headers = {
            "Accept": "application/json",
            "User-Agent": "ScoreLive/2.0 (Flutter Sports Gateway)",
        }
        urls_to_try = [url]
        if url.startswith(ESPN_SITE_BASE):
            urls_to_try.append(url.replace(ESPN_SITE_BASE, ESPN_WEB_BASE, 1))

        for candidate_url in urls_to_try:
            try:
                resp = await self._client.get(candidate_url, params=cleaned_params, headers=headers)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if isinstance(data, dict):
                    self._cache.set(cache_key, data)
                    return data
            except (httpx.RequestError, ValueError) as exc:
                logger.debug("ESPN fetch error %s: %s", candidate_url, type(exc).__name__)
        return None

    async def health_check(self) -> bool:
        data = await self._fetch_json(
            f"{ESPN_SITE_BASE}/apis/site/v2/sports/soccer/eng.1/scoreboard",
            ttl=30.0,
        )
        return isinstance(data, dict)

    def list_sports(self) -> List[Dict[str, Any]]:
        return [
            {
                "slug": s["slug"],
                "name": s["name"],
                "score_family": s["score_family"],
                "espn_supported": s["espn_sport"] is not None,
            }
            for s in SPORTS_CATALOG
        ]

    def get_sport(self, slug: str) -> Optional[Dict[str, Any]]:
        for s in self.list_sports():
            if s["slug"] == slug:
                return s
        return None

    def list_tournaments(
        self,
        *,
        sport: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        query = (q or "").strip().lower()
        items: List[Dict[str, Any]] = []
        for lg in LEAGUE_CATALOG:
            if sport and lg.app_sport != sport:
                continue
            if query and query not in lg.name.lower() and query not in lg.country.lower():
                continue
            items.append(
                {
                    "id": lg.tournament_id,
                    "sport": lg.app_sport,
                    "name": lg.name,
                    "category_name": lg.country,
                    "logo_url": lg.logo_url,
                    "espn_league": lg.espn_league,
                    "season_id": lg.season_id,
                }
            )
        return items[:limit]

    def get_tournament(self, tournament_id: int) -> Optional[Dict[str, Any]]:
        lg = self._leagues_by_tid.get(tournament_id)
        if not lg:
            return None
        return {
            "id": lg.tournament_id,
            "sport": lg.app_sport,
            "name": lg.name,
            "category_name": lg.country,
            "logo_url": lg.logo_url,
            "espn_league": lg.espn_league,
            "season_id": lg.season_id,
        }

    def list_tournament_seasons(self, tournament_id: int) -> List[Dict[str, Any]]:
        lg = self._leagues_by_tid.get(tournament_id)
        if not lg:
            return []
        year = datetime.now(timezone.utc).year
        return [
            {
                "id": lg.season_id,
                "tournament_id": lg.tournament_id,
                "name": f"{lg.name} {year}/{str(year + 1)[-2:]}",
                "year": str(year),
            }
        ]

    def get_season(self, season_id: int) -> Optional[Dict[str, Any]]:
        lg = self._leagues_by_sid.get(season_id) or self._leagues_by_tid.get(season_id)
        if not lg:
            return None
        return {
            "id": lg.season_id,
            "tournament_id": lg.tournament_id,
            "sport": lg.app_sport,
            "name": lg.name,
            "logo_url": lg.logo_url,
            "espn_league": lg.espn_league,
        }

    def _normalize_competition(
        self,
        *,
        lg: LeagueDef,
        ev: Dict[str, Any],
        comp: Dict[str, Any],
        league_logo: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        competitors = comp.get("competitors") or []
        if len(competitors) < 2:
            return None

        home_c = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away_c = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

        def _parse_side(c: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[int], Optional[str]]:
            team = c.get("team") or c.get("athlete") or {}
            tid = _safe_int(c.get("id") or team.get("id"))
            if c.get("athlete") and not c.get("team"):
                name = team.get("displayName") or team.get("shortName") or "Player"
                logo = (team.get("headshot") or {}).get("href") or (team.get("flag") or {}).get("href")
            else:
                name = team.get("displayName") or team.get("name") or team.get("shortDisplayName") or "Team"
                logo = team.get("logo")
                if not logo and isinstance(team.get("logos"), list) and team["logos"]:
                    logo = team["logos"][0].get("href")
            short_name = team.get("abbreviation") or team.get("shortDisplayName") or name
            if tid:
                if c.get("athlete") and not c.get("team"):
                    self._player_context[tid] = (lg.espn_sport, lg.espn_league)
                else:
                    self._team_context[tid] = (lg.espn_sport, lg.espn_league)
            raw_score = c.get("score")
            num_score = _parse_num_score(raw_score)
            disp_score = str(raw_score) if raw_score not in (None, "") else None
            return (
                {
                    "id": tid,
                    "name": name,
                    "short_name": short_name,
                    "logo_url": logo,
                },
                num_score,
                disp_score,
            )

        home_obj, home_score, home_disp = _parse_side(home_c)
        away_obj, away_score, away_disp = _parse_side(away_c)

        ev_id = _safe_int(comp.get("id") or ev.get("id"))
        if ev_id <= 0:
            return None

        status_norm, clock = _map_status(comp.get("status") or ev.get("status") or {})
        start_utc = comp.get("date") or ev.get("date") or ""
        if start_utc and not start_utc.endswith("Z"):
            try:
                dt = datetime.fromisoformat(start_utc.replace("Z", "+00:00")).astimezone(timezone.utc)
                start_utc = dt.isoformat().replace("+00:00", "Z")
            except ValueError:
                pass

        winner: Optional[str] = None
        if home_c.get("winner") is True:
            winner = "home"
        elif away_c.get("winner") is True:
            winner = "away"
        elif status_norm == "finished" and home_score is not None and away_score is not None:
            if home_score > away_score:
                winner = "home"
            elif away_score > home_score:
                winner = "away"

        venue = ((comp.get("venue") or {}).get("fullName")) or ((comp.get("venue") or {}).get("shortName"))

        # Handle sets/linescores for tennis/basketball/hockey
        linescores_home_raw = home_c.get("linescores") or []
        linescores_away_raw = away_c.get("linescores") or []
        linescores_home = [ls.get("value") for ls in linescores_home_raw if "value" in ls]
        linescores_away = [ls.get("value") for ls in linescores_away_raw if "value" in ls]

        score_family = SCORE_FAMILY_BY_APP_SPORT.get(lg.app_sport, "football")
        if score_family == "tennis" and home_score is None and linescores_home_raw:
            home_score = sum(1 for ls in linescores_home_raw if ls.get("winner") is True)
            away_score = sum(1 for ls in linescores_away_raw if ls.get("winner") is True)
            home_disp = str(home_score)
            away_disp = str(away_score)
        score_payload: Optional[Dict[str, Any]] = None
        if home_score is not None or away_score is not None or status_norm in ("live", "finished"):
            score_payload = {
                "score_family": score_family,
                "home": home_score,
                "away": away_score,
                "display_home": home_disp,
                "display_away": away_disp,
            }
            if linescores_home or linescores_away:
                score_payload["home_periods"] = linescores_home
                score_payload["away_periods"] = linescores_away

        normalized = {
            "id": ev_id,
            "sport": lg.app_sport,
            "category_id": 0,
            "tournament_id": lg.tournament_id,
            "season_id": lg.season_id,
            "stage": {
                "id": lg.tournament_id,
                "name": lg.name,
                "logo_url": league_logo or lg.logo_url,
            },
            "round": (comp.get("type") or {}).get("text") if isinstance(comp.get("type"), dict) else None,
            "start_utc": start_utc,
            "status": status_norm,
            "clock": clock,
            "home": home_obj,
            "away": away_obj,
            "score": score_payload,
            "winner": winner,
            "venue": venue,
            "slug": f"{home_obj['name']}-vs-{away_obj['name']}".lower().replace(" ", "-"),
            "espn_sport": lg.espn_sport,
            "espn_league": lg.espn_league,
        }
        self._event_context[ev_id] = (lg.espn_sport, lg.espn_league, normalized)
        return normalized

    async def fetch_league_scoreboard(
        self,
        lg: LeagueDef,
        *,
        dates_ymd: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        url = f"{ESPN_SITE_BASE}/apis/site/v2/sports/{lg.espn_sport}/{lg.espn_league}/scoreboard"
        params = {"dates": dates_ymd} if dates_ymd else None
        data = await self._fetch_json(url, params=params, ttl=self._scoreboard_ttl)
        if not data:
            return []

        lgs = data.get("leagues") or []
        lg_logo = lg.logo_url
        if lgs and isinstance(lgs[0].get("logos"), list) and lgs[0]["logos"]:
            lg_logo = lgs[0]["logos"][0].get("href") or lg_logo

        events: List[Dict[str, Any]] = []
        for ev in data.get("events") or []:
            comps = ev.get("competitions") or []
            if comps:
                for comp in comps:
                    norm = self._normalize_competition(lg=lg, ev=ev, comp=comp, league_logo=lg_logo)
                    if norm:
                        events.append(norm)
            elif ev.get("groupings"):
                # Tennis ATP / WTA puts matches inside groupings[].competitions[]
                for grp in ev.get("groupings") or []:
                    for comp in grp.get("competitions") or []:
                        norm = self._normalize_competition(lg=lg, ev=ev, comp=comp, league_logo=lg_logo)
                        if norm:
                            events.append(norm)
        return events

    async def list_events(
        self,
        *,
        sport: Optional[str] = None,
        tournament_ids: Optional[List[int]] = None,
        statuses: Optional[List[str]] = None,
        from_utc: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        target_leagues: List[LeagueDef]
        if tournament_ids:
            target_leagues = [
                self._leagues_by_tid[tid] for tid in tournament_ids if tid in self._leagues_by_tid
            ]
        elif sport:
            target_leagues = [lg for lg in LEAGUE_CATALOG if lg.app_sport == sport]
        else:
            target_leagues = [lg for lg in LEAGUE_CATALOG if lg.featured]

        if not target_leagues:
            return []

        dates_ymd = _to_espn_date(from_utc)
        batches = await asyncio.gather(
            *(self.fetch_league_scoreboard(lg, dates_ymd=dates_ymd) for lg in target_leagues)
        )
        merged: List[Dict[str, Any]] = []
        seen: set[int] = set()
        for batch in batches:
            for item in batch:
                eid = item["id"]
                if eid in seen:
                    continue
                seen.add(eid)
                merged.append(item)

        if statuses:
            alias_map = {
                "live": "live",
                "inprogress": "live",
                "scheduled": "scheduled",
                "not_started": "scheduled",
                "upcoming": "scheduled",
                "finished": "finished",
                "completed": "finished",
                "decided_without_play": "finished",
                "postponed": "postponed",
                "canceled": "canceled",
                "cancelled": "canceled",
            }
            allowed = {alias_map.get(s.lower(), s.lower()) for s in statuses}
            merged = [e for e in merged if str(e.get("status", "")).lower() in allowed]

        if q:
            query = q.strip().lower()
            merged = [
                e
                for e in merged
                if query in str(e["home"]["name"]).lower()
                or query in str(e["away"]["name"]).lower()
                or query in str((e.get("stage") or {}).get("name", "")).lower()
            ]

        # Prioritize live first, then scheduled chronologically, then finished newest first
        rank = {"live": 0, "scheduled": 1, "postponed": 2, "finished": 3, "canceled": 4}
        merged.sort(key=lambda e: (rank.get(e.get("status", "scheduled"), 5), e.get("start_utc", "")))
        return merged[:limit]

    async def _resolve_event_summary(self, event_id: int) -> Optional[Tuple[str, str, Dict[str, Any]]]:
        ctx = self._event_context.get(event_id)
        if ctx:
            espn_sport, espn_league, _ = ctx
            data = await self._fetch_json(
                f"{ESPN_SITE_BASE}/apis/site/v2/sports/{espn_sport}/{espn_league}/summary",
                params={"event": str(event_id)},
                ttl=self._scoreboard_ttl,
            )
            if data:
                return espn_sport, espn_league, data

        # Fallback: probe featured leagues concurrently to find unknown event_id after cold start
        candidates = [(lg.espn_sport, lg.espn_league) for lg in LEAGUE_CATALOG if lg.featured]
        results = await asyncio.gather(
            *(
                self._fetch_json(
                    f"{ESPN_SITE_BASE}/apis/site/v2/sports/{sp}/{lslug}/summary",
                    params={"event": str(event_id)},
                    ttl=self._scoreboard_ttl,
                )
                for sp, lslug in candidates
            )
        )
        for (sp, lslug), payload in zip(candidates, results):
            if payload and (payload.get("header") or payload.get("boxscore")):
                self._event_context[event_id] = (sp, lslug, {})
                return sp, lslug, payload
        return None

    async def get_event(self, event_id: int) -> Optional[Dict[str, Any]]:
        ctx = self._event_context.get(event_id)
        if ctx and ctx[2]:
            return ctx[2]
        resolved = await self._resolve_event_summary(event_id)
        if not resolved:
            return None
        sp, lslug, summary = resolved
        lg = self._leagues_by_key.get((sp, lslug)) or LEAGUE_CATALOG[0]
        comps = ((summary.get("header") or {}).get("competitions") or [])
        if comps:
            norm = self._normalize_competition(
                lg=lg,
                ev=summary.get("header") or {},
                comp=comps[0],
                league_logo=lg.logo_url,
            )
            if norm:
                return norm
        return None

    async def get_event_extra(self, event_id: int) -> Dict[str, Any]:
        resolved = await self._resolve_event_summary(event_id)
        if not resolved:
            return {"venue": None, "attendance": None}
        _, _, summary = resolved
        game_info = summary.get("gameInfo") or {}
        venue = game_info.get("venue") or {}
        addr = venue.get("address") or {}
        return {
            "venue": {
                "name": venue.get("fullName") or venue.get("shortName"),
                "city": addr.get("city"),
                "country": addr.get("country"),
            }
            if venue
            else None,
            "attendance": game_info.get("attendance"),
            "has_odds": bool(summary.get("odds") or summary.get("pickcenter")),
        }

    def _build_statistics_slice(self, summary: Dict[str, Any]) -> Dict[str, Any]:
        teams = (summary.get("boxscore") or {}).get("teams") or []
        if len(teams) < 2:
            return {"periods": []}
        # ESPN boxscore.teams[].homeAway identifies sides cleanly
        home_t = next((t for t in teams if t.get("homeAway") == "home"), teams[0])
        away_t = next((t for t in teams if t.get("homeAway") == "away"), teams[1])
        home_stats = home_t.get("statistics") or []
        away_stats = away_t.get("statistics") or []
        away_by_name = {
            str(s.get("name") or s.get("label") or idx): s
            for idx, s in enumerate(away_stats)
        }

        items: List[Dict[str, Any]] = []
        for idx, hs in enumerate(home_stats):
            key = str(hs.get("name") or hs.get("label") or idx)
            as_ = away_by_name.get(key)
            if not as_ and idx < len(away_stats):
                as_ = away_stats[idx]
            label = str(hs.get("label") or hs.get("name") or "").strip()
            if not label:
                continue
            h_val = str(hs.get("displayValue") or "0")
            a_val = str((as_ or {}).get("displayValue") or "0")
            items.append(
                {
                    "name": label,
                    "key": key,
                    "home": h_val,
                    "away": a_val,
                }
            )
        if not items:
            return {"periods": []}
        return {
            "periods": [
                {
                    "period": "ALL",
                    "groups": [{"groupName": "Match Stats", "statisticsItems": items}],
                }
            ]
        }

    def _build_lineups_slice(self, summary: Dict[str, Any]) -> Dict[str, Any]:
        rosters = summary.get("rosters") or []
        if not rosters:
            return {}
        out: Dict[str, Any] = {"confirmed": True}
        for r in rosters:
            side = "home" if r.get("homeAway") == "home" else "away"
            players: List[Dict[str, Any]] = []
            for entry in r.get("roster") or []:
                ath = entry.get("athlete") or {}
                pid = _safe_int(ath.get("id"))
                pos = entry.get("position") or ath.get("position") or {}
                headshot = (ath.get("headshot") or {}).get("href")
                if not headshot and pid > 0:
                    headshot = f"https://a.espncdn.com/i/headshots/soccer/players/full/{pid}.png"
                players.append(
                    {
                        "player": {
                            "id": pid,
                            "name": ath.get("displayName") or ath.get("shortName") or "Player",
                            "shortName": ath.get("shortName") or ath.get("displayName"),
                            "position": pos.get("abbreviation") or pos.get("displayName") or "",
                            "headshot_url": headshot,
                        },
                        "shirtNumber": entry.get("jersey") or "",
                        "substitute": not bool(entry.get("starter", True)),
                        "captain": False,
                    }
                )
            out[side] = {
                "formation": r.get("formation") or "",
                "players": players,
            }
        return out

    def _build_incidents_slice(self, summary: Dict[str, Any]) -> Dict[str, Any]:
        key_events = summary.get("keyEvents") or []
        competitions = (summary.get("header") or {}).get("competitions") or []
        home_id: Optional[str] = None
        if competitions:
            for comp in competitions[0].get("competitors") or []:
                if comp.get("homeAway") == "home":
                    home_id = str(comp.get("id") or "")

        incidents: List[Dict[str, Any]] = []
        for idx, kev in enumerate(key_events):
            ev_type = kev.get("type") or {}
            t_slug = str(ev_type.get("type") or ev_type.get("text") or "").lower()
            clock_disp = str((kev.get("clock") or {}).get("displayValue") or "")
            time_num = _safe_int(clock_disp)
            team_id = str((kev.get("team") or {}).get("id") or "")
            is_home = (team_id == home_id) if (team_id and home_id) else None
            participants = kev.get("participants") or []
            p0 = (participants[0].get("athlete") or {}) if participants else {}
            mapped_type = "incident"
            if "goal" in t_slug or kev.get("scoringPlay"):
                mapped_type = "goal"
            elif "yellow" in t_slug or "red" in t_slug or "card" in t_slug:
                mapped_type = "card"
            elif "sub" in t_slug:
                mapped_type = "substitution"
            elif "kickoff" in t_slug or "halftime" in t_slug or "end" in t_slug:
                mapped_type = "period"
            incidents.append(
                {
                    "id": _safe_int(kev.get("id"), idx + 1),
                    "time": time_num,
                    "display_time": clock_disp,
                    "incidentType": mapped_type,
                    "incidentClass": t_slug,
                    "isHome": is_home,
                    "player": {
                        "id": _safe_int(p0.get("id")),
                        "name": p0.get("displayName") or p0.get("shortName") or kev.get("shortText") or kev.get("text") or "",
                    }
                    if (p0 or kev.get("text") or kev.get("shortText"))
                    else None,
                    "text": kev.get("text") or ev_type.get("text") or "",
                }
            )
        return {"incidents": incidents}

    async def list_event_slices(self, event_id: int) -> List[Dict[str, Any]]:
        resolved = await self._resolve_event_summary(event_id)
        if not resolved:
            return []
        _, _, summary = resolved
        slices: List[Dict[str, Any]] = []
        if (summary.get("boxscore") or {}).get("teams"):
            slices.append({"owner_kind": "event", "owner_id": event_id, "key": "statistics", "sub": "", "state": "ok", "has_payload": True})
        if summary.get("rosters"):
            slices.append({"owner_kind": "event", "owner_id": event_id, "key": "lineups", "sub": "", "state": "ok", "has_payload": True})
        if summary.get("keyEvents"):
            slices.append({"owner_kind": "event", "owner_id": event_id, "key": "incidents", "sub": "", "state": "ok", "has_payload": True})
        return slices

    async def get_event_slice(self, event_id: int, key: str) -> Optional[Dict[str, Any]]:
        resolved = await self._resolve_event_summary(event_id)
        if not resolved:
            return None
        _, _, summary = resolved
        payload: Optional[Dict[str, Any]] = None
        if key == "statistics":
            payload = self._build_statistics_slice(summary)
        elif key == "lineups":
            payload = self._build_lineups_slice(summary)
        elif key in ("incidents", "events"):
            payload = self._build_incidents_slice(summary)
        if payload is None:
            return None
        return {
            "data": {
                "owner_kind": "event",
                "owner_id": event_id,
                "key": key,
                "state": "ok",
                "has_payload": bool(payload),
                "payload": payload,
            }
        }

    async def get_standings(self, season_or_tournament_id: int) -> Optional[Dict[str, Any]]:
        lg = self._leagues_by_sid.get(season_or_tournament_id) or self._leagues_by_tid.get(
            season_or_tournament_id
        )
        if not lg:
            return None

        url = f"{ESPN_SITE_BASE}/apis/v2/sports/{lg.espn_sport}/{lg.espn_league}/standings"
        data = await self._fetch_json(url, ttl=self._static_ttl)
        if not data:
            return None

        tables: List[Dict[str, Any]] = []
        children = data.get("children") or []
        if not children and data.get("standings"):
            children = [{"name": lg.name, "standings": data.get("standings")}]

        for child in children:
            standings = child.get("standings") or {}
            entries = standings.get("entries") or []
            rows: List[Dict[str, Any]] = []
            for idx, entry in enumerate(entries, start=1):
                team = entry.get("team") or {}
                tid = _safe_int(team.get("id"))
                if tid:
                    self._team_context[tid] = (lg.espn_sport, lg.espn_league)
                logos = team.get("logos") or []
                logo_url = logos[0].get("href") if logos else None

                stats_map = {
                    str(s.get("name") or ""): s.get("value")
                    for s in (entry.get("stats") or [])
                    if s.get("name")
                }
                rank = _safe_int(stats_map.get("rank"), idx)
                matches = _safe_int(stats_map.get("gamesPlayed"))
                wins = _safe_int(stats_map.get("wins"))
                draws = _safe_int(stats_map.get("ties"))
                losses = _safe_int(stats_map.get("losses"))
                gf = _safe_int(stats_map.get("pointsFor"))
                ga = _safe_int(stats_map.get("pointsAgainst"))
                gd = (
                    int(stats_map["pointDifferential"])
                    if isinstance(stats_map.get("pointDifferential"), (int, float))
                    else (gf - ga)
                )
                points = _safe_int(stats_map.get("points"), wins * 3 + draws)

                rows.append(
                    {
                        "position": rank,
                        "team": {
                            "id": tid,
                            "name": team.get("displayName") or team.get("name") or "Team",
                            "short_name": team.get("abbreviation") or team.get("shortDisplayName"),
                            "logo_url": logo_url,
                        },
                        "matches": matches,
                        "wins": wins,
                        "draws": draws,
                        "losses": losses,
                        "scores_for": gf,
                        "scores_against": ga,
                        "goal_diff": gd,
                        "points": points,
                    }
                )
            if rows:
                tables.append({"name": child.get("name") or lg.name, "rows": rows})

        return {"tables": tables, "league": {"id": lg.tournament_id, "name": lg.name, "logo_url": lg.logo_url}}

    async def get_team(
        self,
        team_id: int,
        *,
        sport: Optional[str] = None,
        league: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        ctx = self._team_context.get(team_id)
        espn_sport = APP_TO_ESPN_SPORT.get(sport or "", sport or "") if sport else (ctx[0] if ctx else None)
        espn_league = league or (ctx[1] if ctx else None)

        candidates: List[Tuple[str, str]]
        if espn_sport and espn_league:
            candidates = [(espn_sport, espn_league)]
        else:
            candidates = [(lg.espn_sport, lg.espn_league) for lg in LEAGUE_CATALOG if lg.featured]

        team_data: Optional[Dict[str, Any]] = None
        chosen: Optional[Tuple[str, str]] = None
        for sp, lslug in candidates:
            res = await self._fetch_json(
                f"{ESPN_SITE_BASE}/apis/site/v2/sports/{sp}/{lslug}/teams/{team_id}",
                ttl=self._static_ttl,
            )
            if res and res.get("team"):
                team_data = res["team"]
                chosen = (sp, lslug)
                self._team_context[team_id] = chosen
                break
        if not team_data or not chosen:
            return None

        sp, lslug = chosen
        roster_res, sched_res = await asyncio.gather(
            self._fetch_json(
                f"{ESPN_SITE_BASE}/apis/site/v2/sports/{sp}/{lslug}/teams/{team_id}/roster",
                ttl=self._static_ttl,
            ),
            self._fetch_json(
                f"{ESPN_SITE_BASE}/apis/site/v2/sports/{sp}/{lslug}/teams/{team_id}/schedule",
                ttl=self._static_ttl,
            ),
        )

        lg = self._leagues_by_key.get(chosen)
        logos = team_data.get("logos") or []
        logo_url = logos[0].get("href") if logos else None
        record_items = (team_data.get("record") or {}).get("items") or []
        record_summary = record_items[0].get("summary") if record_items else None

        roster_list: List[Dict[str, Any]] = []
        raw_athletes = (roster_res or {}).get("athletes") or []
        for a in raw_athletes:
            # ESPN basketball/NFL may nest athletes under position groups with 'items'
            entries = a.get("items") if isinstance(a.get("items"), list) else [a]
            for entry in entries:
                pid = _safe_int(entry.get("id"))
                if pid:
                    self._player_context[pid] = chosen
                headshot = (entry.get("headshot") or {}).get("href")
                if not headshot and pid and sp == "soccer":
                    headshot = f"https://a.espncdn.com/i/headshots/soccer/players/full/{pid}.png"
                roster_list.append(
                    {
                        "id": pid,
                        "name": entry.get("displayName") or entry.get("fullName") or "Player",
                        "jersey": entry.get("jersey"),
                        "position": ((entry.get("position") or {}).get("displayName")) or ((entry.get("position") or {}).get("abbreviation")),
                        "age": entry.get("age"),
                        "headshot_url": headshot,
                    }
                )

        recent_events: List[Dict[str, Any]] = []
        if lg and sched_res:
            for ev in (sched_res.get("events") or [])[:15]:
                comps = ev.get("competitions") or []
                if comps:
                    norm = self._normalize_competition(
                        lg=lg, ev=ev, comp=comps[0], league_logo=lg.logo_url
                    )
                    if norm:
                        recent_events.append(norm)

        return {
            "id": team_id,
            "name": team_data.get("displayName") or team_data.get("name") or "Team",
            "short_name": team_data.get("abbreviation") or team_data.get("shortDisplayName"),
            "sport": ESPN_TO_APP_SPORT.get(sp, sp),
            "country": team_data.get("location") or (lg.country if lg else None),
            "logo_url": logo_url,
            "record_summary": record_summary,
            "league_name": (team_data.get("defaultLeague") or {}).get("name") or (lg.name if lg else None),
            "roster": roster_list[:30],
            "recent_events": recent_events,
        }

    async def get_player(
        self,
        player_id: int,
        *,
        sport: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        ctx = self._player_context.get(player_id)
        espn_sport = (
            APP_TO_ESPN_SPORT.get(sport, sport)
            if sport
            else (ctx[0] if ctx else "soccer")
        )
        sports_to_try = [espn_sport]
        for fallback_sp in ("soccer", "basketball", "tennis", "hockey", "football", "baseball"):
            if fallback_sp not in sports_to_try:
                sports_to_try.append(fallback_sp)

        athlete_data: Optional[Dict[str, Any]] = None
        chosen_sport = espn_sport
        for sp in sports_to_try:
            res = await self._fetch_json(
                f"{ESPN_WEB_BASE}/apis/common/v3/sports/{sp}/athletes/{player_id}",
                ttl=self._static_ttl,
            )
            if res and res.get("athlete"):
                athlete_data = res["athlete"]
                chosen_sport = sp
                break

        if not athlete_data:
            return None

        ov_res = await self._fetch_json(
            f"{ESPN_WEB_BASE}/apis/common/v3/sports/{chosen_sport}/athletes/{player_id}/overview",
            ttl=self._static_ttl,
        )

        team_obj = athlete_data.get("team") or {}
        team_logos = team_obj.get("logos") or []
        headshot_url = (athlete_data.get("headshot") or {}).get("href")
        if not headshot_url and chosen_sport == "soccer":
            headshot_url = f"https://a.espncdn.com/i/headshots/soccer/players/full/{player_id}.png"

        # Parse season stats from overview.statistics or athlete.statsSummary
        season_stats: List[Dict[str, Any]] = []
        stat_splits: List[Dict[str, Any]] = []
        ov_stats = (ov_res or {}).get("statistics") or {}
        disp_names = ov_stats.get("displayNames") or ov_stats.get("labels") or []
        splits = ov_stats.get("splits") or []
        team_id_str = str(team_obj.get("id") or "")
        if disp_names and isinstance(splits, list) and splits:
            # Prefer club league split with most appearances/starts matching player's active team
            team_splits = [
                sp_item for sp_item in splits
                if team_id_str and str(sp_item.get("teamId") or "") == team_id_str
            ] or splits
            chosen_split = max(
                team_splits,
                key=lambda s: _safe_int((s.get("stats") or [0])[0]),
            )
            for label, val in zip(disp_names, chosen_split.get("stats") or []):
                season_stats.append({"label": str(label), "value": str(val)})
            for sp_item in splits[:6]:
                items = [
                    {"label": str(lbl), "value": str(v)}
                    for lbl, v in zip(disp_names, sp_item.get("stats") or [])
                ]
                stat_splits.append(
                    {
                        "name": str(sp_item.get("displayName") or ""),
                        "items": items[:10],
                    }
                )
        elif isinstance(athlete_data.get("statsSummary"), dict):
            for st in athlete_data["statsSummary"].get("statistics") or []:
                lbl = st.get("displayName") or st.get("shortDisplayName") or st.get("abbreviation")
                val = st.get("displayValue")
                if lbl and val is not None:
                    season_stats.append({"label": str(lbl), "value": str(val)})

        # Recent games from overview.gameLog normalized into EventModel shape
        app_sport = ESPN_TO_APP_SPORT.get(chosen_sport, chosen_sport)
        recent_events: List[Dict[str, Any]] = []
        gamelog = (ov_res or {}).get("gameLog") or {}
        raw_ev = gamelog.get("events")
        if isinstance(raw_ev, dict):
            ev_list = list(raw_ev.values())
        elif isinstance(raw_ev, list):
            ev_list = raw_ev
        else:
            ev_list = []
        player_team_name = str(team_obj.get("displayName") or team_obj.get("shortDisplayName") or "Club")
        player_team_logo = team_logos[0].get("href") if team_logos else None
        player_team_id = _safe_int(team_obj.get("id"))
        for g in ev_list[:10]:
            opp = g.get("opponent") or {}
            opp_name = opp.get("displayName") or opp.get("abbreviation") or "Opponent"
            opp_logo = opp.get("logo")
            opp_id = _safe_int(opp.get("id"))
            at_vs = str(g.get("atVs") or "vs").lower()
            is_away = at_vs == "@"
            score_txt = str(g.get("score") or "")
            nums = re.findall(r"\d+", score_txt)
            team_pts = int(nums[0]) if len(nums) >= 2 else None
            opp_pts = int(nums[1]) if len(nums) >= 2 else None
            home_obj = (
                {"id": opp_id, "name": opp_name, "logo_url": opp_logo}
                if is_away
                else {"id": player_team_id, "name": player_team_name, "logo_url": player_team_logo}
            )
            away_obj = (
                {"id": player_team_id, "name": player_team_name, "logo_url": player_team_logo}
                if is_away
                else {"id": opp_id, "name": opp_name, "logo_url": opp_logo}
            )
            home_sc = opp_pts if is_away else team_pts
            away_sc = team_pts if is_away else opp_pts
            gid = _safe_int(g.get("eventId") or g.get("id"))
            if gid:
                recent_events.append(
                    {
                        "id": gid,
                        "sport": app_sport,
                        "tournament_id": 0,
                        "season_id": 0,
                        "stage": {"id": 0, "name": str(g.get("leagueName") or g.get("leagueAbbreviation") or "Match")},
                        "start_utc": str(g.get("gameDate") or ""),
                        "status": "finished",
                        "clock": str(g.get("gameResult") or "FT"),
                        "home": home_obj,
                        "away": away_obj,
                        "score": {
                            "score_family": SCORE_FAMILY_BY_APP_SPORT.get(app_sport, "football"),
                            "home": home_sc,
                            "away": away_sc,
                        }
                        if (home_sc is not None and away_sc is not None)
                        else None,
                    }
                )

        return {
            "id": player_id,
            "participant": {
                "id": player_id,
                "name": athlete_data.get("displayName") or athlete_data.get("fullName") or "Player",
                "short_name": athlete_data.get("shortName"),
                "sport": app_sport,
                "country": athlete_data.get("citizenship") or athlete_data.get("displayBirthPlace"),
                "logo_url": headshot_url,
                "age": athlete_data.get("age"),
                "dob": athlete_data.get("displayDOB"),
                "height": athlete_data.get("displayHeight"),
                "weight": athlete_data.get("displayWeight"),
                "jersey": athlete_data.get("displayJersey") or athlete_data.get("jersey"),
                "position": (athlete_data.get("position") or {}).get("displayName"),
                "team_id": _safe_int(team_obj.get("id")) if team_obj.get("id") else None,
                "team_name": team_obj.get("displayName"),
                "team_logo_url": team_logos[0].get("href") if team_logos else None,
                "season_stats": season_stats[:12],
                "stat_splits": stat_splits,
            },
            "recent_events": recent_events,
        }

    async def search(self, query: str, *, sport: Optional[str] = None) -> Dict[str, Any]:
        q_clean = query.strip()
        if not q_clean:
            return {"catalog": [], "events": [], "remote": []}

        search_v2_task = self._fetch_json(
            f"{ESPN_WEB_BASE}/apis/search/v2",
            params={"query": q_clean, "limit": 12},
            ttl=120.0,
        )
        events_task = self.list_events(sport=sport, q=q_clean, limit=15)
        search_res, events_res = await asyncio.gather(search_v2_task, events_task)

        catalog: List[Dict[str, Any]] = []
        seen_keys: set[Tuple[str, int]] = set()
        for group in (search_res or {}).get("results") or []:
            g_type = str(group.get("type") or "").lower()
            if g_type not in ("player", "team", "league"):
                continue
            for item in group.get("contents") or []:
                item_sport = str(item.get("sport") or "").lower()
                app_sp = ESPN_TO_APP_SPORT.get(item_sport, item_sport or "football")
                if sport and app_sp != sport:
                    continue
                img = (item.get("image") or {}).get("default")
                num_id = _extract_id_from_url(img) or _safe_int(item.get("id"))
                if num_id <= 0:
                    continue
                kind = "tournament" if g_type == "league" else g_type
                dedup_key = (kind, num_id)
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                if kind == "player" and item_sport:
                    self._player_context[num_id] = (item_sport, "")
                elif kind == "team" and item_sport:
                    self._team_context[num_id] = (item_sport, "")

                catalog.append(
                    {
                        "kind": kind,
                        "id": num_id,
                        "name": item.get("displayName") or "",
                        "sport": app_sp,
                        "subtitle": item.get("subtitle") or item_sport.title(),
                        "image_url": img,
                    }
                )

        # Also search matching leagues from our built-in catalog
        ql = q_clean.lower()
        for lg in LEAGUE_CATALOG:
            if sport and lg.app_sport != sport:
                continue
            if ql in lg.name.lower() or ql in lg.country.lower():
                if ("tournament", lg.tournament_id) not in seen_keys:
                    catalog.append(
                        {
                            "kind": "tournament",
                            "id": lg.tournament_id,
                            "name": lg.name,
                            "sport": lg.app_sport,
                            "subtitle": lg.country,
                            "image_url": lg.logo_url,
                        }
                    )

        return {"catalog": catalog[:24], "events": events_res, "remote": []}
