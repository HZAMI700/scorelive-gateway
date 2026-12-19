from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx

from app.canonical import canonical_team_key, normalize_multilang_name

logger = logging.getLogger("scorelive.kooora")

KOOORA_BASE = "https://www.kooora.com"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ar,en;q=0.9",
}

_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
    re.S | re.IGNORECASE,
)

_STAT_LABELS: Dict[str, str] = {
    "POSSESSION": "Possession",
    "SHOT_TOTAL": "Total Shots",
    "TOTAL_SHOTS": "Total Shots",
    "SHOT_ON_TARGET": "Shots on Target",
    "SHOT_OFF_TARGET": "Shots off Target",
    "SHOT_BLOCKED": "Blocked Shots",
    "CORNER_TOTAL": "Corners",
    "CORNERS": "Corners",
    "FOUL_COMMITED": "Fouls",
    "FOULS": "Fouls",
    "OFFSIDE_TOTAL": "Offsides",
    "OFFSIDES": "Offsides",
    "YELLOW_CARD": "Yellow Cards",
    "RED_CARD": "Red Cards",
    "PASS_TOTAL": "Total Passes",
    "PASS_ACCURATE": "Accurate Passes",
    "PASS_ACCURACY": "Pass Accuracy",
    "SAVE_TOTAL": "Saves",
    "TACKLE_TOTAL": "Tackles",
    "INTERCEPTION_TOTAL": "Interceptions",
    "CLEARANCE_TOTAL": "Clearances",
    "BIG_CHANCE": "Big Chances",
    "EXPECTED_GOALS": "Expected Goals (xG)",
}


