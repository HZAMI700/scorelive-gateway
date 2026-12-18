from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
import httpx

logger = logging.getLogger("scorelive.flashscore")

MOBI_BASE = "https://www.flashscore.mobi"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub(r"\b(fc|cf|sc|ac|as|cd|ud|rc|rcd|afc|ssc|de|del|club|real|atletico|sporting)\b", " ", s)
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


class FlashscoreMobiProvider:
    """Lightweight server-side fallback provider using Flashscore.mobi HTML.

    Provides verified Lineups (Copa del Rey, FA Cup, lower cups & leagues) and
    Head-to-Head meetings when primary ESPN/WinWin sources omit them.
    """

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._day_cache: Dict[int, Tuple[float, List[Dict[str, str]]]] = {}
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

    async def _fetch_day_index(self, day_offset: int) -> List[Dict[str, str]]:
        now = time.monotonic()
        cached = self._day_cache.get(day_offset)
        if cached and now - cached[0] < 180.0:
            return cached[1]
        if self._client is None:
            await self.start()
        assert self._client is not None
        url = f"{MOBI_BASE}/" if day_offset == 0 else f"{MOBI_BASE}/?d={day_offset}"
        resp = await self._client.get(url)
        if resp.status_code != 200:
            return []
        entries: List[Dict[str, str]] = []
        # Match lines in flashscore.mobi look like:
        # <span>20:00</span>Home Team - Away Team <a href="/match/xU20ETSP/..." ...>1:3</a>
        soup = BeautifulSoup(resp.text, "html.parser")
        score_div = soup.find("div", id="score-data") or soup
        for a in score_div.find_all("a", href=True):
            href = str(a["href"])
            m = re.search(r"/match/([A-Za-z0-9]+)/", href)
            if not m:
                continue
            mid = m.group(1)
            prev_text = ""
            sib = a.previous_sibling
            while sib is not None:
                if getattr(sib, "name", None) in ("br", "h4", "span"):
                    if getattr(sib, "name", None) == "span":
                        break
                    break
                prev_text = str(sib) + prev_text
                sib = sib.previous_sibling
            clean = re.sub(r"\s+", " ", prev_text).strip(" -:\u00a0")
            if " - " not in clean:
                continue
            parts = clean.split(" - ", 1)
            entries.append(
                {
                    "id": mid,
                    "home": parts[0].strip(),
                    "away": parts[1].strip(),
                }
            )
        self._day_cache[day_offset] = (now, entries)
        return entries

    async def find_match_id(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Optional[str]:
        offsets = [0, -1, 1]
        if date_str:
            try:
                dt = datetime.fromisoformat(date_str[:10]).date()
                today = datetime.now(timezone.utc).date()
                delta = (dt - today).days
                if -5 <= delta <= 5:
                    offsets = [delta] + [o for o in [0, -1, 1] if o != delta]
            except Exception:
                pass

        for off in offsets:
            try:
                rows = await self._fetch_day_index(off)
            except Exception:
                continue
            for row in rows:
                if (
                    _team_match(row["home"], home) and _team_match(row["away"], away)
                ) or (
                    _team_match(row["home"], away) and _team_match(row["away"], home)
                ):
                    return row["id"]
        return None

    async def get_lineups(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        cache_key = f"lu:{_norm(home)}:{_norm(away)}:{date_str or ''}"
        now = time.monotonic()
        cached = self._detail_cache.get(cache_key)
        if cached and now - cached[0] < 120.0:
            return cached[1]

        mid = await self.find_match_id(home, away, date_str)
        if not mid:
            return {"source": "flashscore", "found": False, "home": {"starters": [], "subs": []}, "away": {"starters": [], "subs": []}}

        if self._client is None:
            await self.start()
        assert self._client is not None
        resp = await self._client.get(f"{MOBI_BASE}/match/{mid}/?t=lineups")
        if resp.status_code != 200:
            return {"source": "flashscore", "found": False, "home": {"starters": [], "subs": []}, "away": {"starters": [], "subs": []}}

        soup = BeautifulSoup(resp.text, "html.parser")
        tables = soup.find_all("table", class_="lineup")
        # Flashscore.mobi renders 4 lineup tables in order when full:
        # [0]=Home Starters, [1]=Away Starters, [2]=Home Subs, [3]=Away Subs
        # (or 2 tables if only starters are listed).
        def parse_table(tbl: Any, is_starter: bool) -> List[Dict[str, Any]]:
            players: List[Dict[str, Any]] = []
            if tbl is None:
                return players
            for idx, tr in enumerate(tbl.find_all("tr")):
                tds = tr.find_all("td")
                if len(tds) < 2:
                    continue
                num_raw = tds[0].get_text(strip=True)
                num = int(re.sub(r"\D", "", num_raw)) if re.search(r"\d", num_raw) else 0
                raw_name = tds[1].get_text(" ", strip=True)
                is_gk = "(G)" in raw_name
                is_cap = "(C)" in raw_name
                clean_name = re.sub(r"\s*\([GC]\)\s*", "", raw_name).strip()
                if not clean_name:
                    continue
                pos = "GK" if is_gk else ("MID" if is_starter else "SUB")
                players.append(
                    {
                        "id": f"fs_{mid}_{idx}_{num}",
                        "name": clean_name,
                        "number": num,
                        "position": pos,
                        "is_captain": is_cap,
                        "formation_place": (idx + 1) if is_starter else None,
                    }
                )
            return players

        if len(tables) >= 4:
            home_starters = parse_table(tables[0], True)
            home_subs = parse_table(tables[1], False)
            away_starters = parse_table(tables[2], True)
            away_subs = parse_table(tables[3], False)
        else:
            home_starters = parse_table(tables[0] if len(tables) > 0 else None, True)
            away_starters = parse_table(tables[1] if len(tables) > 1 else None, True)
            home_subs = []
            away_subs = []

        # Check if Flashscore reversed home/away compared to caller
        h3 = soup.find("h3")
        if h3:
            h3_txt = h3.get_text(" ", strip=True)
            if " - " in h3_txt:
                fs_home, fs_away = h3_txt.split(" - ", 1)
                if _team_match(fs_home, away) and _team_match(fs_away, home):
                    home_starters, away_starters = away_starters, home_starters
                    home_subs, away_subs = away_subs, home_subs

        result = {
            "source": "flashscore",
            "found": bool(home_starters or away_starters),
            "match_id": mid,
            "home": {"starters": home_starters, "subs": home_subs},
            "away": {"starters": away_starters, "subs": away_subs},
        }
        self._detail_cache[cache_key] = (now, result)
        return result

    async def get_h2h(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        cache_key = f"h2h:{_norm(home)}:{_norm(away)}"
        now = time.monotonic()
        cached = self._detail_cache.get(cache_key)
        if cached and now - cached[0] < 1800.0:
            return cached[1]

        mid = await self.find_match_id(home, away, date_str)
        if not mid:
            return {"source": "flashscore", "found": False, "meetings": []}

        if self._client is None:
            await self.start()
        assert self._client is not None
        resp = await self._client.get(f"{MOBI_BASE}/match/{mid}/?t=h2h")
        if resp.status_code != 200:
            return {"source": "flashscore", "found": False, "meetings": []}

        soup = BeautifulSoup(resp.text, "html.parser")
        meetings: List[Dict[str, Any]] = []
        # Find the Head-to-head heading and its immediately following <table class="h2h">
        target_table = None
        for h4 in soup.find_all(["h4", "h5"]):
            if "head-to-head" in h4.get_text(" ", strip=True).lower():
                sib = h4.find_next_sibling("table")
                if sib:
                    target_table = sib
                    break
        if target_table is None:
            h2h_tables = soup.find_all("table", class_="h2h")
            if h2h_tables:
                target_table = h2h_tables[-1]

        if target_table is not None:
            for tr in target_table.find_all("tr"):
                spans = tr.find_all("span")
                score_el = tr.find("b") or tr.find("a")
                if len(spans) < 2 or score_el is None:
                    continue
                raw_date = spans[0].get_text(strip=True)
                teams_txt = spans[1].get_text(" ", strip=True)
                score_txt = score_el.get_text(strip=True)
                sm = re.search(r"(\d+)\s*[-:]\s*(\d+)", score_txt)
                if not sm or " - " not in teams_txt:
                    continue
                t_parts = teams_txt.split(" - ", 1)
                iso_date = raw_date
                dm = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", raw_date)
                if dm:
                    iso_date = f"{dm.group(3)}-{dm.group(2)}-{dm.group(1)}"
                meetings.append(
                    {
                        "date": iso_date,
                        "home_name": t_parts[0].strip(),
                        "away_name": t_parts[1].strip(),
                        "home_score": int(sm.group(1)),
                        "away_score": int(sm.group(2)),
                        "competition": "Head-to-Head",
                    }
                )

        result = {
            "source": "flashscore",
            "found": bool(meetings),
            "match_id": mid,
            "meetings": meetings,
        }
        self._detail_cache[cache_key] = (now, result)
        return result
