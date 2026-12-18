from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html as html_lib
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

from bs4 import BeautifulSoup
import httpx

from app.canonical import canonical_team_key, normalize_multilang_name

logger = logging.getLogger("scorelive.filgoal")

FILGOAL_BASE = "https://www.filgoal.com"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ar,en;q=0.9",
}

_NON_FOOTBALL_MARKERS = (
    "كرة-طائرة",
    "كرة-سلة",
    "كرة-يد",
    "كرة-الطائرة",
    "كرة-السلة",
    "كرة-اليد",
    "تنس",
    "اسكواش",
    "volleyball",
    "basketball",
    "handball",
)

_ARABIC_MONTHS: Dict[str, int] = {
    "يناير": 1,
    "كانون الثاني": 1,
    "فبراير": 2,
    "شباط": 2,
    "مارس": 3,
    "آذار": 3,
    "اذار": 3,
    "أبريل": 4,
    "ابريل": 4,
    "نيسان": 4,
    "مايو": 5,
    "أيار": 5,
    "ايار": 5,
    "يونيو": 6,
    "حزيران": 6,
    "يوليو": 7,
    "تموز": 7,
    "أغسطس": 8,
    "اغسطس": 8,
    "آب": 8,
    "اب": 8,
    "سبتمبر": 9,
    "أيلول": 9,
    "ايلول": 9,
    "أكتوبر": 10,
    "اكتوبر": 10,
    "تشرين الأول": 10,
    "تشرين الاول": 10,
    "نوفمبر": 11,
    "تشرين الثاني": 11,
    "ديسمبر": 12,
    "كانون الأول": 12,
    "كانون الاول": 12,
}

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def parse_filgoal_arabic_date(raw: str) -> str:
    """Converts FilGoal Arabic dates like '03 مارس 2012' or '18 يناير 2026' to ISO 'YYYY-MM-DD'."""
    s = html_lib.unescape(raw or "").translate(_ARABIC_DIGITS).strip()
    if not s:
        return ""
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        return m_iso.group(0)
    m_dmy = re.search(r"(\d{1,2})\s+([^\d]+?)\s+(\d{4})", s)
    if m_dmy:
        day = int(m_dmy.group(1))
        month_raw = re.sub(r"\s+", " ", m_dmy.group(2)).strip()
        year = int(m_dmy.group(3))
        month = _ARABIC_MONTHS.get(month_raw)
        if month is None:
            for k, v in _ARABIC_MONTHS.items():
                if k in month_raw:
                    month = v
                    break
        if month and 1 <= day <= 31 and 1950 <= year <= 2100:
            return f"{year:04d}-{month:02d}-{day:02d}"
    m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    if m_yr:
        return f"{m_yr.group(1)}-01-01"
    return ""


def _team_matches(a: str, b: str) -> bool:
    """Matches Arabic, French, and English club names via canonical_team_key + safe token fallback."""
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
    # Also handle short Arabic prefixes like "ال"
    na_no_al = re.sub(r"\bال", "", na).strip()
    nb_no_al = re.sub(r"\bال", "", nb).strip()
    if na_no_al and nb_no_al and na_no_al == nb_no_al:
        return True
    if len(ka) >= 4 and len(kb) >= 4 and (ka in kb or kb in ka):
        return True
    return False


def _is_football_href(href: str) -> bool:
    decoded = unquote(href or "").lower()
    return not any(marker in decoded for marker in _NON_FOOTBALL_MARKERS)


def _encode_filgoal_url(href: str) -> str:
    if href.startswith("http://") or href.startswith("https://"):
        parts = href.split("://", 1)
        host_and_path = parts[1].split("/", 1)
        path = "/" + host_and_path[1] if len(host_and_path) > 1 else "/"
        return f"{parts[0]}://{host_and_path[0]}{quote(unquote(path), safe='/?=&:%')}"
    path = href if href.startswith("/") else f"/{href}"
    return f"{FILGOAL_BASE}{quote(unquote(path), safe='/?=&:%')}"


def parse_filgoal_schedule_html(html: str) -> List[Dict[str, str]]:
    """Extracts football match links `(id, href, home, away)` from FilGoal `/matches` HTML."""
    soup = BeautifulSoup(html or "", "html.parser")
    results: List[Dict[str, str]] = []
    seen_ids: set[str] = set()

    for card in soup.find_all("div", class_="c-i-next"):
        anchor = card.find_parent("a")
        href = str(anchor.get("href") or "") if anchor else ""
        m = re.search(r"/matches/(\d+)/", href)
        if not m:
            continue
        mid = m.group(1)
        if mid in seen_ids or not _is_football_href(href):
            continue
        f_div = card.find("div", class_="f")
        s_div = card.find("div", class_="s")
        f_name = f_div.find("strong").get_text(" ", strip=True) if f_div and f_div.find("strong") else ""
        s_name = s_div.find("strong").get_text(" ", strip=True) if s_div and s_div.find("strong") else ""
        if not f_name or not s_name:
            continue
        seen_ids.add(mid)
        results.append(
            {
                "id": mid,
                "href": href,
                "home": html_lib.unescape(f_name),
                "away": html_lib.unescape(s_name),
            }
        )
    return results