def _team_matches(a: str, b: str) -> bool:
    if not a or not b:
        return False
    ka = canonical_team_key(a)
    kb = canonical_team_key(b)
    if ka and kb and ka == kb:
        return True
    na = normalize_multilang_name(a)
    nb = normalize_multilang_name(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    na_no_al = re.sub(r"\bال", "", na).strip()
    nb_no_al = re.sub(r"\bال", "", nb).strip()
    if na_no_al and nb_no_al and na_no_al == nb_no_al:
        return True
    if len(ka) >= 4 and len(kb) >= 4 and (ka in kb or kb in ka):
        return True
    return False


def extract_next_data(html: str) -> Dict[str, Any]:
    m = _NEXT_DATA_RE.search(html or "")
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except Exception:
        return {}


def parse_kooora_schedule_next_data(next_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extracts `(id, url, teamA, teamB, status, minute, scoreA, scoreB, startDate)` from Kooora's day page."""
    raw_comps = (next_data.get("props") or {}).get("pageProps", {}).get("data")
    if not isinstance(raw_comps, list):
        return []
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for comp in raw_comps:
        if not isinstance(comp, dict):
            continue
        for m in comp.get("matches") or []:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            ta = m.get("teamA") or {}
            tb = m.get("teamB") or {}
            name_a = str(ta.get("name") or ta.get("longName") or "").strip()
            name_b = str(tb.get("name") or tb.get("longName") or "").strip()
            if not name_a or not name_b:
                continue
            seen.add(mid)
            score = m.get("score") or {}
            period = m.get("period") or {}
            url_path = str(m.get("url") or "").strip()
            if not url_path:
                slug = f"{name_a.replace(' ', '-')}-v-{name_b.replace(' ', '-')}"
                url_path = f"/كرة-القدم/مباراة/{slug}/{mid}"
            out.append(
                {
                    "id": mid,
                    "url": url_path,
                    "home": name_a,
                    "away": name_b,
                    "status": str(m.get("status") or "").upper(),
                    "minute": period.get("minute") if isinstance(period, dict) else None,
                    "period_type": str(period.get("type") or "").upper()
                    if isinstance(period, dict)
                    else "",
                    "home_score": score.get("teamA") if isinstance(score, dict) else None,
                    "away_score": score.get("teamB") if isinstance(score, dict) else None,
                    "start_date": str(m.get("startDate") or ""),
                }
            )
    return out


def _map_pos(raw: str) -> str:
    u = (raw or "").upper()
    if "GOAL" in u or u == "GK":
        return "GK"
    if "DEF" in u or u == "D":
        return "DEF"
    if "FOR" in u or "ATT" in u or "STR" in u or u == "F":
        return "FWD"
    return "MID"


def _format_formation(raw: str) -> str:
    s = re.sub(r"[^0-9\-]", "", raw or "")
    if "-" in s:
        return s
    if len(s) in (3, 4) and s.isdigit():
        return "-".join(list(s))
    return s or "4-3-3"


def parse_kooora_match_detail(
    next_data: Dict[str, Any],
    requested_home: str,
    requested_away: str,
) -> Dict[str, Any]:
    """Normalizes Kooora's live Opta/StatsPerform match JSON into unified live stats,
    minute/score/status, lineups, events, and H2H (respecting home/away swap)."""
    data = (next_data.get("props") or {}).get("pageProps", {}).get("data") or {}
    match = data.get("match") or {}
    if not isinstance(match, dict) or not match:
        return {"source": "kooora", "found": False}

    ta = match.get("teamA") or {}
    tb = match.get("teamB") or {}
    name_a = str(ta.get("name") or ta.get("longName") or "").strip()
    name_b = str(tb.get("name") or tb.get("longName") or "").strip()

    swapped = False
    if _team_matches(name_a, requested_away) and _team_matches(name_b, requested_home):
        swapped = True

    def _side_val(va: Any, vb: Any) -> Tuple[Any, Any]:
        return (vb, va) if swapped else (va, vb)

    raw_status = str(match.get("status") or "").upper()
    period = match.get("period") or {}
    period_type = str(period.get("type") or "").upper() if isinstance(period, dict) else ""
    minute = period.get("minute") if isinstance(period, dict) else None
    extra = period.get("extra") if isinstance(period, dict) else None

    if raw_status == "LIVE":
        norm_status = "ht" if "HALF_TIME" in period_type or period_type == "HT" else "live"
    elif raw_status in ("RESULT", "FINISHED", "FT", "FULL_TIME"):
        norm_status = "finished"
    else:
        norm_status = "upcoming"

    score = match.get("score") or {}
    hs, as_ = _side_val(score.get("teamA"), score.get("teamB"))

    # 1. Live Match Stats (summary + attacking + passing + duels + defence + discipline)
    stats_out: List[Dict[str, str]] = []
    seen_labels: set[str] = set()
    raw_stats = match.get("stats") or {}
    if isinstance(raw_stats, dict):
        for group_key in ("summary", "attacking", "passing", "defence", "discipline", "duels"):
            items = raw_stats.get(group_key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                st_type = str(item.get("type") or "").upper()
                label = _STAT_LABELS.get(st_type)
                if not label or label in seen_labels:
                    continue
                va_raw = item.get("teamA")
                vb_raw = item.get("teamB")
                if va_raw is None and vb_raw is None:
                    continue
                hv, av = _side_val(va_raw, vb_raw)
                is_pct = st_type in ("POSSESSION", "PASS_ACCURACY")
                hv_str = f"{hv}%" if is_pct and "%" not in str(hv) else str(hv)
                av_str = f"{av}%" if is_pct and "%" not in str(av) else str(av)
                seen_labels.add(label)
                stats_out.append({"label": label, "home": hv_str, "away": av_str})

    # 2. Live Events (goals, cards, subs from match.keyEvents or scorers)
    events_out: List[Dict[str, Any]] = []
    for ev in (match.get("keyEvents") or []):
        if not isinstance(ev, dict):
            continue
        ev_type_raw = str(ev.get("__typename") or ev.get("type") or "").lower()
        side_raw = str(ev.get("team") or ev.get("side") or "").upper()
        is_a = side_raw in ("TEAMA", "A", "HOME") or str(ev.get("teamId") or "") == str(ta.get("id") or "")
        side = ("away" if is_a else "home") if swapped else ("home" if is_a else "away")
        ev_min = ev.get("minute")
        if isinstance(ev.get("period"), dict) and ev_min is None:
            ev_min = ev["period"].get("minute")
        player_obj = ev.get("person") or ev.get("player") or ev.get("playerIn") or {}
        player_name = str(
            player_obj.get("name") if isinstance(player_obj, dict) else (ev.get("playerName") or "")
        ).strip()
        if not player_name:
            continue
        if "goal" in ev_type_raw:
            t_kind = "goal"
        elif "red" in ev_type_raw or str(ev.get("cardType") or "").upper() == "RED":
            t_kind = "red"
        elif "card" in ev_type_raw or "yellow" in ev_type_raw:
            t_kind = "yellow"
        elif "sub" in ev_type_raw:
            t_kind = "sub"
        else:
            continue
        assist_obj = ev.get("assist") or ev.get("playerOut") or {}
        assist_name = str(assist_obj.get("name") if isinstance(assist_obj, dict) else "").strip()
        events_out.append(
            {
                "minute": int(ev_min) if isinstance(ev_min, (int, float)) else 0,
                "side": side,
                "type": t_kind,
                "player": player_name,
                "assist": assist_name or None,
            }
        )

    # 3. Confirmed Lineups
    raw_lu = match.get("lineups") or {}
    def _parse_side_lineup(side_obj: Any) -> Dict[str, Any]:
        if not isinstance(side_obj, dict):
            return {"formation": "", "starters": [], "subs": []}
        formation = _format_formation(str(side_obj.get("formation") or ""))
        starters: List[Dict[str, Any]] = []
        subs: List[Dict[str, Any]] = []
        for idx, p in enumerate(side_obj.get("lineup") or []):
            if not isinstance(p, dict):
                continue
            person = p.get("person") or {}
            pname = str(person.get("name") or "").strip()
            if not pname:
                continue
            img = (person.get("image") or {}) if isinstance(person, dict) else {}
            img_url = str(img.get("url") or "")
            if img.get("isPlaceholder") or "default.png" in img_url:
                img_url = ""
            starters.append(
                {
                    "id": str(person.get("id") or f"k_{idx}"),
                    "name": pname,
                    "number": int(p.get("shirtNumber") or 0),
                    "position": _map_pos(str(p.get("position") or "")),
                    "is_captain": bool(p.get("isCaptain")),
                    "formation_place": idx + 1,
                    "photo_url": img_url or None,
                }
            )
        for idx, p in enumerate(side_obj.get("subs") or side_obj.get("substitutes") or []):
            if not isinstance(p, dict):
                continue
            person = p.get("person") or {}
            pname = str(person.get("name") or "").strip()
            if not pname:
                continue
            img = (person.get("image") or {}) if isinstance(person, dict) else {}
            img_url = str(img.get("url") or "")
            if img.get("isPlaceholder") or "default.png" in img_url:
                img_url = ""
            subs.append(
                {
                    "id": str(person.get("id") or f"ks_{idx}"),
                    "name": pname,
                    "number": int(p.get("shirtNumber") or 0),
                    "position": _map_pos(str(p.get("position") or "")),
                    "photo_url": img_url or None,
                }
            )
        return {"formation": formation, "starters": starters, "subs": subs}

    lu_a = _parse_side_lineup(raw_lu.get("teamA"))
    lu_b = _parse_side_lineup(raw_lu.get("teamB"))
    home_lu, away_lu = _side_val(lu_a, lu_b)

    # 4. H2H Meetings
    h2h_out: List[Dict[str, Any]] = []
    raw_h2h = (data.get("h2h") or {}).get("matches") or []
    for hm in raw_h2h:
        if not isinstance(hm, dict):
            continue
        hta = (hm.get("teamA") or {}).get("name") or ""
        htb = (hm.get("teamB") or {}).get("name") or ""
        hsc = hm.get("score") or {}
        sa, sb = hsc.get("teamA"), hsc.get("teamB")
        if sa is None or sb is None or not hta or not htb:
            continue
        aligned_h = requested_home if _team_matches(hta, requested_home) else (
            requested_away if _team_matches(hta, requested_away) else hta
        )
        aligned_a = requested_away if _team_matches(htb, requested_away) else (
            requested_home if _team_matches(htb, requested_home) else htb
        )
        comp_name = str(((hm.get("competition") or {}).get("name")) or "Kooora H2H")
        h2h_out.append(
            {
                "date": str(hm.get("startDate") or "")[:10],
                "home_name": aligned_h,
                "away_name": aligned_a,
                "home_score": int(sa),
                "away_score": int(sb),
                "competition": comp_name,
            }
        )

    return {
        "source": "kooora",
        "found": True,
        "status": norm_status,
        "minute": int(minute) if isinstance(minute, (int, float)) else None,
        "extra_minute": int(extra) if isinstance(extra, (int, float)) and extra > 0 else None,
        "home_score": int(hs) if isinstance(hs, (int, float)) else None,
        "away_score": int(as_) if isinstance(as_, (int, float)) else None,
        "stats": stats_out,
        "events": events_out,
        "home_lineup": home_lu,
        "away_lineup": away_lu,
        "h2h": h2h_out,
        "home_form": [],
        "away_form": [],
    }


class KoooraLiveProvider:
    """Real-time Kooora.com (`__NEXT_DATA__` Opta/StatsPerform JSON) provider
    supplying live minute, score, deep match stats, confirmed lineups, events,
    and H2H for CAF Champions League & Arabic leagues."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._schedule_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._detail_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(12.0),
                headers=DEFAULT_HEADERS,
                follow_redirects=True,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _fetch_day_schedule(self, date_iso: Optional[str] = None) -> List[Dict[str, Any]]:
        key = (date_iso or "today")[:10]
        now = time.monotonic()
        cached = self._schedule_cache.get(key)
        # Short 20s cache for today so live kickoffs flip immediately without "Starting soon" lag!
        ttl = 20.0 if key == "today" or key == datetime.now(timezone.utc).strftime("%Y-%m-%d") else 300.0
        if cached and now - cached[0] < ttl:
            return cached[1]
        if self._client is None:
            await self.start()
        assert self._client is not None
        try:
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if not date_iso or date_iso[:10] == today_str:
                path = quote("كرة-القدم/مباريات-اليوم")
            else:
                path = quote(f"كرة-القدم/مباريات/{date_iso[:10]}")
            resp = await self._client.get(f"{KOOORA_BASE}/{path}")
            if resp.status_code != 200:
                return []
            items = parse_kooora_schedule_next_data(extract_next_data(resp.text))
            self._schedule_cache[key] = (now, items)
            return items
        except Exception as exc:
            logger.debug("Kooora schedule fetch failed (%s): %s", key, exc)
            return []

    async def _find_match_url(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Optional[str]:
        candidates: List[Optional[str]] = [None]
        if date_str:
            m = re.search(r"(\d{4}-\d{2}-\d{2})", date_str)
            if m:
                d0 = m.group(1)
                if d0 != datetime.now(timezone.utc).strftime("%Y-%m-%d"):
                    candidates.insert(0, d0)
                else:
                    candidates = [d0]
        for d in candidates:
            items = await self._fetch_day_schedule(d)
            for it in items:
                if (_team_matches(it["home"], home) and _team_matches(it["away"], away)) or (
                    _team_matches(it["home"], away) and _team_matches(it["away"], home)
                ):
                    return str(it["url"])
        return None

    async def get_match_extra(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        ck = f"{canonical_team_key(home)}:{canonical_team_key(away)}:{(date_str or '')[:10]}"
        now = time.monotonic()
        cached = self._detail_cache.get(ck)
        if cached:
            is_live = cached[1].get("status") in ("live", "ht")
            ttl = 8.0 if is_live else 120.0
            if now - cached[0] < ttl:
                return cached[1]

        url_path = await self._find_match_url(home, away, date_str=date_str)
        if not url_path:
            return {"source": "kooora", "found": False}

        if self._client is None:
            await self.start()
        assert self._client is not None
        try:
            full_url = (
                url_path
                if url_path.startswith("http")
                else f"{KOOORA_BASE}{quote(url_path, safe='/?=&:%')}"
            )
            resp = await self._client.get(full_url)
            if resp.status_code != 200:
                return {"source": "kooora", "found": False}
            parsed = parse_kooora_match_detail(extract_next_data(resp.text), home, away)
            if parsed.get("found"):
                self._detail_cache[ck] = (now, parsed)
            return parsed
        except Exception as exc:
            logger.debug("Kooora match detail fetch failed (%s): %s", url_path, exc)
            return {"source": "kooora", "found": False}

    async def get_lineups(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        extra = await self.get_match_extra(home=home, away=away, date_str=date_str)
        if not extra.get("found"):
            return {"source": "kooora", "found": False, "home": {"starters": [], "subs": []}, "away": {"starters": [], "subs": []}}
        hl = extra.get("home_lineup") or {"starters": [], "subs": []}
        al = extra.get("away_lineup") or {"starters": [], "subs": []}
        has_any = len(hl.get("starters") or []) >= 7 or len(al.get("starters") or []) >= 7
        return {
            "source": "kooora",
            "found": has_any,
            "home": hl,
            "away": al,
        }

    async def get_h2h(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        extra = await self.get_match_extra(home=home, away=away, date_str=date_str)
        meetings = extra.get("h2h") or []
        return {
            "source": "kooora",
            "found": bool(meetings),
            "meetings": meetings,
        }
