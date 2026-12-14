from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine, Dict, List, Optional, Tuple

import aiohttp
from curl_cffi import requests as c_requests
from fotmob import FotMob
from scrapling import Selector

logger = logging.getLogger("scorelive.fotmob")

ESPN_TO_FOTMOB_LEAGUES: Dict[str, int] = {
    "uefa.champions": 42,
    "eng.1": 47,
    "esp.1": 87,
    "ita.1": 55,
    "ger.1": 54,
    "fra.1": 53,
    "uefa.europa": 73,
    "uefa.europa.conf": 10216,
    "ksa.1": 536,
    "egy.1": 519,
    "mar.1": 530,
    "tun.1": 544,
    "alg.1": 516,
    "uae.1": 538,
    "qat.1": 535,
    "irq.1": 524,
    "kuw.1": 529,
    "caf.champions": 526,
    "afc.champions": 525,
    "caf.nations": 289,
    "eng.2": 48,
    "ned.1": 57,
    "por.1": 61,
    "tur.1": 71,
    "bel.1": 40,
    "sco.1": 64,
    "usa.1": 130,
    "mex.1": 230,
    "bra.1": 268,
    "arg.1": 112,
    "esp.copa_del_rey": 138,
    "eng.fa": 132,
    "eng.league_cup": 133,
    "fifa.world": 77,
    "uefa.euro": 50,
    "conmebol.america": 44,
    "lby.1": 16641,
    "jor.1": 929,
    "bhr.1": 846,
    "omn.1": 965,
    "lbn.1": 2295,
    "syr.1": 17243,
}

# Mapping from FotMob league IDs -> SofaScore uniqueTournament IDs for live/standings fallback
FOTMOB_TO_SOFASCORE_LEAGUES: Dict[str, int] = {
    "536": 955,   # Saudi Pro League
    "519": 808,   # Egyptian Premier League
    "530": 937,   # Morocco Botola Pro
    "544": 983,   # Tunisian Ligue 1
    "516": 826,   # Algerian Ligue 1
    "535": 952,   # Qatar Stars League
    "538": 971,   # UAE Pro League
    "524": 17118, # Iraqi Stars League
    "529": 928,   # Kuwait Premier League
    "526": 1054,  # CAF Champions League
    "525": 463,   # AFC Champions League
    "42": 7,      # UEFA Champions League
    "47": 17,     # Premier League
    "87": 8,      # LaLiga
    "55": 23,     # Serie A
    "54": 35,     # Bundesliga
    "53": 34,     # Ligue 1
}

_ESPN_SLUG_IS_SOFASCORE = {"lby.1", "jor.1", "bhr.1", "omn.1", "lbn.1", "syr.1"}


def normalize_league_id(raw_id: str) -> str:
    """Normalize a league ID or ESPN slug into a canonical FotMob/SofaScore ID."""
    cleaned = str(raw_id).strip()
    if cleaned in _ESPN_SLUG_IS_SOFASCORE:
        return f"ss_{ESPN_TO_FOTMOB_LEAGUES[cleaned]}"
    if cleaned in ESPN_TO_FOTMOB_LEAGUES:
        return str(ESPN_TO_FOTMOB_LEAGUES[cleaned])
    if cleaned.startswith("fotmob_"):
        cleaned = cleaned[len("fotmob_") :]
    return cleaned


