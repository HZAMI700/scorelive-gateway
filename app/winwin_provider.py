from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.canonical import (
    canonical_team_key,
    english_stat_group,
    english_stat_label,
    english_team_name,
    lookup_canonical_league,
    resolve_canonical_league_id,
    resolve_winwin_league_id,
)

logger = logging.getLogger("scorelive.winwin")

WINWIN_SITE = "https://www.winwin.com"
WINWIN_MATCHES_URL = (
    f"{WINWIN_SITE}/api/component_data/match_landing_section/82053"
    "?path=%2Fmatches&endpoint_no=1&v=01"
)
WINWIN_LEAGUE_RESULTS_URL = (
    f"{WINWIN_SITE}/api/component_data/league_results/54092"
    "?path=%2Fleagues%2F%3Aid&id={league_id}&v=01"
)
WINWIN_LEAGUE_MATCHES_URL = (
    f"{WINWIN_SITE}/api/component_data/league_matches_results/53929"
    "?path=%2Fleagues%2F%3Aid&id={league_id}&v=01"
)
WINWIN_LEAGUE_SUMMARY_URL = (
    f"{WINWIN_SITE}/api/component_data/leagues_summary_section/82033"
    "?path=%2Fleagues%2F%3Aid&id={league_id}&v=01"
)
WINWIN_LEAGUE_SCORERS_URL = (
    f"{WINWIN_SITE}/api/component_data/leagues_summary_section/82033"
    "?path=%2Fleagues%2F%3Aid&id={league_id}&endpoint_no=4&v=01"
)
WINWIN_LEAGUE_PLAYER_STANDINGS_URL = (
    f"{WINWIN_SITE}/api/component_data/league_player_standings/53998"
    "?path=%2Fleagues%2F%3Aid%2Ftop-players&id={league_id}&v=01"
)
WINWIN_LEAGUE_TEAM_STATS_URL = (
    f"{WINWIN_SITE}/api/component_data/league_team_stats/106487"
    "?path=%2Fleagues%2F%3Aid%2Fteams&id={league_id}&v=01"
)
WINWIN_TEAM_SUMMARY_URL = (
    f"{WINWIN_SITE}/api/component_data/teams_summary_section/53963"
    "?path=%2Fteams%2F%3Aid&id={team_id}&v=01"
)
WINWIN_TEAM_MATCHES_URL = (
    f"{WINWIN_SITE}/api/component_data/teams_summary_section/53963"
    "?path=%2Fteams%2F%3Aid&id={team_id}&endpoint_no=2&v=01"
)
WINWIN_TEAM_FULL_MATCHES_URL = (
    f"{WINWIN_SITE}/api/component_data/country_matches_section/53966"
    "?path=%2Fteams%2F%3Aid%2Fmatches&id={team_id}&v=01"
)
WINWIN_TEAM_STANDINGS_URL = (
    f"{WINWIN_SITE}/api/component_data/team_standings/53962"
    "?path=%2Fteams%2F%3Aid%2Fresults&id={team_id}&v=01"
)
WINWIN_TEAM_PLAYERS_URL = (
    f"{WINWIN_SITE}/api/component_data/subpage_players/53991"
    "?path=%2Fteams%2F%3Aid%2Fplayers&id={team_id}&v=01"
)
WINWIN_MATCH_SUMMARY_URL = (
    f"{WINWIN_SITE}/api/component_data/match_summary_section/53753"
    "?path=%2Fmatches%2F%3Aid%2Fsummary&id={match_id}&status={status}"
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
    "2881",    # دوري نجوم قطر
    "2452",    # الدوري الكويتي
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
        try:
            return int(float(val))
        except (TypeError, ValueError):
            return default


def _full_url(link: Any) -> Optional[str]:
    if not isinstance(link, str) or not link.strip():
        return None
    s = link.strip()
    if s.startswith("http://") or s.startswith("https://"):
        return s
    return f"{WINWIN_SITE}{s if s.startswith('/') else '/' + s}"


def _parse_articles(raw_articles: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not isinstance(raw_articles, list):
        return out
    for a in raw_articles:
        if not isinstance(a, dict):
            continue
        title = str(a.get("title") or "").strip()
        if not title:
            continue
        img = (
            a.get("image")
            or a.get("thumbnail")
            or a.get("img")
            or a.get("logo")
            or a.get("coverImage")
        )
        if isinstance(img, dict):
            img = img.get("url") or img.get("src")
        out.append(
            {
                "id": f"ww_art_{a.get('id') or len(out)}",
                "title": title,
                "subtitle": str(a.get("lead") or a.get("summary") or "").strip() or None,
                "url": _full_url(a.get("link")),
                "imageUrl": str(img) if img else None,
                "source": "winwin.com",
                "publishedAt": a.get("publishDate") or a.get("date") or a.get("createdAt"),
            }
        )
    return out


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

    canon_lg = lookup_canonical_league(f"ww_{eff_lid}") if eff_lid else None
    t1_ar = str(t1.get("name") or "").strip()
    t2_ar = str(t2.get("name") or "").strip()
    t1_en = english_team_name(t1_ar, league_id=f"ww_{eff_lid}" if eff_lid else None)
    t2_en = english_team_name(t2_ar, league_id=f"ww_{eff_lid}" if eff_lid else None)

    return {
        "id": f"ww_{mid}",
        "winwin_id": mid,
        "source": "winwin",
        "league_id": f"ww_{eff_lid}" if eff_lid else "",
        "leagueName": canon_lg.name_en if canon_lg else eff_lname,
        "leagueNameAr": canon_lg.name_ar if canon_lg else eff_lname,
        "leagueLogo": eff_llogo,
        "is_arabic_league": eff_ar,
        "round": m.get("round") or m.get("roundName") or m.get("gameWeek"),
        "home": {
            "id": f"ww_{t1_id}" if t1_id else "",
            "name": t1_en,
            "nameEn": t1_en,
            "nameAr": t1_ar,
            "shortName": t1_en if t1_en != t1_ar else str(t1.get("shortName") or t1_ar).strip(),
            "score": _safe_int(m.get("team1Score"), 0),
            "logo": t1.get("logo") or None,
        },
        "away": {
            "id": f"ww_{t2_id}" if t2_id else "",
            "name": t2_en,
            "nameEn": t2_en,
            "nameAr": t2_ar,
            "shortName": t2_en if t2_en != t2_ar else str(t2.get("shortName") or t2_ar).strip(),
            "score": _safe_int(m.get("team2Score"), 0),
            "logo": t2.get("logo") or None,
        },
        "status": st,
        "stadium": m.get("stadium") or None,
        "channels": m.get("matchChannels") or [],
    }


def _normalize_lineup_player(p: Dict[str, Any], role: str) -> Dict[str, Any]:
    pid = str(p.get("playerId") or p.get("id") or "")
    name = str(p.get("playerName") or p.get("name") or p.get("nickname") or "").strip()
    return {
        "id": f"ww_p_{pid}" if pid else "",
        "winwin_id": pid,
        "name": name,
        "number": _safe_int(p.get("playerNumber") or p.get("shirtNumber"), 0),
        "position": role,
        "photoUrl": p.get("playerLogo") or p.get("logo") or None,
        "nationality": p.get("nationality") or None,
        "age": _safe_int(p.get("age"), 0) or None,
        "marketValue": str(p.get("marketValue") or "").strip() or None,
        "rating": p.get("winwinRating"),
        "isCaptain": p.get("isCaptain") is True,
    }


def _parse_team_lineup(raw_team_lineup: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw_team_lineup, dict):
        return None
    formation_obj = raw_team_lineup.get("formation")
    if not isinstance(formation_obj, dict):
        return None
    starters: List[Dict[str, Any]] = []
    gk = formation_obj.get("goalkeeper")
    if isinstance(gk, dict):
        starters.append(_normalize_lineup_player(gk, "GK"))
    defenders = formation_obj.get("defenders") or []
    midfielders = formation_obj.get("midfielders") or []
    forwards = formation_obj.get("forwards") or []
    for p in defenders:
        if isinstance(p, dict):
            starters.append(_normalize_lineup_player(p, "DEF"))
    for p in midfielders:
        if isinstance(p, dict):
            starters.append(_normalize_lineup_player(p, "MID"))
    for p in forwards:
        if isinstance(p, dict):
            starters.append(_normalize_lineup_player(p, "FWD"))

    subs: List[Dict[str, Any]] = []
    for p in raw_team_lineup.get("substitutes") or []:
        if isinstance(p, dict):
            subs.append(_normalize_lineup_player(p, "SUB"))

    counts = []
    if len(defenders) > 0:
        counts.append(str(len(defenders)))
    if len(midfielders) > 0:
        counts.append(str(len(midfielders)))
    if len(forwards) > 0:
        counts.append(str(len(forwards)))
    formation_str = "-".join(counts) if counts else str(raw_team_lineup.get("lineCounts") or "4-3-3")

    coach_obj = raw_team_lineup.get("coach")
    coach_name = None
    coach_photo = None
    if isinstance(coach_obj, dict):
        coach_name = str(coach_obj.get("playerName") or coach_obj.get("name") or "").strip() or None
        coach_photo = coach_obj.get("playerLogo") or None

    return {
        "formation": formation_str,
        "coachName": coach_name,
        "coachPhotoUrl": coach_photo,
        "starters": starters,
        "substitutes": subs,
    }


def parse_winwin_match_summary(raw: Any, match_id: str) -> Dict[str, Any]:
    """Parse WinWin match_summary_section/53753 into normalized events, stats, lineups, and news."""
    norm_mid = _strip_ww_prefix(match_id)
    if not isinstance(raw, dict):
        return {"source": "winwin", "match_id": f"ww_{norm_mid}"}

    match_obj = raw.get("match") if isinstance(raw.get("match"), dict) else {}
    norm_match = _normalize_match_obj(match_obj) if match_obj else {}

    events_out: List[Dict[str, Any]] = []
    for grp in raw.get("keyEvents") or []:
        if not isinstance(grp, dict):
            continue
        for ev in grp.get("events") or []:
            if not isinstance(ev, dict):
                continue
            ev_type = str(ev.get("type") or "").strip()
            pid = str(ev.get("playerId") or "")
            events_out.append(
                {
                    "type": ev_type,
                    "minute": _safe_int(ev.get("time"), 0),
                    "timeLabel": str(ev.get("timeLabel") or ev.get("time") or ""),
                    "teamSide": "home" if ev.get("whichTeam") == "team1" else "away",
                    "playerId": f"ww_p_{pid}" if pid else "",
                    "playerName": str(ev.get("playerName") or "").strip(),
                    "playerPhotoUrl": ev.get("playerLogo") or None,
                    "assistPlayerName": str(ev.get("assistPlayerName") or "").strip() or None,
                }
            )

    stats_out: List[Dict[str, Any]] = []
    for st in raw.get("matchStatItems") or []:
        if not isinstance(st, dict):
            continue
        title = str(st.get("title") or "").strip()
        if not title:
            continue
        stats_out.append(
            {
                "label": title,
                "home": st.get("team1Stat"),
                "away": st.get("team2Stat"),
                "isPercentage": st.get("isPercentage") is True,
            }
        )

    raw_lineups = raw.get("matchLineups") if isinstance(raw.get("matchLineups"), dict) else {}
    home_lineup = _parse_team_lineup(raw_lineups.get("team1Lineup"))
    away_lineup = _parse_team_lineup(raw_lineups.get("team2Lineup"))

    news_out = _parse_articles(raw.get("relatedArticles"))

    return {
        "source": "winwin",
        "match_id": f"ww_{norm_mid}",
        "match": norm_match,
        "events": events_out,
        "stats": stats_out,
        "homeLineup": home_lineup,
        "awayLineup": away_lineup,
        "news": news_out,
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
                    t_ar = str(t.get("name") or "").strip()
                    t_en = english_team_name(t_ar, league_id=f"ww_{norm_lid}")
                    row = {
                        "pos": _safe_int(t.get("rank"), len(grp_rows) + 1),
                        "team_id": f"ww_{tid}" if tid else "",
                        "winwin_team_id": tid,
                        "team_name": t_en,
                        "team_name_ar": t_ar,
                        "short_name": t_en if t_en != t_ar else str(t.get("shortName") or t_ar).strip(),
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
                        "group_name": grp_title if grp_title else None,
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
            "standingIndicators": raw.get("standingIndicators") or [],
            "standings": rows_flat,
            "groups": groups_out,
        },
    }


def merge_winwin_into_live(
    existing_matches: List[Dict[str, Any]],
    winwin_matches: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Append Arabic/CAF/AFC WinWin matches not already present in existing_matches.
    Never injects non-Arabic European WinWin cards when richer primary feeds exist."""
    seen_ids = {str(m.get("id") or "") for m in existing_matches}
    seen_pairs = set()
    for m in existing_matches:
        h = canonical_team_key((m.get("home") or {}).get("name", ""))
        a = canonical_team_key((m.get("away") or {}).get("name", ""))
        if h and a:
            seen_pairs.add((h, a))
            seen_pairs.add((a, h))

    merged = list(existing_matches)
    for wm in winwin_matches:
        wid = str(wm.get("id") or "")
        if wid in seen_ids:
            continue
        lid_raw = _strip_ww_prefix(str(wm.get("league_id") or ""))
        lname = str(wm.get("leagueName") or "")
        if lid_raw not in _PRIORITY_ARABIC_LEAGUES and not _is_arabic_league(lname):
            continue
        wh = canonical_team_key((wm.get("home") or {}).get("name", ""))
        wa = canonical_team_key((wm.get("away") or {}).get("name", ""))
        if wh and wa and (wh, wa) in seen_pairs:
            continue
        seen_ids.add(wid)
        if wh and wa:
            seen_pairs.add((wh, wa))
            seen_pairs.add((wa, wh))
        merged.append(wm)
    return merged


class WinWinProvider:
    """Async lightweight scraper for WinWin.com (141 leagues, standings, fixtures, match details, scorers, news, teams)."""

    TTL_MATCHES = 30.0
    TTL_MATCH_DETAIL = 25.0
    TTL_STANDINGS = 900.0
    TTL_TEAM = 1800.0
    TTL_NEWS = 600.0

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

    async def get_match_summary(self, match_id: str, status_hint: str = "ended") -> Dict[str, Any]:
        norm_mid = _strip_ww_prefix(match_id)
        cache_key = f"ww_match:{norm_mid}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and now <= cached[0]:
            return cached[1]

        try:
            raw = None
            for st in (status_hint, "live", "ended", "upcoming"):
                try:
                    cand = await self._get_json(
                        WINWIN_MATCH_SUMMARY_URL.format(match_id=norm_mid, status=st)
                    )
                    if isinstance(cand, dict) and (
                        cand.get("match") or cand.get("matchLineups") or cand.get("keyEvents")
                    ):
                        raw = cand
                        break
                except Exception:
                    continue
            if raw is None:
                raw = {}
            payload = parse_winwin_match_summary(raw, norm_mid)
            ttl = 15.0 if ((payload.get("match") or {}).get("status") or {}).get("live") else self.TTL_MATCH_DETAIL
            self._cache[cache_key] = (now + ttl, payload)
            return payload
        except Exception as exc:
            logger.warning("WinWin match summary failed for %s (%s)", norm_mid, exc)
            if cached is not None:
                return {**cached[1], "stale": True}
            raise

    async def get_standings(self, league_id: str) -> Dict[str, Any]:
        norm_lid = resolve_winwin_league_id(league_id)
        canonical_lid = resolve_canonical_league_id(norm_lid)
        cache_key = f"ww_standings:{norm_lid}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and now <= cached[0]:
            return cached[1]

        try:
            raw = await self._get_json(WINWIN_LEAGUE_RESULTS_URL.format(league_id=norm_lid))
            payload = parse_winwin_standings(raw, norm_lid)
            payload["canonical_id"] = canonical_lid
            if isinstance(payload.get("data"), dict):
                payload["data"]["canonical_id"] = canonical_lid
            self._cache[cache_key] = (now + self.TTL_STANDINGS, payload)
            return payload
        except Exception as exc:
            logger.warning("WinWin standings failed for %s (%s)", norm_lid, exc)
            if cached is not None:
                return {**cached[1], "stale": True}
            raise

    async def get_league_matches(self, league_id: str) -> Dict[str, Any]:
        norm_lid = resolve_winwin_league_id(league_id)
        canonical_lid = resolve_canonical_league_id(norm_lid)
        cache_key = f"ww_league_matches:{norm_lid}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and now <= cached[0]:
            return cached[1]

        try:
            raw = await self._get_json(WINWIN_LEAGUE_MATCHES_URL.format(league_id=norm_lid))
            matches: List[Dict[str, Any]] = []
            seen_ids = set()

            def _ingest_match(m_obj: Any, fallback_round: Optional[str] = None) -> None:
                if not isinstance(m_obj, dict) or not m_obj.get("id"):
                    return
                nm = _normalize_match_obj(m_obj, lid=norm_lid)
                if fallback_round and not nm.get("round"):
                    nm["round"] = fallback_round
                if nm["id"] not in seen_ids:
                    seen_ids.add(nm["id"])
                    matches.append(nm)

            rounds_raw = raw.get("rounds") if isinstance(raw, dict) else []
            if isinstance(raw, dict):
                for m in raw.get("matches") or []:
                    _ingest_match(m)
                fx = raw.get("fixtures")
                if isinstance(fx, dict):
                    for v in fx.values():
                        if isinstance(v, list):
                            for m in v:
                                _ingest_match(m)

            # Fetch knockout rounds (for CAF/UCL) AND nearby 4 rounds around the selected round
            # so domestic leagues return both recent results AND upcoming fixtures across multiple dates!
            ko_keywords = ("16", "ربع", "نصف", "نهائي", "quarter", "semi", "final", "play-off", "دور ال")
            rounds_list = [r for r in (rounds_raw or []) if isinstance(r, dict) and r.get("id")]
            extra_rounds: List[Dict[str, Any]] = []
            seen_rids = set()

            for r in rounds_list:
                if any(k in str(r.get("title") or "").lower() for k in ko_keywords):
                    if r["id"] not in seen_rids:
                        seen_rids.add(r["id"])
                        extra_rounds.append(r)

            sel_idx = next((i for i, r in enumerate(rounds_list) if r.get("selected")), -1)
            if sel_idx < 0 and rounds_list:
                sel_idx = len(rounds_list) // 2
            if sel_idx >= 0:
                start_i = max(0, sel_idx - 2)
                end_i = min(len(rounds_list), sel_idx + 3)
                for i in range(start_i, end_i):
                    if i == sel_idx:
                        continue
                    r = rounds_list[i]
                    if r["id"] not in seen_rids:
                        seen_rids.add(r["id"])
                        extra_rounds.append(r)

            if extra_rounds:
                async def _fetch_round(r_obj: Dict[str, Any]) -> Tuple[str, Any]:
                    rid = r_obj.get("id")
                    rtitle = str(r_obj.get("title") or "")
                    try:
                        rj = await self._get_json(
                            f"{WINWIN_LEAGUE_MATCHES_URL.format(league_id=norm_lid)}&round={rid}"
                        )
                        return rtitle, rj
                    except Exception:
                        return rtitle, None

                round_results = await asyncio.gather(*(_fetch_round(r) for r in extra_rounds[:6]))
                for rtitle, rj in round_results:
                    if isinstance(rj, dict):
                        for m in rj.get("matches") or []:
                            _ingest_match(m, fallback_round=rtitle)

            payload = {
                "source": "winwin",
                "league_id": f"ww_{norm_lid}",
                "canonical_id": canonical_lid,
                "count": len(matches),
                "rounds": rounds_raw or [],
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

    async def get_league_scorers_and_news(self, league_id: str) -> Dict[str, Any]:
        norm_lid = resolve_winwin_league_id(league_id)
        canonical_lid = resolve_canonical_league_id(norm_lid)
        cache_key = f"ww_league_extra:{norm_lid}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and now <= cached[0]:
            return cached[1]

        try:
            player_standings_raw, team_stats_raw, scorers_raw, summary_raw = await asyncio.gather(
                self._get_json(WINWIN_LEAGUE_PLAYER_STANDINGS_URL.format(league_id=norm_lid)),
                self._get_json(WINWIN_LEAGUE_TEAM_STATS_URL.format(league_id=norm_lid)),
                self._get_json(WINWIN_LEAGUE_SCORERS_URL.format(league_id=norm_lid)),
                self._get_json(WINWIN_LEAGUE_SUMMARY_URL.format(league_id=norm_lid)),
                return_exceptions=True,
            )

            items: List[Dict[str, Any]] = []
            seen_stat_keys = set()

            def _parse_stat_player(p: Dict[str, Any]) -> Dict[str, Any]:
                pid = str(p.get("id") or "")
                team_obj = p.get("team") if isinstance(p.get("team"), dict) else {}
                tid = str(team_obj.get("id") or p.get("teamId") or "")
                tname = str(team_obj.get("name") or p.get("teamName") or "").strip()
                tlogo = team_obj.get("logo") or p.get("teamLogo") or None
                val_raw = p.get("value")
                try:
                    val_num: Any = float(val_raw) if isinstance(val_raw, float) or ("." in str(val_raw or "")) else _safe_int(val_raw, 0)
                except Exception:
                    val_num = _safe_int(val_raw, 0)
                return {
                    "id": f"ww_p_{pid}" if pid else "",
                    "name": str(p.get("name") or "").strip(),
                    "photoUrl": p.get("playerLogo") or None,
                    "teamId": f"ww_{tid}" if tid else "",
                    "teamLogo": tlogo,
                    "teamName": tname,
                    "value": val_num,
                    "rank": _safe_int(p.get("rank"), 0),
                    "nationality": p.get("nationality"),
                    "position": p.get("position"),
                }

            # Primary: Full /ترتيب-اللاعبين endpoint (league_player_standings/53998)
            if isinstance(player_standings_raw, dict):
                for grp in player_standings_raw.get("PlayerStandings") or []:
                    if not isinstance(grp, dict):
                        continue
                    grp_ar = str(grp.get("category") or "").strip()
                    grp_en = english_stat_group(grp_ar)
                    for cat in grp.get("items") or []:
                        if not isinstance(cat, dict):
                            continue
                        cat_key = str(cat.get("key") or "").strip()
                        if not cat_key or cat_key in seen_stat_keys:
                            continue
                        players_out = [
                            _parse_stat_player(p)
                            for p in (cat.get("players") or [])
                            if isinstance(p, dict) and str(p.get("name") or "").strip()
                        ]
                        if not players_out:
                            continue
                        seen_stat_keys.add(cat_key)
                        title_ar = str(cat.get("category") or cat.get("title") or "").strip()
                        items.append(
                            {
                                "key": cat_key,
                                "group": grp_en,
                                "groupAr": grp_ar,
                                "title": english_stat_label(cat_key, title_ar),
                                "titleAr": title_ar,
                                "players": players_out,
                            }
                        )

            # Fallback/supplement from leagues_summary_section endpoint_no=4
            if isinstance(scorers_raw, dict):
                tps = scorers_raw.get("topPlayerStats") or {}
                for cat in tps.get("items") or []:
                    if not isinstance(cat, dict):
                        continue
                    cat_key = str(cat.get("key") or "").strip()
                    if not cat_key or cat_key in seen_stat_keys:
                        continue
                    players_out = [
                        _parse_stat_player(p)
                        for p in (cat.get("players") or [])
                        if isinstance(p, dict) and str(p.get("name") or "").strip()
                    ]
                    if not players_out:
                        continue
                    seen_stat_keys.add(cat_key)
                    title_ar = str(cat.get("title") or "").strip()
                    items.append(
                        {
                            "key": cat_key,
                            "group": "Top Stats",
                            "groupAr": "أبرز الإحصائيات",
                            "title": english_stat_label(cat_key, title_ar),
                            "titleAr": title_ar,
                            "players": players_out,
                        }
                    )

            # League Team Stats (league_team_stats/106487)
            team_stats_out: List[Dict[str, Any]] = []
            if isinstance(team_stats_raw, dict):
                for grp in team_stats_raw.get("TeamStats") or []:
                    if not isinstance(grp, dict):
                        continue
                    grp_ar = str(grp.get("category") or "").strip()
                    grp_en = english_stat_group(grp_ar)
                    for cat in grp.get("items") or []:
                        if not isinstance(cat, dict):
                            continue
                        ckey = str(cat.get("key") or "").strip()
                        rows_out = []
                        for row in cat.get("rows") or []:
                            if not isinstance(row, dict):
                                continue
                            tid = str(row.get("id") or "")
                            tname = str(row.get("name") or "").strip()
                            if not tname:
                                continue
                            rows_out.append(
                                {
                                    "teamId": f"ww_{tid}" if tid else "",
                                    "teamName": tname,
                                    "teamLogo": row.get("logo") or None,
                                    "value": row.get("value") if row.get("value") is not None else row.get("stat"),
                                }
                            )
                        if rows_out:
                            title_ar = str(cat.get("title") or "").strip()
                            team_stats_out.append(
                                {
                                    "key": ckey,
                                    "group": grp_en,
                                    "groupAr": grp_ar,
                                    "title": english_stat_label(ckey, str(cat.get("type") or title_ar)),
                                    "titleAr": title_ar,
                                    "teams": rows_out,
                                }
                            )

            news = _parse_articles(
                summary_raw.get("relatedArticles") if isinstance(summary_raw, dict) else []
            )
            payload = {
                "source": "winwin",
                "league_id": f"ww_{norm_lid}",
                "canonical_id": canonical_lid,
                "stats": items,
                "teamStats": team_stats_out,
                "news": news,
            }
            self._cache[cache_key] = (now + self.TTL_NEWS, payload)
            return payload
        except Exception as exc:
            logger.warning("WinWin league extra failed for %s (%s)", norm_lid, exc)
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
            summary, full_matches_raw, recent_matches_raw, standings_raw, raw_players = await asyncio.gather(
                self._get_json(WINWIN_TEAM_SUMMARY_URL.format(team_id=norm_tid)),
                self._get_json(WINWIN_TEAM_FULL_MATCHES_URL.format(team_id=norm_tid)),
                self._get_json(WINWIN_TEAM_MATCHES_URL.format(team_id=norm_tid)),
                self._get_json(WINWIN_TEAM_STANDINGS_URL.format(team_id=norm_tid)),
                self._get_json(WINWIN_TEAM_PLAYERS_URL.format(team_id=norm_tid)),
                return_exceptions=True,
            )
            matches: List[Dict[str, Any]] = []
            seen_mids = set()
            league_counts: Dict[str, int] = {}
            leagues_by_id: Dict[str, Dict[str, Any]] = {}
            detected_team_name: Optional[str] = None
            detected_team_logo: Optional[str] = None

            def _ingest_team_match(m_obj: Any) -> None:
                nonlocal detected_team_name, detected_team_logo
                if not isinstance(m_obj, dict) or not m_obj.get("id"):
                    return
                mid = str(m_obj.get("id"))
                if mid in seen_mids:
                    return
                # Verify this match actually involves norm_tid
                t1 = m_obj.get("team1") if isinstance(m_obj.get("team1"), dict) else {}
                t2 = m_obj.get("team2") if isinstance(m_obj.get("team2"), dict) else {}
                t1_id = str(t1.get("id") or "")
                t2_id = str(t2.get("id") or "")
                if norm_tid not in (t1_id, t2_id):
                    return
                if t1_id == norm_tid and not detected_team_name:
                    detected_team_name = str(t1.get("name") or "").strip() or None
                    detected_team_logo = t1.get("logo") or None
                elif t2_id == norm_tid and not detected_team_name:
                    detected_team_name = str(t2.get("name") or "").strip() or None
                    detected_team_logo = t2.get("logo") or None

                seen_mids.add(mid)
                norm_m = _normalize_match_obj(m_obj)
                matches.append(norm_m)

                lg = m_obj.get("league") if isinstance(m_obj.get("league"), dict) else {}
                lid = str(lg.get("id") or "")
                lname = str(lg.get("name") or "").strip()
                if lid and lname:
                    canon_lid = resolve_canonical_league_id(lid)
                    canon_entry = lookup_canonical_league(lid)
                    league_counts[lid] = league_counts.get(lid, 0) + 1
                    leagues_by_id[lid] = {
                        "id": f"ww_{lid}",
                        "canonical_id": canon_lid,
                        "name": canon_entry.name_en if canon_entry else lname,
                        "nameAr": canon_entry.name_ar if canon_entry else lname,
                        "country": canon_entry.country if canon_entry else "",
                        "logo": lg.get("logo") or None,
                    }

            # 1. Full season matches from /المباريات-والنتائج (country_matches_section/53966)
            if isinstance(full_matches_raw, dict):
                for month_blk in full_matches_raw.get("matchList") or []:
                    if isinstance(month_blk, dict):
                        for m_obj in month_blk.get("matches") or []:
                            _ingest_team_match(m_obj)
                    elif isinstance(month_blk, dict) and month_blk.get("id"):
                        _ingest_team_match(month_blk)

            # 2. Upcoming/recent grouped matches from teams_summary_section?endpoint_no=2
            if isinstance(recent_matches_raw, list):
                for entry in recent_matches_raw:
                    if isinstance(entry, dict) and isinstance(entry.get("matches"), list):
                        for m_obj in entry.get("matches") or []:
                            _ingest_team_match(m_obj)
                    elif isinstance(entry, dict) and entry.get("id"):
                        _ingest_team_match(entry)

            # Sort team's TRUE leagues so domestic league (highest match count & non-cup) comes FIRST!
            def _league_priority(lid_key: str) -> Tuple[int, int]:
                c_entry = lookup_canonical_league(lid_key)
                is_domestic = 1 if (c_entry and c_entry.canonical_id not in ("526", "525", "42", "73")) else 0
                return (is_domestic, league_counts.get(lid_key, 0))

            ordered_leagues = [
                leagues_by_id[lid]
                for lid in sorted(leagues_by_id.keys(), key=_league_priority, reverse=True)
            ]

            sum_dict = summary if isinstance(summary, dict) else {}
            news_articles = _parse_articles(sum_dict.get("relatedArticles"))
            if not news_articles and isinstance(full_matches_raw, dict):
                news_articles = _parse_articles(full_matches_raw.get("relatedNews"))

            def _map_pos(pos_raw: str) -> str:
                p = pos_raw.strip().lower()
                if "مدرب" in p or "coach" in p or "manager" in p:
                    return "COACH"
                if "حارس" in p or "goal" in p or p == "gk":
                    return "GK"
                if "دفاع" in p or "مدافع" in p or "def" in p or "back" in p:
                    return "DEF"
                if "وسط" in p or "mid" in p:
                    return "MID"
                if "هجوم" in p or "مهاجم" in p or "att" in p or "fwd" in p or "strik" in p:
                    return "FWD"
                return "MID"

            coach_name = None
            coach_photo = None
            squad_out: List[Dict[str, Any]] = []
            seen_players = set()
            raw_plist = raw_players.get("players") if isinstance(raw_players, dict) else []
            for p in raw_plist or []:
                if not isinstance(p, dict):
                    continue
                pname = str(p.get("name") or "").strip()
                if not pname:
                    continue
                role = _map_pos(str(p.get("position") or ""))
                if role == "COACH":
                    if coach_name is None:
                        coach_name = pname
                        coach_photo = p.get("imageSrc") or None
                    continue
                dedup_key = f"{canonical_team_key(pname)}|{_safe_int(p.get('shirt_number'), 0)}"
                if dedup_key in seen_players:
                    continue
                seen_players.add(dedup_key)
                pid = str(p.get("id") or "")
                squad_out.append(
                    {
                        "id": f"ww_p_{pid}" if pid else "",
                        "winwin_id": pid,
                        "name": pname,
                        "number": _safe_int(p.get("shirt_number"), 0),
                        "position": role,
                        "photoUrl": p.get("imageSrc") or None,
                        "nationality": p.get("nationality") or None,
                        "marketValue": str(p.get("marketValue") or "").strip() or None,
                        "isCaptain": p.get("isCaptain") is True,
                    }
                )

            dom_lid = ordered_leagues[0].get("canonical_id") if ordered_leagues else None
            en_team_name = (
                english_team_name(detected_team_name, league_id=dom_lid)
                if detected_team_name
                else None
            )
            payload = {
                "source": "winwin",
                "team_id": f"ww_{norm_tid}",
                "teamName": en_team_name or detected_team_name,
                "teamNameAr": detected_team_name,
                "teamLogo": detected_team_logo,
                "domesticLeague": ordered_leagues[0] if ordered_leagues else None,
                "summary": sum_dict,
                "news": news_articles,
                "bestPlayers": sum_dict.get("bestPlayersData") or [],
                "leagues": ordered_leagues,
                "standingsSeasons": standings_raw.get("seasons") if isinstance(standings_raw, dict) else [],
                "matches": matches,
                "coachName": coach_name,
                "coachPhotoUrl": coach_photo,
                "squad": squad_out,
            }
            self._cache[cache_key] = (now + self.TTL_TEAM, payload)
            return payload
        except Exception as exc:
            logger.warning("WinWin team failed for %s (%s)", norm_tid, exc)
            if cached is not None:
                return {**cached[1], "stale": True}
            raise

    async def get_arabic_teams(self, query: str = "") -> Dict[str, Any]:
        """Collects teams across priority Arabic leagues (RAM-cached 30 min) and filters by query."""
        cache_key = "ww_arabic_teams_all"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and now <= cached[0]:
            all_items = cached[1].get("teams") or []
        else:
            league_results = await asyncio.gather(
                *(self.get_league_matches(lid) for lid in _PRIORITY_ARABIC_LEAGUES),
                return_exceptions=True,
            )
            standings_results = await asyncio.gather(
                *(self.get_standings(lid) for lid in _PRIORITY_ARABIC_LEAGUES),
                return_exceptions=True,
            )
            teams_by_id: Dict[str, Dict[str, Any]] = {}
            for lr in league_results:
                if not isinstance(lr, dict):
                    continue
                lid = str(lr.get("league_id") or "")
                canon_lid = str(lr.get("canonical_id") or resolve_canonical_league_id(lid))
                for t in lr.get("teams") or []:
                    if not isinstance(t, dict):
                        continue
                    tid = str(t.get("id") or "")
                    tname = str(t.get("name") or "").strip()
                    if not tid or not tname:
                        continue
                    ww_id = tid if tid.startswith("ww_") else f"ww_{tid}"
                    if ww_id not in teams_by_id:
                        tname_en = english_team_name(tname, league_id=canon_lid)
                        teams_by_id[ww_id] = {
                            "id": ww_id,
                            "name": tname_en,
                            "nameEn": tname_en,
                            "nameAr": tname,
                            "shortName": tname_en,
                            "logo": t.get("logo") or None,
                            "league_id": lid,
                            "canonical_league_id": canon_lid,
                        }
            for sr in standings_results:
                if not isinstance(sr, dict):
                    continue
                data = sr.get("data") if isinstance(sr.get("data"), dict) else {}
                lid = str(data.get("league_id") or "")
                canon_lid = resolve_canonical_league_id(lid)
                for row in data.get("standings") or []:
                    if not isinstance(row, dict):
                        continue
                    tid = str(row.get("team_id") or "")
                    tname_ar = str(row.get("team_name_ar") or row.get("team_name") or "").strip()
                    tname_en = str(row.get("team_name") or "").strip()
                    if not tid or not (tname_en or tname_ar):
                        continue
                    ww_id = tid if tid.startswith("ww_") else f"ww_{tid}"
                    if ww_id not in teams_by_id:
                        resolved_en = english_team_name(tname_ar or tname_en, league_id=canon_lid)
                        teams_by_id[ww_id] = {
                            "id": ww_id,
                            "name": resolved_en,
                            "nameEn": resolved_en,
                            "nameAr": tname_ar or tname_en,
                            "shortName": resolved_en,
                            "logo": row.get("logo") or None,
                            "league_id": lid,
                            "canonical_league_id": canon_lid,
                        }
            all_items = list(teams_by_id.values())
            if all_items:
                self._cache[cache_key] = (now + self.TTL_TEAM, {"teams": all_items})

        q = _norm_team_name(query)
        items = list(all_items)
        if q:
            items = [
                t for t in items
                if q in _norm_team_name(t["name"]) or q in _norm_team_name(t.get("nameAr") or "")
            ]
        return {"source": "winwin", "count": len(items), "teams": items}