def parse_filgoal_match_h2h_html(
    html: str,
    requested_home: str,
    requested_away: str,
) -> List[Dict[str, Any]]:
    """Parses both `اللقاءات السابقة بين الفريقين` and `أبرز مواجهات الفريقين` blocks
    into normalized H2H meetings with caller-aligned team names for accurate W/D/L counts."""
    soup = BeautifulSoup(html or "", "html.parser")
    meetings: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    seen_match_ids: set[str] = set()

    def _align_name(raw_name: str) -> str:
        if _team_matches(raw_name, requested_home):
            return requested_home
        if _team_matches(raw_name, requested_away):
            return requested_away
        return raw_name

    def _valid_pair(h_raw: str, a_raw: str) -> bool:
        return (
            (_team_matches(h_raw, requested_home) and _team_matches(a_raw, requested_away))
            or (_team_matches(h_raw, requested_away) and _team_matches(a_raw, requested_home))
        )

    # 1. Primary block: "اللقاءات السابقة بين الفريقين" (includes exact date + competition + score)
    for block in soup.find_all("div", class_="mc-block"):
        heading = block.find(["h1", "h2", "p"])
        heading_txt = heading.get_text(" ", strip=True) if heading else ""
        if "اللقاءات السابقة" not in heading_txt:
            continue
        for card in block.find_all("div", class_="c-i-next"):
            anchor = card.find_parent("a")
            href = str(anchor.get("href") or "") if anchor else ""
            id_m = re.search(r"/matches/(?:details/)?(\d+)", href)
            fg_id = id_m.group(1) if id_m else ""

            f_div = card.find("div", class_="f")
            m_div = card.find("div", class_="m")
            s_div = card.find("div", class_="s")
            if not (f_div and m_div and s_div):
                continue

            h_strong = f_div.find("strong")
            h_score_el = f_div.find("b")
            a_strong = s_div.find("strong")
            a_score_el = s_div.find("b")
            if not (h_strong and h_score_el and a_strong and a_score_el):
                continue

            h_raw = html_lib.unescape(h_strong.get_text(" ", strip=True))
            a_raw = html_lib.unescape(a_strong.get_text(" ", strip=True))
            hs_txt = h_score_el.get_text(strip=True).translate(_ARABIC_DIGITS)
            as_txt = a_score_el.get_text(strip=True).translate(_ARABIC_DIGITS)
            if not (hs_txt.isdigit() and as_txt.isdigit()):
                continue
            if not _valid_pair(h_raw, a_raw):
                continue

            comp_el = m_div.find("h2")
            date_el = m_div.find("h3")
            comp_txt = html_lib.unescape(comp_el.get_text(" ", strip=True)) if comp_el else "FilGoal H2H"
            date_iso = parse_filgoal_arabic_date(date_el.get_text(" ", strip=True) if date_el else comp_txt)

            hs, as_ = int(hs_txt), int(as_txt)
            mk = f"{date_iso}|{hs}-{as_}|{_align_name(h_raw)}"
            if (fg_id and fg_id in seen_match_ids) or mk in seen_keys:
                continue
            if fg_id:
                seen_match_ids.add(fg_id)
            seen_keys.add(mk)
            meetings.append(
                {
                    "date": date_iso,
                    "home_name": _align_name(h_raw),
                    "away_name": _align_name(a_raw),
                    "home_score": hs,
                    "away_score": as_,
                    "competition": comp_txt or "FilGoal H2H",
                }
            )

    # 2. Secondary block: "أبرز مواجهات الفريقين" (adds notable historical meetings not in block 1)
    for card in soup.find_all("div", class_="c-i-hightest"):
        anchor = card.find("a")
        href = str(anchor.get("href") or "") if anchor else ""
        id_m = re.search(r"/matches/(?:details/)?(\d+)", href)
        fg_id = id_m.group(1) if id_m else ""
        if fg_id and fg_id in seen_match_ids:
            continue

        f_div = card.find("div", class_="f")
        m_div = card.find("div", class_="m")
        s_div = card.find("div", class_="s")
        if not (f_div and m_div and s_div):
            continue

        h_strong = f_div.find("strong")
        a_strong = s_div.find("strong")
        b_tags = m_div.find_all("b")
        if not (h_strong and a_strong and len(b_tags) >= 2):
            continue

        h_raw = html_lib.unescape(h_strong.get_text(" ", strip=True))
        a_raw = html_lib.unescape(a_strong.get_text(" ", strip=True))
        hs_txt = b_tags[0].get_text(strip=True).translate(_ARABIC_DIGITS)
        as_txt = b_tags[1].get_text(strip=True).translate(_ARABIC_DIGITS)
        if not (hs_txt.isdigit() and as_txt.isdigit()):
            continue
        if not _valid_pair(h_raw, a_raw):
            continue

        comp_el = m_div.find("h2")
        comp_txt = html_lib.unescape(comp_el.get_text(" ", strip=True)) if comp_el else "FilGoal H2H"
        date_iso = parse_filgoal_arabic_date(comp_txt)
        hs, as_ = int(hs_txt), int(as_txt)
        aligned_h = _align_name(h_raw)

        # Skip if same score & team pair already exists with a real date
        if any(
            m["home_name"] == aligned_h and m["home_score"] == hs and m["away_score"] == as_
            and (not date_iso or str(m["date"]).startswith(date_iso[:4]))
            for m in meetings
        ):
            continue

        mk = f"{date_iso}|{hs}-{as_}|{aligned_h}"
        if mk in seen_keys:
            continue
        if fg_id:
            seen_match_ids.add(fg_id)
        seen_keys.add(mk)
        meetings.append(
            {
                "date": date_iso,
                "home_name": aligned_h,
                "away_name": _align_name(a_raw),
                "home_score": hs,
                "away_score": as_,
                "competition": comp_txt or "FilGoal H2H",
            }
        )

    meetings.sort(key=lambda x: str(x.get("date") or ""), reverse=True)
    return meetings


