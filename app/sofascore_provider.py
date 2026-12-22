"""On-demand SofaScore enrichment provider (stats, player stats, shotmap, real heatmap).

Design guarantees zero negative impact on Render:
1. Only called on-demand when a user opens a Match Detail screen (NEVER in `/live` poller).
2. Strict circuit breaker: HTTP 403/429 trips a 5-minute cooldown returning empty immediately.
3. Short timeouts (4s search, 4s per sub-call) + parallel fan-out.
4. In-memory TTL cache (35s live, 6h finished) paired with Cloudflare Edge cache (24h finished).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import re
import time
import unicodedata
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("scorelive.sofascore")

SS_BASE = "https://www.sofascore.com/api/v1"
NON_SENIOR_RE = re.compile(
    r"\b(women|woman|womens|fem|femenino|feminin|ladies|u17|u18|u19|u20|u21|u22|u23|youth|reserves?|ii|iii)\b|\(w\)",
    re.IGNORECASE,
)

ALIASES = {
    "man utd": "manchester united",
    "man united": "manchester united",
    "man city": "manchester city",
    "spurs": "tottenham hotspur",
    "wolves": "wolverhampton",
    "psg": "paris saint germain",
    "inter": "inter milan",
    "ath bilbao": "athletic club",
    "betis": "real betis",
    "bayern": "bayern munchen",
    "dortmund": "borussia dortmund",
    "al ahly": "al ahly cairo",
    "esperance": "esperance tunis",
}


def _strip_accents(s: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(ch)
    )


def _norm(s: str) -> str:
    raw = re.sub(r"[^a-z0-9\u0600-\u06ff]+", " ", _strip_accents(s).lower()).strip()
    raw = ALIASES.get(raw, raw)
    stripped = re.sub(
        r"\b(fc|cf|sc|ac|as|cd|ud|rc|rcd|afc|ssc|fk|sk|bk|ik|nk|sv|vfl|vfb|tsg|fsv|ca|club|de|del|la|el|al)\b",
        " ",
        raw,
    )
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return ALIASES.get(stripped, stripped) or raw


def _sim(a: str, b: str) -> float:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if len(na) >= 4 and len(nb) >= 4 and (na in nb or nb in na):
        return 0.88
    ta = {w for w in na.split() if len(w) >= 3}
    tb = {w for w in nb.split() if len(w) >= 3}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


def _compact_player(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    pl = entry.get("player") or {}
    st = entry.get("statistics") or {}
    pid = pl.get("id")
    name = (pl.get("name") or "").strip()
    if not pid or not name:
        return None
    mins = st.get("minutesPlayed")
    if mins is None and not st.get("rating"):
        return None
    return {
        "id": int(pid),
        "name": name,
        "shortName": (pl.get("shortName") or name).strip(),
        "number": pl.get("jerseyNumber") or entry.get("shirtNumber") or "",
        "position": pl.get("position") or entry.get("position") or "",
        "sub": bool(entry.get("substitute")),
        "minutes": int(mins) if isinstance(mins, (int, float)) else 0,
        "rating": round(float(st["rating"]), 2) if isinstance(st.get("rating"), (int, float)) else None,
        "goals": int(st.get("goals") or 0),
        "assists": int(st.get("goalAssist") or 0),
        "xa": round(float(st["expectedAssists"]), 2) if isinstance(st.get("expectedAssists"), (int, float)) else None,
        "shots": int(st.get("totalShots") or (
            int(st.get("onTargetScoringAttempt") or 0)
            + int(st.get("shotOffTarget") or 0)
            + int(st.get("blockedScoringAttempt") or 0)
        )),
        "shotsOnTarget": int(st.get("onTargetScoringAttempt") or 0),
        "passes": int(st.get("totalPass") or 0),
        "accuratePasses": int(st.get("accuratePass") or 0),
        "bigChancesCreated": int(st.get("bigChanceCreated") or 0),
        "bigChancesMissed": int(st.get("bigChanceMissed") or 0),
        "tackles": int(st.get("totalTackle") or 0),
        "tacklesWon": int(st.get("wonTackle") or 0),
        "interceptions": int(st.get("interceptionWon") or 0),
        "recoveries": int(st.get("ballRecovery") or 0),
        "clearances": int(st.get("totalClearance") or 0),
        "touches": int(st.get("touches") or 0),
        "duelsWon": int(st.get("duelWon") or 0),
        "duelsLost": int(st.get("duelLost") or 0),
        "aerialWon": int(st.get("aerialWon") or 0),
        "dribbles": int(st.get("totalContest") or 0),
        "dribblesWon": int(st.get("wonContest") or 0),
        "fouls": int(st.get("fouls") or 0),
        "wasFouled": int(st.get("wasFouled") or 0),
        "saves": int(st.get("saves") or 0),
        "goalsPrevented": round(float(st["goalsPrevented"]), 2) if isinstance(st.get("goalsPrevented"), (int, float)) else None,
        "carries": int(st.get("ballCarriesCount") or 0),
        "carriesDistance": round(float(st["totalBallCarriesDistance"]), 1) if isinstance(st.get("totalBallCarriesDistance"), (int, float)) else None,
        "progressiveCarries": int(st.get("progressiveBallCarriesCount") or 0),
        "topSpeed": round(float(st["topSpeed"]), 1) if isinstance(st.get("topSpeed"), (int, float)) else None,
        "distanceKm": round(float(st["kilometersCovered"]), 2) if isinstance(st.get("kilometersCovered"), (int, float)) else None,
        "sprints": int(st["numberOfSprints"]) if isinstance(st.get("numberOfSprints"), (int, float)) else None,
    }


def _compact_stats(raw_stats: Dict[str, Any]) -> List[Dict[str, Any]]:
    periods = raw_stats.get("statistics") or []
    all_period = next((p for p in periods if str(p.get("period")).upper() == "ALL"), None)
    if not all_period and periods:
        all_period = periods[0]
    if not all_period:
        return []
    out_groups: List[Dict[str, Any]] = []
    for g in all_period.get("groups") or []:
        items = []
        for it in g.get("statisticsItems") or []:
            name = (it.get("name") or "").strip()
            hv = it.get("home")
            av = it.get("away")
            if not name or hv is None or av is None:
                continue
            items.append({
                "name": name,
                "home": str(hv),
                "away": str(av),
                "compareCode": it.get("compareCode"),
            })
        if items:
            out_groups.append({"group": (g.get("groupName") or "Stats").strip(), "items": items})
    return out_groups


class SofaScoreStatsProvider:
    def __init__(self) -> None:
        self._cooldown_until: float = 0.0
        self._cache: Dict[str, Tuple[float, float, Dict[str, Any]]] = {}
        self._heatmap_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._curl_ok: bool = True

    async def start(self) -> None:
        try:
            import curl_cffi  # noqa: F401
        except Exception:
            self._curl_ok = False
            logger.warning("curl_cffi unavailable; SofaScore stats provider disabled")

    async def close(self) -> None:
        self._cache.clear()
        self._heatmap_cache.clear()

    def _in_cooldown(self) -> bool:
        return time.monotonic() < self._cooldown_until

    def _get_json_sync(self, url: str, timeout: float = 4.5) -> Optional[Dict[str, Any]]:
        if not self._curl_ok or self._in_cooldown():
            return None
        try:
            from curl_cffi import requests as cr

            r = cr.get(url, impersonate="chrome", timeout=timeout)
            if r.status_code in (403, 429):
                self._cooldown_until = time.monotonic() + 300.0
                logger.warning("SofaScore HTTP %d -> cooling down 5m (%s)", r.status_code, url)
                return None
            if r.status_code != 200 or not r.content:
                return None
            data = r.json()
            return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.debug("SofaScore fetch failed (%s): %s", url, exc)
            return None

    async def _get_json(self, url: str, timeout: float = 4.5) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._get_json_sync, url, timeout)

    async def _find_event_id(self, home: str, away: str, date_str: Optional[str]) -> Optional[int]:
        if self._in_cooldown():
            return None
        q = urllib.parse.quote(home.strip())
        sr = await self._get_json(f"{SS_BASE}/search/all?q={q}", timeout=4.5)
        if not sr:
            return None
        team_ids: List[int] = []
        for item in sr.get("results") or []:
            if item.get("type") != "team":
                continue
            ent = item.get("entity") or {}
            tname = (ent.get("name") or "").strip()
            if NON_SENIOR_RE.search(tname):
                continue
            if _sim(home, tname) >= 0.65:
                tid = ent.get("id")
                if isinstance(tid, int):
                    team_ids.append(tid)
                    break
        if not team_ids:
            return None

        target_ts: Optional[float] = None
        if date_str:
            try:
                clean = date_str.strip()[:10]
                target_ts = datetime.strptime(clean, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
            except Exception:
                target_ts = None

        ev_data = await self._get_json(f"{SS_BASE}/team/{team_ids[0]}/events/last/0", timeout=4.5)
        events = list((ev_data or {}).get("events") or [])
        if not events:
            return None

        best_id: Optional[int] = None
        best_score = 0.0
        for ev in reversed(events):
            hn = (ev.get("homeTeam") or {}).get("name") or ""
            an = (ev.get("awayTeam") or {}).get("name") or ""
            lg = ((ev.get("tournament") or {}).get("name")) or ""
            if NON_SENIOR_RE.search(f"{hn} {an} {lg}"):
                continue
            s_dir = min(_sim(home, hn), _sim(away, an))
            s_swp = min(_sim(home, an), _sim(away, hn))
            s = max(s_dir, s_swp)
            if s < 0.60:
                continue
            ts = ev.get("startTimestamp")
            if target_ts and isinstance(ts, (int, float)):
                diff_days = abs(ts - target_ts) / 86400.0
                if diff_days > 2.5:
                    continue
                s += max(0.0, 0.25 - diff_days * 0.08)
            if s > best_score and isinstance(ev.get("id"), int):
                best_score = s
                best_id = ev["id"]
        return best_id

    async def get_match_stats(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
        finished: bool = False,
    ) -> Dict[str, Any]:
        key = f"{_norm(home)}|{_norm(away)}|{(date_str or '')[:10]}"
        now_m = time.monotonic()
        cached = self._cache.get(key)
        if cached and (now_m - cached[0]) < cached[1]:
            return cached[2]

        empty: Dict[str, Any] = {
            "found": False,
            "source": "sofascore",
            "event_id": None,
            "team_stats": [],
            "home_players": [],
            "away_players": [],
            "shots": [],
            "cooldown": self._in_cooldown(),
        }
        eid = await self._find_event_id(home, away, date_str)
        if not eid:
            # Brief negative cache so repeat taps don't hammer SofaScore
            self._cache[key] = (now_m, 180.0, empty)
            return empty

        stats_r, lineups_r, shotmap_r = await asyncio.gather(
            self._get_json(f"{SS_BASE}/event/{eid}/statistics", timeout=4.5),
            self._get_json(f"{SS_BASE}/event/{eid}/lineups", timeout=4.5),
            self._get_json(f"{SS_BASE}/event/{eid}/shotmap", timeout=4.5),
        )

        team_stats = _compact_stats(stats_r or {})
        home_players: List[Dict[str, Any]] = []
        away_players: List[Dict[str, Any]] = []
        if lineups_r:
            for side, target in (("home", home_players), ("away", away_players)):
                for entry in (lineups_r.get(side) or {}).get("players") or []:
                    cp = _compact_player(entry)
                    if cp:
                        target.append(cp)
            home_players.sort(key=lambda p: (p.get("rating") or 0.0), reverse=True)
            away_players.sort(key=lambda p: (p.get("rating") or 0.0), reverse=True)

        shots: List[Dict[str, Any]] = []
        for sh in (shotmap_r or {}).get("shotmap") or []:
            coords = sh.get("playerCoordinates") or {}
            x = coords.get("x")
            y = coords.get("y")
            if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
                continue
            shots.append({
                "x": round(float(x), 1),
                "y": round(float(y), 1),
                "xg": round(float(sh["xg"]), 3) if isinstance(sh.get("xg"), (int, float)) else None,
                "xgot": round(float(sh["xgot"]), 3) if isinstance(sh.get("xgot"), (int, float)) else None,
                "shotType": sh.get("shotType") or "",
                "situation": sh.get("situation") or "",
                "bodyPart": sh.get("bodyPart") or "",
                "isHome": bool(sh.get("isHome")),
                "playerName": ((sh.get("player") or {}).get("name")) or "",
                "minute": int(sh.get("time") or 0),
            })

        found = bool(team_stats or home_players or away_players or shots)
        payload = {
            "found": found,
            "source": "sofascore",
            "event_id": eid,
            "team_stats": team_stats,
            "home_players": home_players,
            "away_players": away_players,
            "shots": shots,
            "cooldown": False,
        }
        ttl = 21600.0 if (finished and found) else (35.0 if found else 180.0)
        if len(self._cache) > 250:
            for kk in list(self._cache.keys())[:80]:
                self._cache.pop(kk, None)
        self._cache[key] = (now_m, ttl, payload)
        return payload

    async def get_player_heatmap(self, event_id: int, player_id: int) -> Dict[str, Any]:
        key = f"{event_id}:{player_id}"
        now_m = time.monotonic()
        cached = self._heatmap_cache.get(key)
        if cached and (now_m - cached[0]) < 86400.0:
            return cached[1]
        raw = await self._get_json(
            f"{SS_BASE}/event/{event_id}/player/{player_id}/heatmap",
            timeout=4.5,
        )
        pts = [
            {"x": round(float(p["x"]), 1), "y": round(float(p["y"]), 1)}
            for p in ((raw or {}).get("heatmap") or [])
            if isinstance(p.get("x"), (int, float)) and isinstance(p.get("y"), (int, float))
        ]
        payload = {
            "found": bool(pts),
            "source": "sofascore",
            "event_id": event_id,
            "player_id": player_id,
            "points": pts,
        }
        if len(self._heatmap_cache) > 400:
            for kk in list(self._heatmap_cache.keys())[:100]:
                self._heatmap_cache.pop(kk, None)
        if pts:
            self._heatmap_cache[key] = (now_m, payload)
        return payload