def normalize_entity_id(raw_id: str) -> str:
    """Normalize match/team/player IDs consistently."""
    cleaned = str(raw_id).strip()
    for prefix in ("fotmob_", "espn_"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    return cleaned


class _TTLCache:
    """In-memory TTL cache supporting stale-on-error fallback."""

    def __init__(self) -> None:
        self._store: Dict[str, Tuple[float, float, Dict[str, Any]]] = {}

    def get_fresh(self, key: str) -> Optional[Dict[str, Any]]:
        entry = self._store.get(key)
        if entry is None:
            return None
        expires_at, _, payload = entry
        if time.monotonic() <= expires_at:
            return payload
        return None

    def get_stale(self, key: str) -> Optional[Dict[str, Any]]:
        entry = self._store.get(key)
        if entry is None:
            return None
        return entry[2]

    def set(self, key: str, ttl_seconds: float, payload: Dict[str, Any]) -> None:
        self._store[key] = (
            time.monotonic() + ttl_seconds,
            time.time(),
            payload,
        )


def _extract_fotmob_standings_rows(raw_table: Any) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not isinstance(raw_table, list):
        return rows
    for blk in raw_table:
        if not isinstance(blk, dict):
            continue
        tb = ((blk.get("data") or {}).get("table") or {}).get("all") or blk.get("table")
        if isinstance(tb, dict):
            tb = tb.get("all")
        if not isinstance(tb, list):
            continue
        for item in tb:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or "")
            scores_str = str(item.get("scoresStr") or "0-0")
            parts = scores_str.split("-")
            try:
                gf = int(parts[0].strip()) if len(parts) == 2 else 0
                ga = int(parts[1].strip()) if len(parts) == 2 else 0
            except ValueError:
                gf, ga = 0, 0
            rows.append(
                {
                    "pos": item.get("idx") or (len(rows) + 1),
                    "team_id": tid,
                    "team_name": item.get("name") or item.get("shortName") or "",
                    "short_name": item.get("shortName") or item.get("name") or "",
                    "logo": (
                        f"https://images.fotmob.com/image_resources/logo/teamlogo/{tid}.png"
                        if tid.isdigit()
                        else None
                    ),
                    "played": item.get("played") or 0,
                    "wins": item.get("wins") or 0,
                    "draws": item.get("draws") or 0,
                    "losses": item.get("losses") or 0,
                    "gf": gf,
                    "ga": ga,
                    "pts": item.get("pts") or 0,
                }
            )
        if rows:
            break
    return rows


