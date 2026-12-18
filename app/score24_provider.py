from __future__ import annotations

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


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub(r"\b(fc|cf|sc|ac|as|cd|ud|rc|rcd|afc|ssc|de|club)\b", " ", s)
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
    """Server-side Score24.com H2H fallback provider (`ls5/livescore.jsp` + `statistics3/head2head.jsp`)."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._index_cache: Optional[Tuple[float, List[Dict[str, str]]]] = None
        self._h2h_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(14.0),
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
        import asyncio
        # Fetch today, yesterday (-1), and tomorrow (+1) so recent/upcoming fixtures are always indexed!
        resps = await asyncio.gather(
            self._client.get(f"{SCORE24_BASE}/ls5/livescore.jsp", params={"partner": "score24", "lang": "eng"}),
            self._client.get(f"{SCORE24_BASE}/ls5/livescore.jsp", params={"partner": "score24", "lang": "eng", "day": "-1"}),
            self._client.get(f"{SCORE24_BASE}/ls5/livescore.jsp", params={"partner": "score24", "lang": "eng", "day": "1"}),
            return_exceptions=True,
        )
        combined_html = "\n".join(
            r.text for r in resps if isinstance(r, httpx.Response) and r.status_code == 200
        )
        if not combined_html:
            return []
        entries: List[Dict[str, str]] = []
        # Extract openCompare('t1','t2','leagueId') inside football rows
        for m in re.finditer(
            r"openCompare\('(\d+)','(\d+)','(\d+)'\);[^\"']*\"[^>]*>([^<]+)</a>",
            combined_html,
            re.IGNORECASE,
        ):
            t1, t2, lid, name1 = m.group(1), m.group(2), m.group(3), m.group(4).strip()
            entries.append({"t1": t1, "t2": t2, "lid": lid, "name": name1})
        # Pair consecutive entries with the same (t1, t2, lid)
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

    async def get_h2h(self, home: str, away: str) -> Dict[str, Any]:
        cache_key = f"{_norm(home)}:{_norm(away)}"
        now = time.monotonic()
        cached = self._h2h_cache.get(cache_key)
        if cached and now - cached[0] < 1800.0:
            return cached[1]

        pairs = await self._fetch_compare_index()
        match_pair = None
        for p in pairs:
            if (
                _team_match(p["home"], home) and _team_match(p["away"], away)
            ) or (
                _team_match(p["home"], away) and _team_match(p["away"], home)
            ):
                match_pair = p
                break
        if match_pair is None:
            return {"source": "score24", "found": False, "meetings": []}

        if self._client is None:
            await self.start()
        assert self._client is not None
        resp = await self._client.get(
            f"{SCORE24_BASE}/statistics3/head2head.jsp",
            params={
                "partner": "score24",
                "lang": "eng",
                "eventId": match_pair["lid"],
                "team1Id": match_pair["t1"],
                "team2Id": match_pair["t2"],
            },
        )
        if resp.status_code != 200:
            return {"source": "score24", "found": False, "meetings": []}

        soup = BeautifulSoup(resp.text, "html.parser")
        meetings: List[Dict[str, Any]] = []
        for tr in soup.find_all("tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(cells) < 4:
                continue
            date_cell = next((c for c in cells if re.search(r"\d{2}[./-]\d{2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2}", c)), None)
            score_cell = next((c for c in cells if re.fullmatch(r"\d+\s*[-:]\s*\d+", c)), None)
            if not date_cell or not score_cell:
                continue
            sm = re.search(r"(\d+)\s*[-:]\s*(\d+)", score_cell)
            if not sm:
                continue
            team_cells = [
                c
                for c in cells
                if c not in (date_cell, score_cell)
                and len(c) >= 3
                and not re.fullmatch(r"[\d\s\-:./]+", c)
            ]
            if len(team_cells) < 2:
                continue
            h_name, a_name = team_cells[0], team_cells[1]
            if not (
                (_team_match(h_name, home) and _team_match(a_name, away))
                or (_team_match(h_name, away) and _team_match(a_name, home))
            ):
                continue
            meetings.append(
                {
                    "date": date_cell,
                    "home_name": h_name,
                    "away_name": a_name,
                    "home_score": int(sm.group(1)),
                    "away_score": int(sm.group(2)),
                    "competition": "Score24 H2H",
                }
            )

        result = {
            "source": "score24",
            "found": bool(meetings),
            "meetings": meetings,
        }
        self._h2h_cache[cache_key] = (now, result)
        return result
