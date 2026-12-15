from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger("scorelive.winwin")

WINWIN_MATCHES_URL = (
    "https://www.winwin.com/api/component_data/match_landing_section/82053"
    "?path=%2Fmatches&endpoint_no=1&v=01"
)
WINWIN_LEAGUE_RESULTS_URL = (
    "https://www.winwin.com/api/component_data/league_results/54092"
    "?path=%2Fleagues%2F%3Aid&id={league_id}&v=01"
)
WINWIN_LEAGUE_MATCHES_URL = (
    "https://www.winwin.com/api/component_data/league_matches_results/53929"
    "?path=%2Fleagues%2F%3Aid&id={league_id}&v=01"
)
WINWIN_TEAM_SUMMARY_URL = (
    "https://www.winwin.com/api/component_data/teams_summary_section/53963"
    "?path=%2Fteams%2F%3Aid&id={team_id}&v=01"
)
WINWIN_TEAM_MATCHES_URL = (
    "https://www.winwin.com/api/component_data/teams_summary_section/53963"
    "?path=%2Fteams%2F%3Aid&id={team_id}&endpoint_no=2&v=01"
)
WINWIN_TEAM_LEAGUES_URL = (
    "https://www.winwin.com/api/component_data/current_leagues_section/54064"
    "?path=%2Fteams%2F%3Aid&id={team_id}&v=01"
)

_ARABIC_LEAGUE_KEYWORDS = (
    "السعود",
    "المصر",
    "المغرب",
    "الجزائر",
    "التونس",
    "القطر",
    "الإمارات",
    "الأردن",
    "العراق",
    "الكويت",
    "البحرين",
    "عمان",
    "اليمن",
    "لبنان",
    "سوريا",
    "فلسطين",
    "ليبيا",
    "السودان",
    "موريتانيا",
    "عرب",
    "أفريقيا",
    "إفريقيا",
    "آسيا",
    "الخليج",
)

_PRIORITY_ARABIC_LEAGUES = (
    "2980",    # دوري روشن السعودي
    "1880",    # الدوري المصري
    "2639",    # البطولة المغربية الاحترافية إنوي
    "3266",    # الدوري التونسي للمحترفين
    "1429",    # الدوري الجزائري للمحترفين
    "2353",    # دوري نجوم العراق
    "2419",    # الدوري الأردني للمحترفين
    "3354",    # الدوري الإماراتي للمحترفين
    "1286",    # دوري أبطال أفريقيا
    "1528",    # دوري أبطال آسيا للنخبة
    "1544821", # دوري أبطال آسيا 2
    "3035",    # كأس السوبر السعودي
)

_LIVE_STATUSES = {
    "live",
    "inprogress",
    "in_progress",
    "playing",
    "ht",
    "halftime",
    "1h",
    "2h",
    "et",
    "pen",
    "paused",
}
_FINISHED_STATUSES = {"ended", "finished", "ft", "aet", "pen_ended", "completed"}
_CANCELLED_STATUSES = {"cancelled", "canceled", "postponed", "suspended", "abandoned"}


def _strip_ww_prefix(entity_id: str) -> str:
    s = str(entity_id or "").strip()
    return s[3:] if s.startswith("ww_") else s


def _is_arabic_league(name: str) -> bool:
    return any(kw in name for kw in _ARABIC_LEAGUE_KEYWORDS)