class _ScraplingLiveScraper:
    """Scrapes live scores, standings, matches, teams, and players via `curl_cffi` +
    `scrapling.Selector` across SofaScore `/api/v1` and FotMob public pages without
    needing paid proxies.
    """

    def __init__(self) -> None:
        self._sess: Optional[c_requests.Session] = None

    def _session(self) -> c_requests.Session:
        if self._sess is None:
            self._sess = c_requests.Session(impersonate="chrome")
        return self._sess

    def _get_json(self, url: str) -> Optional[Dict[str, Any]]:
        try:
            r = self._session().get(url, timeout=12)
            if r.status_code != 200:
                return None
            data = r.json()
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _get_next_data(self, url: str) -> Optional[Dict[str, Any]]:
        try:
            r = self._session().get(url, timeout=12)
            if r.status_code != 200 or "__NEXT_DATA__" not in r.text:
                return None
            sel = Selector(r.text)
            raw = sel.css("#__NEXT_DATA__::text").get()
            if not raw:
                return None
            parsed = json.loads(raw)
            return ((parsed.get("props") or {}).get("pageProps") or {})
        except Exception:
            return None

    def fetch_live_sofascore(self) -> Dict[str, Any]:
        payload = self._get_json("https://www.sofascore.com/api/v1/sport/football/events/live")
        if not payload or not isinstance(payload.get("events"), list):
            raise ValueError("SofaScore live feed unavailable")

        matches: List[Dict[str, Any]] = []
        for ev in payload["events"]:
            if not isinstance(ev, dict):
                continue
            eid = ev.get("id")
            if not eid:
                continue
            tourn = (ev.get("tournament") or {}).get("uniqueTournament") or {}
            cat = (ev.get("tournament") or {}).get("category") or tourn.get("category") or {}
            ut_id = tourn.get("id")
            ht = ev.get("homeTeam") or {}
            at = ev.get("awayTeam") or {}
            hs = (ev.get("homeScore") or {}).get("current")
            as_ = (ev.get("awayScore") or {}).get("current")
            status = ev.get("status") or {}
            stype = str(status.get("type") or "").lower()
            start_ts = ev.get("startTimestamp")
            utc_iso = (
                datetime.fromtimestamp(int(start_ts), tz=timezone.utc).isoformat()
                if start_ts
                else None
            )
            # Compute elapsed live minute if available
            minute: Optional[int] = None
            t_info = ev.get("time") or {}
            cp_start = t_info.get("currentPeriodStartTimestamp")
            initial = t_info.get("initial")
            if cp_start and stype == "inprogress":
                elapsed = int((time.time() - float(cp_start)) / 60.0) + int((initial or 0) / 60)
                if 0 <= elapsed <= 130:
                    minute = elapsed

            matches.append(
                {
                    "id": f"ss_{eid}",
                    "league_id": f"ss_{ut_id}" if ut_id else "",
                    "leagueName": tourn.get("name") or (ev.get("tournament") or {}).get("name") or "",
                    "country": cat.get("name") or "",
                    "league_logo": (
                        f"https://api.sofascore.app/api/v1/unique-tournament/{ut_id}/image"
                        if ut_id
                        else None
                    ),
                    "home": {
                        "id": f"ss_{ht.get('id')}" if ht.get("id") else "",
                        "name": ht.get("name") or "",
                        "shortName": ht.get("shortName") or ht.get("nameCode") or ht.get("name") or "",
                        "score": hs if isinstance(hs, int) else 0,
                        "logo": (
                            f"https://api.sofascore.app/api/v1/team/{ht.get('id')}/image"
                            if ht.get("id")
                            else None
                        ),
                    },
                    "away": {
                        "id": f"ss_{at.get('id')}" if at.get("id") else "",
                        "name": at.get("name") or "",
                        "shortName": at.get("shortName") or at.get("nameCode") or at.get("name") or "",
                        "score": as_ if isinstance(as_, int) else 0,
                        "logo": (
                            f"https://api.sofascore.app/api/v1/team/{at.get('id')}/image"
                            if at.get("id")
                            else None
                        ),
                    },
                    "status": {
                        "started": stype in ("inprogress", "finished"),
                        "finished": stype == "finished",
                        "cancelled": stype == "canceled",
                        "utcTime": utc_iso,
                        "minute": minute,
                        "description": status.get("description") or "",
                    },
                }
            )
        return {"count": len(matches), "matches": matches}

    def fetch_live_fotmob_leagues(self) -> List[Dict[str, Any]]:
        """Scrapes live/ongoing Arabic & top league matches from FotMob public pages."""
        from concurrent.futures import ThreadPoolExecutor

        target_ids = ["536", "519", "530", "544", "516", "535", "538", "524", "529", "42", "47", "87"]

        def _scrape_one(lid: str) -> List[Dict[str, Any]]:
            page = self._get_next_data(f"https://www.fotmob.com/leagues/{lid}/overview/league")
            if not page:
                return []
            details = page.get("details") or {}
            lname = details.get("name") or ""
            country = details.get("country") or ""
            fx = page.get("fixtures") or {}
            all_matches = fx.get("allMatches") or ((page.get("overview") or {}).get("leagueOverviewMatches")) or []
            out: List[Dict[str, Any]] = []
            for m in all_matches:
                if not isinstance(m, dict):
                    continue
                st = m.get("status") or {}
                if st.get("started") and not st.get("finished") and not st.get("cancelled"):
                    h = m.get("home") or {}
                    a = m.get("away") or {}
                    out.append(
                        {
                            "id": str(m.get("id") or ""),
                            "league_id": lid,
                            "leagueName": lname,
                            "country": country,
                            "league_logo": f"https://images.fotmob.com/image_resources/logo/leaguelogo/dark/{lid}.png",
                            "home": {
                                "id": str(h.get("id") or ""),
                                "name": h.get("name") or "",
                                "shortName": h.get("shortName") or h.get("name") or "",
                                "score": h.get("score") or 0,
                                "logo": f"https://images.fotmob.com/image_resources/logo/teamlogo/{h.get('id')}.png" if h.get("id") else None,
                            },
                            "away": {
                                "id": str(a.get("id") or ""),
                                "name": a.get("name") or "",
                                "shortName": a.get("shortName") or a.get("name") or "",
                                "score": a.get("score") or 0,
                                "logo": f"https://images.fotmob.com/image_resources/logo/teamlogo/{a.get('id')}.png" if a.get("id") else None,
                            },
                            "status": st,
                        }
                    )
            return out

        out_all: List[Dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            for res in pool.map(_scrape_one, target_ids):
                out_all.extend(res)
        return out_all

    def fetch_standings(self, norm_id: str) -> Dict[str, Any]:
        # 1. SofaScore league ID (`ss_16641`, etc.)
        ss_tid: Optional[str] = None
        if norm_id.startswith("ss_"):
            ss_tid = norm_id[3:]
        elif norm_id.isdigit():
            # Try FotMob HTML page via Scrapling first for canonical FotMob table
            page = self._get_next_data(f"https://www.fotmob.com/leagues/{norm_id}/table/league")
            if page:
                table = page.get("table") or ((page.get("fallback") or {}).get("table"))
                rows = _extract_fotmob_standings_rows(table)
                if rows:
                    return {"league_id": norm_id, "standings": rows, "raw": {"table": table}}
            if norm_id in FOTMOB_TO_SOFASCORE_LEAGUES:
                ss_tid = str(FOTMOB_TO_SOFASCORE_LEAGUES[norm_id])

        if ss_tid and ss_tid.isdigit():
            seasons_resp = self._get_json(f"https://www.sofascore.com/api/v1/unique-tournament/{ss_tid}/seasons")
            seasons = (seasons_resp or {}).get("seasons") or []
            if seasons:
                sid = seasons[0].get("id")
                st_resp = self._get_json(
                    f"https://www.sofascore.com/api/v1/unique-tournament/{ss_tid}/season/{sid}/standings/total"
                )
                rows: List[Dict[str, Any]] = []
                for grp in (st_resp or {}).get("standings") or []:
                    for r in grp.get("rows") or []:
                        tm = r.get("team") or {}
                        tid = tm.get("id")
                        rows.append(
                            {
                                "pos": r.get("position") or (len(rows) + 1),
                                "team_id": f"ss_{tid}" if tid else "",
                                "team_name": tm.get("name") or "",
                                "short_name": tm.get("shortName") or tm.get("nameCode") or tm.get("name") or "",
                                "logo": f"https://api.sofascore.app/api/v1/team/{tid}/image" if tid else None,
                                "played": r.get("matches") or 0,
                                "wins": r.get("wins") or 0,
                                "draws": r.get("draws") or 0,
                                "losses": r.get("losses") or 0,
                                "gf": r.get("scoresFor") or 0,
                                "ga": r.get("scoresAgainst") or 0,
                                "pts": r.get("points") or 0,
                            }
                        )
                    if rows:
                        break
                if rows:
                    return {"league_id": norm_id, "standings": rows, "raw": st_resp}
        raise ValueError(f"Standings unavailable for {norm_id}")

    def fetch_match(self, norm_id: str) -> Dict[str, Any]:
        if norm_id.startswith("ss_"):
            eid = norm_id[3:]
            ev = self._get_json(f"https://www.sofascore.com/api/v1/event/{eid}")
            if not ev:
                raise ValueError(f"SofaScore match {eid} unavailable")
            stats = self._get_json(f"https://www.sofascore.com/api/v1/event/{eid}/statistics")
            lineups = self._get_json(f"https://www.sofascore.com/api/v1/event/{eid}/lineups")
            incidents = self._get_json(f"https://www.sofascore.com/api/v1/event/{eid}/incidents")
            return {
                "match_id": norm_id,
                "raw": {
                    "event": ev.get("event"),
                    "statistics": (stats or {}).get("statistics") or [],
                    "lineups": lineups or {},
                    "incidents": (incidents or {}).get("incidents") or [],
                },
            }
        page = self._get_next_data(f"https://www.fotmob.com/match/{norm_id}")
        if page:
            return {"match_id": norm_id, "raw": page}
        raise ValueError(f"Match {norm_id} unavailable")

    def fetch_team(self, norm_id: str) -> Dict[str, Any]:
        if norm_id.startswith("ss_"):
            tid = norm_id[3:]
            tm = self._get_json(f"https://www.sofascore.com/api/v1/team/{tid}")
            pl = self._get_json(f"https://www.sofascore.com/api/v1/team/{tid}/players")
            if not tm:
                raise ValueError(f"SofaScore team {tid} unavailable")
            return {
                "team_id": norm_id,
                "logo_url": f"https://api.sofascore.app/api/v1/team/{tid}/image",
                "raw": {**(tm.get("team") or {}), "squad": (pl or {}).get("players") or []},
            }
        page = self._get_next_data(f"https://www.fotmob.com/teams/{norm_id}/overview/team")
        if page:
            return {
                "team_id": norm_id,
                "logo_url": f"https://images.fotmob.com/image_resources/logo/teamlogo/{norm_id}.png",
                "raw": page,
            }
        raise ValueError(f"Team {norm_id} unavailable")

    def fetch_player(self, norm_id: str) -> Dict[str, Any]:
        if norm_id.startswith("ss_"):
            pid = norm_id[3:]
            pl = self._get_json(f"https://www.sofascore.com/api/v1/player/{pid}")
            if not pl or not isinstance(pl.get("player"), dict):
                raise ValueError(f"SofaScore player {pid} unavailable")
            return {
                "player_id": norm_id,
                "photo_url": f"https://api.sofascore.app/api/v1/player/{pid}/image",
                "raw": pl["player"],
            }
        page = self._get_next_data(f"https://www.fotmob.com/players/{norm_id}/player")
        if page:
            return {
                "player_id": norm_id,
                "photo_url": f"https://images.fotmob.com/image_resources/logo/playerimages/{norm_id}.png",
                "raw": page,
            }
        raise ValueError(f"Player {norm_id} unavailable")


def _normalize_espn_football_event(ev: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(ev, dict):
        return None
    if ev.get("sport") not in (None, "football"):
        return None
    eid = ev.get("id")
    if not eid:
        return None
    st_raw = str(ev.get("status") or "").lower()
    ht = ev.get("homeTeam") or {}
    at = ev.get("awayTeam") or {}
    tid = ev.get("tournament_id")
    return {
        "id": str(eid),
        "league_id": str(tid) if tid else "",
        "leagueName": ev.get("tournament_name") or "",
        "country": ev.get("category_name") or "",
        "home": {
            "id": str(ht.get("id") or ""),
            "name": ht.get("name") or "",
            "shortName": ht.get("shortName") or ht.get("name") or "",
            "score": (ev.get("homeScore") or {}).get("current") or 0,
            "logo": ht.get("logo"),
        },
        "away": {
            "id": str(at.get("id") or ""),
            "name": at.get("name") or "",
            "shortName": at.get("shortName") or at.get("name") or "",
            "score": (ev.get("awayScore") or {}).get("current") or 0,
            "logo": at.get("logo"),
        },
        "status": {
            "started": st_raw in ("live", "inprogress", "finished", "completed"),
            "finished": st_raw in ("finished", "completed"),
            "cancelled": st_raw in ("canceled", "cancelled"),
            "utcTime": ev.get("startTimestamp"),
            "minute": ev.get("minute"),
        },
    }


class FotMobLiveProvider:
    """Async live provider combining Scrapling + curl_cffi (SofaScore & FotMob web)
    with TTL caching, stale-on-error fallback, and ESPN fallback.
    """

    TTL_LIVE = 20.0
    TTL_MATCH = 20.0
    TTL_STANDINGS = 900.0
    TTL_TEAM = 3600.0
    TTL_PLAYER = 3600.0

    def __init__(
        self,
        proxy_url: Optional[str] = None,
        fotmob_client: Optional[Any] = None,
        espn_provider: Optional[Any] = None,
    ) -> None:
        self._proxy_url = proxy_url or os.environ.get("FOTMOB_PROXY_URL") or None
        self._custom_client = fotmob_client
        self._fm = fotmob_client or FotMob(proxy_url=self._proxy_url)
        self._owns_fm = fotmob_client is None
        self._scraper = _ScraplingLiveScraper()
        self._espn = espn_provider
        self._cache = _TTLCache()

    async def start(self) -> None:
        if hasattr(self._fm, "_api") and hasattr(self._fm._api, "_ensure_session"):
            await self._fm._api._ensure_session()
            if getattr(self._fm._api, "session", None) is not None:
                self._fm._api.session._timeout = aiohttp.ClientTimeout(total=10)

    async def close(self) -> None:
        if self._owns_fm and hasattr(self._fm, "close"):
            await self._fm.close()

    async def _fetch_with_cache(
        self,
        cache_key: str,
        ttl: float,
        fetcher: Callable[[], Coroutine[Any, Any, Dict[str, Any]]],
        espn_fallback: Optional[Callable[[], Coroutine[Any, Any, Optional[Dict[str, Any]]]]] = None,
    ) -> Dict[str, Any]:
        fresh = self._cache.get_fresh(cache_key)
        if fresh is not None:
            return {**fresh, "cached": True, "stale": False}

        try:
            data = await fetcher()
            if not isinstance(data, dict):
                raise ValueError("Non-JSON or non-dict payload from upstream")
            envelope = {
                "source": "scrapling_live" if self._custom_client is None else "fotmob",
                "cached": False,
                "stale": False,
                "fetched_at": int(time.time()),
                "data": data,
            }
            self._cache.set(cache_key, ttl, envelope)
            return envelope
        except Exception as exc:
            logger.warning("Upstream failed for %s (%s)", cache_key, exc)
            stale = self._cache.get_stale(cache_key)
            if stale is not None:
                return {**stale, "cached": True, "stale": True}
            if espn_fallback is not None:
                try:
                    fb = await espn_fallback()
                    if fb is not None:
                        envelope = {
                            "source": "espn_fallback",
                            "cached": False,
                            "stale": False,
                            "fetched_at": int(time.time()),
                            "data": fb,
                        }
                        self._cache.set(cache_key, min(ttl, 60.0), envelope)
                        return envelope
                except Exception as fb_exc:
                    logger.warning("ESPN fallback failed for %s (%s)", cache_key, fb_exc)
            raise

    async def get_live(self) -> Dict[str, Any]:
        async def _fetch() -> Dict[str, Any]:
            if self._custom_client is not None:
                games = await self._custom_client.live_games()
                if not isinstance(games, list):
                    raise ValueError("Invalid live_games payload")
                return {
                    "count": len(games),
                    "matches": [
                        {
                            "id": str(m.get("id", "")),
                            "league_id": str(m.get("leagueId", "")) if m.get("leagueId") else None,
                            "home": m.get("home"),
                            "away": m.get("away"),
                            "status": m.get("status"),
                            "time": m.get("time"),
                        }
                        for m in games
                        if isinstance(m, dict)
                    ],
                }
            # Combine SofaScore + FotMob Arabic leagues + ESPN football live events
            ss_task = asyncio.to_thread(self._scraper.fetch_live_sofascore)
            espn_task = (
                self._espn.list_events(sport="football", statuses=["live"], limit=60)
                if self._espn is not None
                else asyncio.sleep(0, result=[])
            )
            ss_res, espn_res = await asyncio.gather(ss_task, espn_task, return_exceptions=True)
            matches: List[Dict[str, Any]] = []
            if isinstance(ss_res, dict):
                matches.extend(ss_res.get("matches") or [])
            if not matches:
                try:
                    fm_live = await asyncio.to_thread(self._scraper.fetch_live_fotmob_leagues)
                    matches.extend(fm_live)
                except Exception:
                    pass
            if isinstance(espn_res, list):
                seen_ids = {str(m.get("id")) for m in matches}
                for ev in espn_res:
                    norm = _normalize_espn_football_event(ev)
                    if norm and norm["id"] not in seen_ids:
                        seen_ids.add(norm["id"])
                        matches.append(norm)
            return {"count": len(matches), "matches": matches}

        async def _espn_fb() -> Optional[Dict[str, Any]]:
            if self._espn is None:
                return None
            events = await self._espn.list_events(sport="football", statuses=["live"], limit=60)
            norm = [n for n in (_normalize_espn_football_event(e) for e in events) if n is not None]
            return {"count": len(norm), "matches": norm}

        return await self._fetch_with_cache("live", self.TTL_LIVE, _fetch, _espn_fb)

    async def get_standings(self, league_id: str) -> Dict[str, Any]:
        norm_id = normalize_league_id(league_id)

        async def _fetch() -> Dict[str, Any]:
            if self._custom_client is not None:
                if not norm_id.isdigit():
                    raise ValueError(f"Unsupported FotMob league ID: {league_id}")
                raw = await self._custom_client.standings(int(norm_id))
                if not isinstance(raw, dict):
                    raise ValueError("Invalid standings payload")
                return {"league_id": norm_id, "raw": raw}
            return await asyncio.to_thread(self._scraper.fetch_standings, norm_id)

        async def _espn_fb() -> Optional[Dict[str, Any]]:
            if self._espn is None:
                return None
            slug = league_id
            if norm_id.isdigit():
                for espn_s, fm_id in ESPN_TO_FOTMOB_LEAGUES.items():
                    if str(fm_id) == norm_id:
                        slug = espn_s
                        break
            if "." not in slug:
                return None
            return await self._espn.get_standings(slug)

        return await self._fetch_with_cache(
            f"standings:{norm_id}",
            self.TTL_STANDINGS,
            _fetch,
            _espn_fb,
        )

    async def get_match(self, match_id: str) -> Dict[str, Any]:
        norm_id = normalize_entity_id(match_id)

        async def _fetch() -> Dict[str, Any]:
            if self._custom_client is not None:
                if not norm_id.isdigit():
                    raise ValueError(f"Invalid match ID: {match_id}")
                raw = await self._custom_client.get_match_details(int(norm_id))
                if not isinstance(raw, dict):
                    raise ValueError("Invalid match details payload")
                return {"match_id": norm_id, "raw": raw}
            return await asyncio.to_thread(self._scraper.fetch_match, norm_id)

        return await self._fetch_with_cache(f"match:{norm_id}", self.TTL_MATCH, _fetch)

    async def get_team(self, team_id: str) -> Dict[str, Any]:
        norm_id = normalize_entity_id(team_id)

        async def _fetch() -> Dict[str, Any]:
            if self._custom_client is not None:
                if not norm_id.isdigit():
                    raise ValueError(f"Invalid team ID: {team_id}")
                raw = await self._custom_client.get_team(int(norm_id))
                if not isinstance(raw, dict):
                    raise ValueError("Invalid team payload")
                return {
                    "team_id": norm_id,
                    "logo_url": self._custom_client.get_team_logo(int(norm_id)),
                    "raw": raw,
                }
            return await asyncio.to_thread(self._scraper.fetch_team, norm_id)

        return await self._fetch_with_cache(f"team:{norm_id}", self.TTL_TEAM, _fetch)

    async def get_player(self, player_id: str) -> Dict[str, Any]:
        norm_id = normalize_entity_id(player_id)

        async def _fetch() -> Dict[str, Any]:
            if self._custom_client is not None:
                if not norm_id.isdigit():
                    raise ValueError(f"Invalid player ID: {player_id}")
                raw = await self._custom_client.get_player(int(norm_id))
                if not isinstance(raw, dict):
                    raise ValueError("Invalid player payload")
                return {
                    "player_id": norm_id,
                    "photo_url": self._custom_client.get_player_image(int(norm_id)),
                    "raw": raw,
                }
            return await asyncio.to_thread(self._scraper.fetch_player, norm_id)

        return await self._fetch_with_cache(f"player:{norm_id}", self.TTL_PLAYER, _fetch)