class FilGoalH2HProvider:
    """Server-side FilGoal.com H2H provider (open standard HTTP, no anti-bot bypass)
    specializing in Arabic & African competitions (CAF Champions League, Egyptian, Saudi,
    Tunisian, Moroccan, Emirati, Qatari leagues & Arab national teams)."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._schedule_cache: Dict[str, Tuple[float, List[Dict[str, str]]]] = {}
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

    async def _fetch_schedule_for_date(self, date_iso: str) -> List[Dict[str, str]]:
        now = time.monotonic()
        cached = self._schedule_cache.get(date_iso)
        if cached and now - cached[0] < 600.0:
            return cached[1]
        if self._client is None:
            await self.start()
        assert self._client is not None
        try:
            resp = await self._client.get(
                f"{FILGOAL_BASE}/matches/",
                params={"date": date_iso},
            )
            if resp.status_code != 200:
                return []
            items = parse_filgoal_schedule_html(resp.text)
            self._schedule_cache[date_iso] = (now, items)
            return items
        except Exception as exc:
            logger.debug("FilGoal schedule fetch failed for %s: %s", date_iso, exc)
            return []

    def _candidate_dates(self, date_str: Optional[str]) -> List[str]:
        base_dt: Optional[datetime] = None
        if date_str:
            m = re.search(r"(\d{4})-(\d{2})-(\d{2})", date_str)
            if m:
                try:
                    base_dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
                except ValueError:
                    base_dt = None
        if base_dt is None:
            # Cairo UTC+2 aligns with FilGoal's matchday calendar
            base_dt = datetime.now(timezone.utc) + timedelta(hours=2)
        return [
            base_dt.strftime("%Y-%m-%d"),
            (base_dt - timedelta(days=1)).strftime("%Y-%m-%d"),
            (base_dt + timedelta(days=1)).strftime("%Y-%m-%d"),
        ]

    async def get_h2h(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        cache_key = f"{canonical_team_key(home)}:{canonical_team_key(away)}:{(date_str or '')[:10]}"
        now = time.monotonic()
        cached = self._h2h_cache.get(cache_key)
        if cached and now - cached[0] < 1800.0:
            return cached[1]

        matched_href: Optional[str] = None
        for d_iso in self._candidate_dates(date_str):
            matches = await self._fetch_schedule_for_date(d_iso)
            for item in matches:
                h_fg, a_fg = item["home"], item["away"]
                if (_team_matches(h_fg, home) and _team_matches(a_fg, away)) or (
                    _team_matches(h_fg, away) and _team_matches(a_fg, home)
                ):
                    matched_href = item["href"]
                    break
            if matched_href:
                break

        if not matched_href:
            empty = {"source": "filgoal", "found": False, "meetings": []}
            self._h2h_cache[cache_key] = (now, empty)
            return empty

        if self._client is None:
            await self.start()
        assert self._client is not None

        try:
            url = _encode_filgoal_url(matched_href)
            resp = await self._client.get(url)
            if resp.status_code != 200:
                return {"source": "filgoal", "found": False, "meetings": []}
            meetings = parse_filgoal_match_h2h_html(resp.text, home, away)
            result = {
                "source": "filgoal",
                "found": bool(meetings),
                "meetings": meetings,
            }
            self._h2h_cache[cache_key] = (now, result)
            return result
        except Exception as exc:
            logger.warning("FilGoal match H2H fetch failed (%s): %s", matched_href, exc)
            return {"source": "filgoal", "found": False, "meetings": []}