def _norm_team_name(name: str) -> str:
    s = (name or "").strip().lower()
    s = re.sub(r"[^\w\s\u0600-\u06FF]", "", s)
    return re.sub(r"\s+", " ", s)


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_status(m: Dict[str, Any]) -> Dict[str, Any]:
    raw = str(m.get("status") or "").strip().lower()
    period = str(m.get("period") or "").strip().lower()

    is_finished = raw in _FINISHED_STATUSES
    is_cancelled = raw in _CANCELLED_STATUSES
    is_live = (
        raw in _LIVE_STATUSES or period in ("1h", "2h", "ht", "et", "pen")
    ) and not is_finished and not is_cancelled
    started = is_live or is_finished

    minute: Any = m.get("minuteLabel") or m.get("minuteTotal") or m.get("minuteBase")
    if (raw == "ht" or period == "ht") and not minute:
        minute = "HT"

    utc_time = None
    date_str = str(m.get("date") or "").strip()
    kickoff = str(m.get("kickoffTime") or "").strip()
    if date_str and kickoff:
        utc_time = f"{date_str}T{kickoff}"
    elif date_str:
        utc_time = date_str
    elif kickoff:
        utc_time = kickoff

    return {
        "started": started,
        "finished": is_finished,
        "cancelled": is_cancelled,
        "live": is_live,
        "utcTime": utc_time,
        "minute": minute,
        "raw": raw or "unknown",
    }


def _normalize_match_obj(
    m: Dict[str, Any],
    *,
    lid: str = "",
    lname: str = "",
    llogo: Optional[str] = None,
    is_ar: Optional[bool] = None,
) -> Dict[str, Any]:
    lg_obj = m.get("league") if isinstance(m.get("league"), dict) else {}
    eff_lid = lid or str(lg_obj.get("id") or "")
    eff_lname = lname or str(lg_obj.get("name") or "").strip()
    eff_llogo = llogo or lg_obj.get("logo") or None
    eff_ar = _is_arabic_league(eff_lname) if is_ar is None else is_ar

    mid = str(m.get("id") or "")
    t1 = m.get("team1") or {}
    t2 = m.get("team2") or {}
    t1_id = str(t1.get("id") or "")
    t2_id = str(t2.get("id") or "")
    st = _parse_status(m)

    return {
        "id": f"ww_{mid}",
        "winwin_id": mid,
        "source": "winwin",
        "league_id": f"ww_{eff_lid}" if eff_lid else "",
        "leagueName": eff_lname,
        "leagueLogo": eff_llogo,
        "is_arabic_league": eff_ar,
        "home": {
            "id": f"ww_{t1_id}" if t1_id else "",
            "name": str(t1.get("name") or "").strip(),
            "shortName": str(t1.get("shortName") or t1.get("name") or "").strip(),
            "score": _safe_int(m.get("team1Score"), 0),
            "logo": t1.get("logo") or None,
        },
        "away": {
            "id": f"ww_{t2_id}" if t2_id else "",
            "name": str(t2.get("name") or "").strip(),
            "shortName": str(t2.get("shortName") or t2.get("name") or "").strip(),
            "score": _safe_int(m.get("team2Score"), 0),
            "logo": t2.get("logo") or None,
        },
        "status": st,
        "stadium": m.get("stadium") or None,
        "channels": m.get("matchChannels") or [],
    }


