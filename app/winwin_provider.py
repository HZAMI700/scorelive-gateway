from __future__ import annotations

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
    "آسيا",
    "الخليج",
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
    is_live = (raw in _LIVE_STATUSES or period in ("1h", "2h", "ht", "et", "pen")) and not is_finished and not is_cancelled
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


def parse_winwin_payload(
    raw_leagues: Any,
    *,
    arabic_only: bool = False,
    live_only: bool = False,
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
            if not isinstance(m, dict):
                continue
            st = _parse_status(m)
            if live_only and not st["live"]:
                continue

            mid = str(m.get("id") or "")
            t1 = m.get("team1") or {}
            t2 = m.get("team2") or {}
            t1_id = str(t1.get("id") or "")
            t2_id = str(t2.get("id") or "")

            matches_out.append(
                {
                    "id": f"ww_{mid}",
                    "winwin_id": mid,
                    "source": "winwin",
                    "league_id": f"ww_{lid}" if lid else "",
                    "leagueName": lname,
                    "leagueLogo": lg.get("logo") or None,
                    "is_arabic_league": is_ar,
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
            )

    return leagues_out, matches_out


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
    """Async lightweight scraper for WinWin.com (141 leagues, no Cloudflare)."""

    TTL_SECONDS = 30.0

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

    async def _fetch_raw(self, date: Optional[str] = None) -> Any:
        await self.start()
        assert self._client is not None
        url = WINWIN_MATCHES_URL
        if date:
            url = f"{url}&date={date}"
        resp = await self._client.get(url)
        resp.raise_for_status()
        return resp.json()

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
            )
            payload: Dict[str, Any] = {
                "source": "winwin",
                "leagues_count": len(leagues),
                "count": len(matches),
                "leagues": leagues,
                "matches": matches,
            }
            self._cache[cache_key] = (now + self.TTL_SECONDS, payload)
            return payload
        except Exception as exc:
            logger.warning("WinWin fetch failed (%s); checking stale cache", exc)
            if cached is not None:
                return {**cached[1], "stale": True}
            raise
