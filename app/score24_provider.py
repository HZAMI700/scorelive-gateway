from __future__ import annotations

import html as html_lib
import logging
import re
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
import httpx

logger = logging.getLogger("scorelive.score24")

SCORE24_BASE = "https://www.score24.com"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
}

# Major Score24 competition eventIds to harvest participant IDs (pid) when a match
# is not on today's livescore.jsp window (e.g. yesterday's or upcoming week's games).
SCORE24_COMP_SEEDS: Tuple[str, ...] = (
    "6111",  # Serie A
    "6115",  # Bundesliga
    "6108",  # Premier League
    "6112",  # La Liga
    "6114",  # Ligue 1
    "6106",  # Champions League
    "6107",  # Europa League
)


def _norm(text: str) -> str:
    s = html_lib.unescape(text or "")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub(r"\b(fc|cf|sc|ac|as|cd|ud|rc|rcd|afc|ssc|sv|fk|sk|de|club|real|atletico)\b", " ", s)
    s = re.sub(r"[^a-z0-9\u0600-\u06ff]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _team_match(a: str, b: str) -> bool:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if len(na) >= 4 and len(nb) >= 4 and (na in nb or nb in na):
        return True
    ta = {w for w in na.split() if len(w) >= 3}
    tb = {w for w in nb.split() if len(w) >= 3}
    return bool(ta and tb and (ta & tb))


class Score24H2HProvider:
    """Server-side Score24.com H2H provider using exact `pid1`/`pid2` parameters
    and `<div class="s24m-meet">` parsing from `statistics3/head2head.jsp`."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._index_cache: Optional[Tuple[float, List[Dict[str, str]]]] = None
        self._team_pid_cache: Dict[str, Tuple[str, str]] = {}  # norm_name -> (pid, eventId)
        self._h2h_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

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

    async def _fetch_compare_index(self) -> List[Dict[str, str]]:
        now = time.monotonic()
        if self._index_cache and now - self._index_cache[0] < 600.0:
            return self._index_cache[1]
        if self._client is None:
            await self.start()
        assert self._client is not None
        resp = await self._client.get(
            f"{SCORE24_BASE}/ls5/livescore.jsp",
            params={"partner": "score24", "lang": "eng"},
        )
        if resp.status_code != 200:
            return []

        entries: List[Dict[str, str]] = []
        for m in re.finditer(
            r"openCompare\('(\d+)','(\d+)','(\d+)'\);[^\"']*\"[^>]*>([^<]+)</a>",
            resp.text,
            re.IGNORECASE,
        ):
            t1, t2, lid = m.group(1), m.group(2), m.group(3)
            name1 = html_lib.unescape(m.group(4)).strip()
            entries.append({"t1": t1, "t2": t2, "lid": lid, "name": name1})

        paired: List[Dict[str, str]] = []
        seen: set[str] = set()
        for i, e in enumerate(entries):
            key = f"{e['t1']}|{e['t2']}|{e['lid']}"
            if key in seen:
                continue
            seen.add(key)
            away_name = ""
            for j in range(i + 1, min(i + 4, len(entries))):
                if entries[j]["t1"] == e["t1"] and entries[j]["t2"] == e["t2"]:
                    away_name = entries[j]["name"]
                    break
            if e["name"]:
                self._team_pid_cache[_norm(e["name"])] = (e["t1"], e["lid"])
            if away_name:
                self._team_pid_cache[_norm(away_name)] = (e["t2"], e["lid"])
            paired.append(
                {
                    "t1": e["t1"],
                    "t2": e["t2"],
                    "lid": e["lid"],
                    "home": e["name"],
                    "away": away_name,
                }
            )
        self._index_cache = (now, paired)
        return paired

    def _find_pid(self, team_name: str) -> Optional[Tuple[str, str]]:
        n = _norm(team_name)
        if not n:
            return None
        if n in self._team_pid_cache:
            return self._team_pid_cache[n]
        for k, v in self._team_pid_cache.items():
            if _team_match(k, team_name):
                return v
        return None

    async def get_h2h(self, home: str, away: str) -> Dict[str, Any]:
        cache_key = f"{_norm(home)}:{_norm(away)}"
        now = time.monotonic()
        cached = self._h2h_cache.get(cache_key)
        if cached and now - cached[0] < 1800.0:
            return cached[1]

        pairs = await self._fetch_compare_index()
        pid1: Optional[str] = None
        pid2: Optional[str] = None
        event_id: Optional[str] = None

        for p in pairs:
            if _team_match(p["home"], home) and _team_match(p["away"], away):
                pid1, pid2, event_id = p["t1"], p["t2"], p["lid"]
                break
            if _team_match(p["home"], away) and _team_match(p["away"], home):
                pid1, pid2, event_id = p["t2"], p["t1"], p["lid"]
                break

        # Fallback: both teams appeared individually on livescore.jsp (different fixtures)
        if not pid1 or not pid2:
            f1 = self._find_pid(home)
            f2 = self._find_pid(away)
            if f1 and f2:
                pid1, event_id = f1
                pid2 = f2[0]

        if not pid1 or not pid2:
            return {"source": "score24", "found": False, "meetings": []}

        if self._client is None:
            await self.start()
        assert self._client is not None

        params: Dict[str, str] = {
            "partner": "score24",
            "lang": "eng",
            "tz": "1",
            "pid1": pid1,
            "pid2": pid2,
        }
        if event_id:
            params["eventId"] = event_id

        resp = await self._client.get(
            f"{SCORE24_BASE}/statistics3/head2head.jsp",
            params=params,
        )
        if resp.status_code != 200:
            return {"source": "score24", "found": False, "meetings": []}

        soup = BeautifulSoup(resp.text, "html.parser")
        meetings: List[Dict[str, Any]] = []
        seen_m: set[str] = set()

        # Primary Score24 DOM: <div class="s24m-meet">
        for row in soup.find_all("div", class_="s24m-meet"):
            date_el = row.find("div", class_="s24m-meet-date")
            home_el = row.find("div", class_="s24m-meet-home")
            score_el = row.find("div", class_="s24m-meet-score")
            away_el = row.find("div", class_="s24m-meet-away")
            if not (date_el and home_el and score_el and away_el):
                continue

            comp_el = date_el.find("small")
            comp_txt = comp_el.get_text(" ", strip=True) if comp_el else "Score24 H2H"
            date_full = date_el.get_text(" ", strip=True)
            dm = re.search(r"(\d{4}-\d{2}-\d{2})", date_full)
            date_iso = dm.group(1) if dm else date_full[:10]

            h_name = html_lib.unescape(home_el.get_text(" ", strip=True))
            a_name = html_lib.unescape(away_el.get_text(" ", strip=True))
            score_raw = html_lib.unescape(score_el.get_text(" ", strip=True))
            sm = re.search(r"(\d+)\s*[-–—:]\s*(\d+)", score_raw)
            if not sm:
                continue

            # Guard against Score24 defaulting to another pair when pid is unrecognized
            if not (
                (_team_match(h_name, home) and _team_match(a_name, away))
                or (_team_match(h_name, away) and _team_match(a_name, home))
            ):
                continue

            mk = f"{date_iso}|{sm.group(1)}-{sm.group(2)}"
            if mk in seen_m:
                continue
            seen_m.add(mk)
            meetings.append(
                {
                    "date": date_iso,
                    "home_name": h_name,
                    "away_name": a_name,
                    "home_score": int(sm.group(1)),
                    "away_score": int(sm.group(2)),
                    "competition": comp_txt or "Score24 H2H",
                }
            )

        result = {
            "source": "score24",
            "found": bool(meetings),
            "meetings": meetings,
        }
        self._h2h_cache[cache_key] = (now, result)
        return result