def parse_winwin_payload(
    raw_leagues: Any,
    *,
    arabic_only: bool = False,
    live_only: bool = False,
    date_filter: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Parse WinWin match_landing_section JSON into (leagues, normalized_matches)."""
    if not isinstance(raw_leagues, list):
        return [], []

    leagues_out: List[Dict[str, Any]] = []
    matches_out: List[Dict[str, Any]] = []

    for entry in raw_leagues:
        if not isinstance(entry, dict):
            continue
        lg = entry.get("league") or {}
        lid = str(lg.get("id") or "")
        lname = str(lg.get("name") or "").strip()
        is_ar = _is_arabic_league(lname)
        if arabic_only and not is_ar:
            continue

        raw_matches = entry.get("matches") or []
        if not isinstance(raw_matches, list):
            raw_matches = []

        leagues_out.append(
            {
                "id": f"ww_{lid}" if lid else "",
                "winwin_id": lid,
                "name": lname,
                "logo": lg.get("logo") or None,
                "link": lg.get("link") or None,
                "match_count": len(raw_matches),
                "is_arabic": is_ar,
            }
        )

        for m in raw_matches:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            if date_filter:
                m_date = str(m.get("date") or "").strip()
                if m_date and not m_date.startswith(date_filter):
                    continue
            st = _parse_status(m)
            if live_only and not st["live"]:
                continue

            matches_out.append(
                _normalize_match_obj(
                    m,
                    lid=lid,
                    lname=lname,
                    llogo=lg.get("logo") or None,
                    is_ar=is_ar,
                )
            )

    return leagues_out, matches_out


def parse_winwin_standings(raw: Any, league_id: str) -> Dict[str, Any]:
    """Parse WinWin league_results/54092 JSON into RenderLiveService-compatible standings."""
    norm_lid = _strip_ww_prefix(league_id)
    if not isinstance(raw, dict):
        return {"source": "winwin", "data": {"league_id": f"ww_{norm_lid}", "standings": [], "groups": []}}

    results_list = raw.get("resultsList") or []
    rows_flat: List[Dict[str, Any]] = []
    groups_out: List[Dict[str, Any]] = []

    if isinstance(results_list, list):
        for stage in results_list:
            if not isinstance(stage, dict):
                continue
            stage_title = str(stage.get("title") or "").strip()
            for grp in stage.get("groups") or []:
                if not isinstance(grp, dict):
                    continue
                grp_title = str(grp.get("title") or stage_title).strip()
                grp_rows: List[Dict[str, Any]] = []
                for t in grp.get("teams") or []:
                    if not isinstance(t, dict):
                        continue
                    tid = str(t.get("teamId") or t.get("id") or "")
                    st_ind = t.get("standingStatus") if isinstance(t.get("standingStatus"), dict) else {}
                    row = {
                        "pos": _safe_int(t.get("rank"), len(grp_rows) + 1),
                        "team_id": f"ww_{tid}" if tid else "",
                        "winwin_team_id": tid,
                        "team_name": str(t.get("name") or "").strip(),
                        "short_name": str(t.get("shortName") or t.get("name") or "").strip(),
                        "logo": t.get("logo") or None,
                        "played": _safe_int(t.get("played"), 0),
                        "wins": _safe_int(t.get("wins"), 0),
                        "draws": _safe_int(t.get("draws"), 0),
                        "losses": _safe_int(t.get("losses"), 0),
                        "gf": _safe_int(t.get("goalsFor"), 0),
                        "ga": _safe_int(t.get("goalsAgainst"), 0),
                        "gd": _safe_int(t.get("goalDifference"), 0),
                        "pts": _safe_int(t.get("points"), 0),
                        "form": str(t.get("form") or "").strip() or None,
                        "zone_key": st_ind.get("key"),
                        "zone_color": st_ind.get("color"),
                    }
                    grp_rows.append(row)
                    rows_flat.append(row)
                if grp_rows:
                    groups_out.append({"title": grp_title, "standings": grp_rows})

    return {
        "source": "winwin",
        "data": {
            "league_id": f"ww_{norm_lid}",
            "seasons": raw.get("seasons") or [],
            "standings": rows_flat,
            "groups": groups_out,
        },
    }


def merge_winwin_into_live(
    existing_matches: List[Dict[str, Any]],
    winwin_matches: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Append WinWin matches not already present in existing_matches."""
    seen_ids = {str(m.get("id") or "") for m in existing_matches}
    seen_pairs = set()
    for m in existing_matches:
        h = _norm_team_name((m.get("home") or {}).get("name", ""))
        a = _norm_team_name((m.get("away") or {}).get("name", ""))
        if h and a:
            seen_pairs.add((h, a))

    merged = list(existing_matches)
    for wm in winwin_matches:
        wid = str(wm.get("id") or "")
        if wid in seen_ids:
            continue
        wh = _norm_team_name((wm.get("home") or {}).get("name", ""))
        wa = _norm_team_name((wm.get("away") or {}).get("name", ""))
        if wh and wa and (wh, wa) in seen_pairs:
            continue
        seen_ids.add(wid)
        if wh and wa:
            seen_pairs.add((wh, wa))
        merged.append(wm)
    return merged


class WinWinProvider:
    """Async lightweight scraper for WinWin.com (141 leagues, standings, fixtures, teams, no Cloudflare)."""

    TTL_MATCHES = 30.0
    TTL_STANDINGS = 900.0
    TTL_TEAM = 1800.0

    def __init__(self, timeout: float = 12.0) -> None:
        self._timeout = timeout
        self._client: Optional[httpx.AsyncClient] = None
        # key -> (expires_at_monotonic, payload)
        self._cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"
                    ),
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://www.winwin.com/matches",
                },
                follow_redirects=True,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get_json(self, url: str) -> Any:
        await self.start()
        assert self._client is not None
        resp = await self._client.get(url)
        resp.raise_for_status()
        return resp.json()

    async def _fetch_raw(self, date: Optional[str] = None) -> Any:
        url = WINWIN_MATCHES_URL
        if date:
            url = f"{url}&date={date}"
        return await self._get_json(url)

    async def get_matches(
        self,
        *,
        date: Optional[str] = None,
        arabic_only: bool = False,
        live_only: bool = False,
    ) -> Dict[str, Any]:
        cache_key = f"ww:{date or 'today'}:{int(arabic_only)}:{int(live_only)}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and now <= cached[0]:
            return cached[1]

        try:
            raw = await self._fetch_raw(date=date)
            leagues, matches = parse_winwin_payload(
                raw,
                arabic_only=arabic_only,
                live_only=live_only,
                date_filter=date,
            )
            if arabic_only:
                # Supplement with league_matches_results for priority Arabic & CAF/AFC leagues
                # because match_landing_section often omits upcoming/regional Arabic fixtures.
                league_tasks = [
                    self.get_league_matches(lid) for lid in _PRIORITY_ARABIC_LEAGUES
                ]
                league_results = await asyncio.gather(*league_tasks, return_exceptions=True)
                seen_ids = {str(m.get("id") or "") for m in matches}
                for lr in league_results:
                    if not isinstance(lr, dict):
                        continue
                    for m in lr.get("matches") or []:
                        mid = str(m.get("id") or "")
                        if not mid or mid in seen_ids:
                            continue
                        if date:
                            utc_t = str((m.get("status") or {}).get("utcTime") or "")
                            if not utc_t.startswith(date):
                                continue
                        if live_only and not (m.get("status") or {}).get("live"):
                            continue
                        seen_ids.add(mid)
                        matches.append(m)
            payload: Dict[str, Any] = {
                "source": "winwin",
                "leagues_count": len(leagues),
                "count": len(matches),
                "leagues": leagues,
                "matches": matches,
            }
            self._cache[cache_key] = (now + self.TTL_MATCHES, payload)
            return payload
        except Exception as exc:
            logger.warning("WinWin fetch failed (%s); checking stale cache", exc)
            if cached is not None:
                return {**cached[1], "stale": True}
            raise

    async def get_standings(self, league_id: str) -> Dict[str, Any]:
        norm_lid = _strip_ww_prefix(league_id)
        cache_key = f"ww_standings:{norm_lid}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and now <= cached[0]:
            return cached[1]

        try:
            raw = await self._get_json(WINWIN_LEAGUE_RESULTS_URL.format(league_id=norm_lid))
            payload = parse_winwin_standings(raw, norm_lid)
            self._cache[cache_key] = (now + self.TTL_STANDINGS, payload)
            return payload
        except Exception as exc:
            logger.warning("WinWin standings failed for %s (%s)", norm_lid, exc)
            if cached is not None:
                return {**cached[1], "stale": True}
            raise

    async def get_league_matches(self, league_id: str) -> Dict[str, Any]:
        norm_lid = _strip_ww_prefix(league_id)
        cache_key = f"ww_league_matches:{norm_lid}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and now <= cached[0]:
            return cached[1]

        try:
            raw = await self._get_json(WINWIN_LEAGUE_MATCHES_URL.format(league_id=norm_lid))
            matches: List[Dict[str, Any]] = []
            seen_ids = set()
            if isinstance(raw, dict):
                for m in raw.get("matches") or []:
                    if isinstance(m, dict) and m.get("id"):
                        nm = _normalize_match_obj(m, lid=norm_lid)
                        if nm["id"] not in seen_ids:
                            seen_ids.add(nm["id"])
                            matches.append(nm)
                fx = raw.get("fixtures")
                if isinstance(fx, dict):
                    for v in fx.values():
                        if isinstance(v, list):
                            for m in v:
                                if isinstance(m, dict) and m.get("id"):
                                    nm = _normalize_match_obj(m, lid=norm_lid)
                                    if nm["id"] not in seen_ids:
                                        seen_ids.add(nm["id"])
                                        matches.append(nm)
            payload = {
                "source": "winwin",
                "league_id": f"ww_{norm_lid}",
                "count": len(matches),
                "teams": raw.get("teams") if isinstance(raw, dict) else [],
                "matches": matches,
            }
            self._cache[cache_key] = (now + self.TTL_MATCHES, payload)
            return payload
        except Exception as exc:
            logger.warning("WinWin league matches failed for %s (%s)", norm_lid, exc)
            if cached is not None:
                return {**cached[1], "stale": True}
            raise

    async def get_team(self, team_id: str) -> Dict[str, Any]:
        norm_tid = _strip_ww_prefix(team_id)
        cache_key = f"ww_team:{norm_tid}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and now <= cached[0]:
            return cached[1]

        try:
            summary, raw_matches, raw_leagues = await asyncio.gather(
                self._get_json(WINWIN_TEAM_SUMMARY_URL.format(team_id=norm_tid)),
                self._get_json(WINWIN_TEAM_MATCHES_URL.format(team_id=norm_tid)),
                self._get_json(WINWIN_TEAM_LEAGUES_URL.format(team_id=norm_tid)),
                return_exceptions=True,
            )
            matches: List[Dict[str, Any]] = []
            if isinstance(raw_matches, list):
                for m in raw_matches:
                    if isinstance(m, dict):
                        matches.append(_normalize_match_obj(m))
            payload = {
                "source": "winwin",
                "team_id": f"ww_{norm_tid}",
                "summary": summary if isinstance(summary, dict) else {},
                "leagues": raw_leagues if isinstance(raw_leagues, list) else [],
                "matches": matches,
            }
            self._cache[cache_key] = (now + self.TTL_TEAM, payload)
            return payload
        except Exception as exc:
            logger.warning("WinWin team failed for %s (%s)", norm_tid, exc)
            if cached is not None:
                return {**cached[1], "stale": True}
            raise

    async def get_arabic_teams(self, query: str = "") -> Dict[str, Any]:
        """Collects teams across priority Arabic leagues (cached) and filters by query."""
        league_results = await asyncio.gather(
            *(self.get_league_matches(lid) for lid in _PRIORITY_ARABIC_LEAGUES),
            return_exceptions=True,
        )
        teams_by_id: Dict[str, Dict[str, Any]] = {}
        for lr in league_results:
            if not isinstance(lr, dict):
                continue
            lid = str(lr.get("league_id") or "")
            for t in lr.get("teams") or []:
                if not isinstance(t, dict):
                    continue
                tid = str(t.get("id") or "")
                tname = str(t.get("name") or "").strip()
                if not tid or not tname:
                    continue
                ww_id = tid if tid.startswith("ww_") else f"ww_{tid}"
                if ww_id not in teams_by_id:
                    teams_by_id[ww_id] = {
                        "id": ww_id,
                        "name": tname,
                        "shortName": tname,
                        "logo": t.get("logo") or None,
                        "league_id": lid,
                    }

        q = _norm_team_name(query)
        items = list(teams_by_id.values())
        if q:
            items = [t for t in items if q in _norm_team_name(t["name"])]
        return {"source": "winwin", "count": len(items), "teams": items}
