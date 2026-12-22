from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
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


# Exact Flashscore.mobi header -> Canonical ScoreLive league metadata
_FLASHSCORE_MENA_LEAGUES: List[Tuple[Tuple[str, ...], str, str, str, str]] = [
    (("TUNISIA: LIGUE PROFESSIONNELLE 1", "TUNISIA: LIGUE 1"), "544", "Tunisian Ligue Professionnelle 1", "Tunisia", "tun.1"),
    (("MOROCCO: BOTOLA PRO", "MOROCCO: BOTOLA"), "530", "Botola Pro Inwi", "Morocco", "mar.1"),
    (("EGYPT: PREMIER LEAGUE", "EGYPT: NILE LEAGUE"), "519", "Egyptian Premier League", "Egypt", "egy.1"),
    (("SAUDI ARABIA: SAUDI PROFESSIONAL LEAGUE", "SAUDI ARABIA: PRO LEAGUE"), "536", "Saudi Pro League", "Saudi Arabia", "ksa.1"),
    (("SAUDI ARABIA: SUPER CUP",), "ww_3035", "Saudi Super Cup", "Saudi Arabia", "ksa.super"),
    (("ALGERIA: LIGUE 1",), "516", "Algerian Ligue 1", "Algeria", "alg.1"),
    (("IRAQ: STARS LEAGUE", "IRAQ: PREMIER LEAGUE"), "524", "Iraq Stars League", "Iraq", "irq.1"),
    (("JORDAN: PREMIER LEAGUE", "JORDAN: PRO LEAGUE"), "ss_929", "Jordan Pro League", "Jordan", "jor.1"),
    (("UNITED ARAB EMIRATES: UAE LEAGUE", "UAE: PRO LEAGUE", "UNITED ARAB EMIRATES: PRO LEAGUE"), "538", "UAE Pro League", "UAE", "uae.1"),
    (("QATAR: QSL", "QATAR: STARS LEAGUE"), "535", "Qatar Stars League", "Qatar", "qat.1"),
    (("KUWAIT: PREMIER LEAGUE",), "529", "Kuwait Premier League", "Kuwait", "kuw.1"),
    (("AFRICA: CAF CHAMPIONS LEAGUE",), "526", "CAF Champions League", "Africa", "caf.champions"),
    (("AFRICA: CAF CONFEDERATION CUP",), "caf.confed", "CAF Confederation Cup", "Africa", "caf.confed"),
    (("AFRICA: AFRICA CUP OF NATIONS",), "caf.nations", "Africa Cup of Nations", "Africa", "caf.nations"),
    (("ASIA: AFC CHAMPIONS LEAGUE ELITE", "ASIA: AFC CHAMPIONS LEAGUE"), "525", "AFC Champions League Elite", "Asia", "afc.champions"),
    (("BAHRAIN: KING'S CUP", "BAHRAIN: PREMIER LEAGUE"), "bhr.1", "Bahrain Premier League", "Bahrain", "bhr.1"),
    (("OMAN: PROFESSIONAL LEAGUE",), "omn.1", "Oman Professional League", "Oman", "omn.1"),
    (("LIBYA: PREMIER LEAGUE",), "lby.1", "Libyan Premier League", "Libya", "lby.1"),
    (("LEBANON: PREMIER LEAGUE",), "lbn.1", "Lebanese Premier League", "Lebanon", "lbn.1"),
    (("ASIA: SUPER CUP UAE / QATAR",), "asia.super", "UAE-Qatar Super Cup", "Asia", "asia.super"),
]

_EXCLUDED_FS_KEYWORDS = ("WOMEN", "U17", "U18", "U19", "U20", "U21", "U23", "YOUTH", "RESERVE", "FRIENDLY")


def _match_fs_mena_league(raw_header: str) -> Optional[Tuple[str, str, str, str]]:
    up = re.sub(r"\s+", " ", (raw_header or "").strip()).upper()
    if not up or any(k in up for k in _EXCLUDED_FS_KEYWORDS):
        return None
    for prefixes, cid, name_en, country, slug in _FLASHSCORE_MENA_LEAGUES:
        if any(up.startswith(p) for p in prefixes):
            return cid, name_en, country, slug
    return None


def _parse_fs_any_league(raw_header: str) -> Optional[Tuple[str, str, str, str, bool]]:
    """Parses any Flashscore.mobi men's senior league heading (`COUNTRY: League Name`).
    Prefers exact MENA canonical metadata when recognized, excludes women/youth/reserves."""
    hdr = re.sub(r"\s+", " ", (raw_header or "").strip())
    up = hdr.upper()
    if not up or any(k in up for k in _EXCLUDED_FS_KEYWORDS):
        return None
    mena = _match_fs_mena_league(hdr)
    if mena is not None:
        return mena[0], mena[1], mena[2], mena[3], True
    # Generic men's senior league parsing
    if ":" in hdr:
        country_raw, league_raw = [p.strip() for p in hdr.split(":", 1)]
        country = country_raw.title() if country_raw.isupper() else country_raw
        name = re.sub(r"\s*-\s*Play\s*Offs?$", "", league_raw, flags=re.I).strip()
    else:
        country = ""
        name = hdr
    slug = re.sub(r"[^a-z0-9]+", "-", f"{country}-{name}".lower()).strip("-")
    if not slug or not name:
        return None
    return f"fs_{slug}", name, country, slug, False


def parse_flashscore_arabic_html(
    html_text: str,
    *,
    target_date_utc: datetime,
    live_only: bool = False,
    include_all: bool = False,
    minute_flip_tracker: Optional[Dict[str, Tuple[int, float]]] = None,
) -> List[Dict[str, Any]]:
    """Parses ultra-fast flashscore.mobi HTML (~260-430ms, 21-116KB) into normalized
    matches with exact Europe/Prague -> UTC times, real-time minutes & red cards.
    When `include_all=True`, returns ALL men's senior leagues worldwide (Europe + Arabic + Africa)."""
    if not html_text:
        return []
    soup = BeautifulSoup(html_text, "html.parser")
    score_div = soup.find("div", id="score-data") or soup
    out: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    cur_league: Optional[Tuple[str, str, str, str, bool]] = None
    day_prefix = target_date_utc.strftime("%Y-%m-%d")

    for node in score_div.children:
        tag = getattr(node, "name", None)
        if tag == "h4":
            # Strip trailing "Standings" link text
            hdr = node.get_text(" ", strip=True)
            hdr = re.sub(r"\s*Standings\s*$", "", hdr, flags=re.I).strip()
            if include_all:
                cur_league = _parse_fs_any_league(hdr)
            else:
                m_mena = _match_fs_mena_league(hdr)
                cur_league = (*m_mena, True) if m_mena is not None else None
            continue

        if cur_league is None:
            continue

        # Each match row is: <span [class="live"]>45+'</span>Home - Away [<img class="rcard-1">] <a href="/match/ID/..." class="live|fin|sched">0-1</a><br/>
        if tag == "span":
            time_txt = node.get_text(" ", strip=True).replace("\xa0", " ").strip()
            span_cls = " ".join(node.get("class") or []).lower()

            sib = node.next_sibling
            text_parts: List[str] = []
            match_link = None
            home_rc = 0
            away_rc = 0
            side_seen = False

            while sib is not None:
                sname = getattr(sib, "name", None)
                if sname in ("br", "h4", "span"):
                    break
                if sname == "img":
                    cls = " ".join(sib.get("class") or []).lower()
                    if "rcard" in cls:
                        m_rc = re.search(r"rcard-(\d+)", cls)
                        cnt = int(m_rc.group(1)) if m_rc else 1
                        if side_seen:
                            away_rc += cnt
                        else:
                            home_rc += cnt
                elif sname == "a" and "/match/" in str(sib.get("href") or ""):
                    match_link = sib
                    break
                else:
                    s_txt = str(sib)
                    if " - " in s_txt:
                        side_seen = True
                    text_parts.append(s_txt)
                sib = sib.next_sibling

            if match_link is None:
                continue
            href = str(match_link.get("href") or "")
            m_id = re.search(r"/match/([A-Za-z0-9]+)/", href)
            if not m_id:
                continue
            fs_id = m_id.group(1)
            if fs_id in seen_ids:
                continue

            teams_raw = re.sub(r"\s+", " ", "".join(text_parts)).strip(" -\xa0")
            if " - " not in teams_raw:
                continue
            home_name, away_name = [t.strip() for t in teams_raw.split(" - ", 1)]
            if not home_name or not away_name:
                continue

            a_cls = " ".join(match_link.get("class") or []).lower()
            score_txt = match_link.get_text(" ", strip=True).replace("\xa0", " ").strip()
            t_up = time_txt.upper()

            is_live = "live" in a_cls or "live" in span_cls
            is_finished = "fin" in a_cls or t_up in ("FIN", "FT", "AET", "PEN")
            is_cancelled = t_up in ("POSTP", "CAN", "CANC", "ABD", "SUSP", "INT")
            is_ht = is_live and t_up in ("HT", "HALF TIME", "HALFTIME")
            if is_ht:
                is_live = True

            if live_only and not is_live:
                continue

            home_score = 0
            away_score = 0
            m_sc = re.search(r"(\d+)\s*[-:]\s*(\d+)", score_txt)
            if m_sc:
                home_score = int(m_sc.group(1))
                away_score = int(m_sc.group(2))

            minute_val: Any = None
            clock_secs: Optional[int] = None
            utc_time: Optional[str] = None
            if is_ht:
                minute_val = "HT"
            elif is_live:
                m_min = re.search(r"(\d+)", time_txt)
                if m_min:
                    minute_val = int(m_min.group(1))
                    if minute_flip_tracker is not None and 0 < minute_val <= 130:
                        now_ep = time.time()
                        prev = minute_flip_tracker.get(fs_id)
                        if prev is not None:
                            prev_min, flip_ep = prev
                            if prev_min < minute_val and (minute_val - prev_min) <= 2:
                                # Observed real minute flip! Stamp exact flip second
                                flip_ep = now_ep
                                minute_flip_tracker[fs_id] = (minute_val, flip_ep)
                                clock_secs = minute_val * 60
                            elif prev_min == minute_val:
                                elapsed = int(max(0, min(59, now_ep - flip_ep)))
                                clock_secs = minute_val * 60 + elapsed
                            else:
                                minute_flip_tracker[fs_id] = (minute_val, now_ep)
                        else:
                            # First sighting: record baseline minute with sentinel (-1) so we
                            # only emit exact clockSeconds once a real minute flip is observed!
                            minute_flip_tracker[fs_id] = (minute_val, -1.0)
                        if prev is not None and prev[1] < 0 and prev[0] == minute_val:
                            clock_secs = None
                # Approximate kickoff UTC for age-guard / ordering
                if isinstance(minute_val, int) and 0 < minute_val <= 130:
                    approx_kick = datetime.now(timezone.utc) - timedelta(minutes=minute_val)
                    utc_time = approx_kick.strftime("%Y-%m-%dT%H:%M:00Z")
            elif re.match(r"^\d{1,2}:\d{2}$", time_txt):
                hh, mm = time_txt.split(":")
                # flashscore.mobi outputs Europe/Prague local time (CET=UTC+1 / CEST=UTC+2);
                # convert cleanly to true UTC so kickoffs match WinWin/ESPN to the exact minute!
                try:
                    local_dt = datetime(
                        target_date_utc.year,
                        target_date_utc.month,
                        target_date_utc.day,
                        int(hh),
                        int(mm),
                        tzinfo=ZoneInfo("Europe/Prague"),
                    )
                    utc_dt = local_dt.astimezone(timezone.utc)
                    utc_time = utc_dt.strftime("%Y-%m-%dT%H:%M:00Z")
                except Exception:
                    utc_dt = datetime(
                        target_date_utc.year,
                        target_date_utc.month,
                        target_date_utc.day,
                        int(hh),
                        int(mm),
                        tzinfo=timezone.utc,
                    ) - timedelta(hours=1)
                    utc_time = utc_dt.strftime("%Y-%m-%dT%H:%M:00Z")

            if not utc_time:
                utc_time = f"{day_prefix}T12:00:00Z"

            cid, name_en, country, slug, is_ar_lg = cur_league
            seen_ids.add(fs_id)
            out.append(
                {
                    "id": f"fs_{fs_id}",
                    "flashscore_id": fs_id,
                    "source": "flashscore_mobi",
                    "league_id": cid,
                    "leagueName": name_en,
                    "country": country,
                    "leagueSlug": slug,
                    "is_arabic_league": is_ar_lg,
                    "home": {
                        "id": f"fs_t_{_norm(home_name).replace(' ', '_')}",
                        "name": home_name,
                        "shortName": home_name,
                        "score": home_score,
                        "redCards": home_rc,
                    },
                    "away": {
                        "id": f"fs_t_{_norm(away_name).replace(' ', '_')}",
                        "name": away_name,
                        "shortName": away_name,
                        "score": away_score,
                        "redCards": away_rc,
                    },
                    "status": {
                        "started": is_live or is_finished,
                        "finished": is_finished,
                        "cancelled": is_cancelled,
                        "live": is_live,
                        "utcTime": utc_time,
                        "minute": minute_val,
                        "clockSeconds": clock_secs,
                        "raw": time_txt or ("live" if is_live else ("ended" if is_finished else "sched")),
                    },
                }
            )
    return out


class FlashscoreMobiProvider:
    """Lightweight server-side fallback provider using Flashscore.mobi HTML.

    Provides verified Lineups (Copa del Rey, FA Cup, lower cups & leagues) and
    Head-to-Head meetings when primary ESPN/WinWin sources omit them.
    """

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._day_cache: Dict[int, Tuple[float, List[Dict[str, str]]]] = {}
        self._detail_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._ar_matches_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._minute_flip_ts: Dict[str, Tuple[int, float]] = {}

    async def get_arabic_matches(
        self,
        *,
        date_str: Optional[str] = None,
        live_only: bool = False,
        include_all: bool = False,
    ) -> Dict[str, Any]:
        """Ultra-fast real-time matches from flashscore.mobi (~260-430ms, zero Cloudflare block).
        Covers -6 to +6 days in clean English with exact live minutes & red cards."""
        today_utc = datetime.now(timezone.utc)
        day_offset = 0
        target_dt = today_utc
        if date_str:
            try:
                parsed = datetime.fromisoformat(date_str[:10]).date()
                day_offset = max(-6, min(6, (parsed - today_utc.date()).days))
                target_dt = datetime(parsed.year, parsed.month, parsed.day, tzinfo=timezone.utc)
            except ValueError:
                day_offset = 0

        scope = "all" if include_all else "ar"
        cache_key = f"fs_{scope}:{day_offset}:{int(live_only)}"
        ttl = 10.0 if (live_only or day_offset == 0) else 300.0
        now = time.monotonic()
        cached = self._ar_matches_cache.get(cache_key)
        if cached and (now - cached[0]) < ttl:
            return cached[1]

        if self._client is None:
            await self.start()
        assert self._client is not None

        if live_only and day_offset == 0:
            url = f"{MOBI_BASE}/?s=2"
        elif day_offset == 0:
            url = f"{MOBI_BASE}/"
        else:
            url = f"{MOBI_BASE}/?d={day_offset}"

        try:
            resp = await self._client.get(url, timeout=6.0)
            if resp.status_code != 200:
                return cached[1] if cached else {"source": "flashscore_mobi", "count": 0, "matches": []}
            if len(self._minute_flip_ts) > 1500:
                cutoff = time.time() - 14400
                self._minute_flip_ts = {
                    k: v for k, v in self._minute_flip_ts.items() if v[1] < 0 or v[1] > cutoff
                }
            matches = parse_flashscore_arabic_html(
                resp.text,
                target_date_utc=target_dt,
                live_only=live_only,
                include_all=include_all,
                minute_flip_tracker=self._minute_flip_ts,
            )
            payload = {
                "source": "flashscore_mobi",
                "scope": scope,
                "count": len(matches),
                "date": target_dt.strftime("%Y-%m-%d"),
                "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "matches": matches,
            }
            self._ar_matches_cache[cache_key] = (now, payload)
            return payload
        except Exception as exc:
            logger.warning("Flashscore %s matches fetch failed: %s", scope, exc)
            return cached[1] if cached else {"source": "flashscore_mobi", "count": 0, "matches": []}

    async def get_all_matches(
        self,
        *,
        date_str: Optional[str] = None,
        live_only: bool = False,
    ) -> Dict[str, Any]:
        return await self.get_arabic_matches(
            date_str=date_str,
            live_only=live_only,
            include_all=True,
        )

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
                # Convert Flashscore "Surname F." format into "F. Surname" so surname is always last!
                m_rev = re.match(r"^(.+?)\s+([A-Z]\.(?:\s*[A-Z]\.)?)$", clean_name)
                if m_rev:
                    clean_name = f"{m_rev.group(2)} {m_rev.group(1)}".strip()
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
                        "formation_place": 1 if (is_starter and is_gk) else ((idx + 2) if is_starter else None),
                    }
                )
            if is_starter and players:
                # Guarantee GK is ALWAYS slot 1 and re-index 1..N cleanly
                players.sort(key=lambda p: (0 if p["position"] == "GK" else 1, p["formation_place"] or 99))
                for i, p in enumerate(players):
                    p["formation_place"] = i + 1
            return players

        if len(tables) >= 6:
            # Modern Flashscore.mobi renders 6 tables:
            # [0]=Home GK, [1]=Home Outfield (10), [2]=Home Subs,
            # [3]=Away GK, [4]=Away Outfield (10), [5]=Away Subs
            home_starters = parse_table(tables[0], True) + parse_table(tables[1], True)
            home_subs = parse_table(tables[2], False)
            away_starters = parse_table(tables[3], True) + parse_table(tables[4], True)
            away_subs = parse_table(tables[5], False)
            for lst in (home_starters, away_starters):
                lst.sort(key=lambda p: (0 if p["position"] == "GK" else 1, p["formation_place"] or 99))
                for i, p in enumerate(lst):
                    p["formation_place"] = i + 1
        elif len(tables) == 4:
            # Legacy 4-table layout: check whether tables[0] is a single GK row
            t0 = parse_table(tables[0], True)
            t1 = parse_table(tables[1], True)
            t2 = parse_table(tables[2], True)
            t3 = parse_table(tables[3], True)
            if len(t0) == 1 and len(t1) >= 8 and len(t2) == 1 and len(t3) >= 8:
                home_starters = t0 + t1
                away_starters = t2 + t3
                home_subs = []
                away_subs = []
            else:
                home_starters = t0
                home_subs = parse_table(tables[1], False)
                away_starters = t2
                away_subs = parse_table(tables[3], False)
            for lst in (home_starters, away_starters):
                lst.sort(key=lambda p: (0 if p["position"] == "GK" else 1, p["formation_place"] or 99))
                for i, p in enumerate(lst):
                    p["formation_place"] = i + 1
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

    async def get_match_extra(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetches deep Flashscore.mobi match data in one unified cached bundle:
        - Deep statistics (real xG, xGOT, Big chances, Passes, Possession, Shots, Box touches)
        - Timeline events (Goals with Assists, Yellow/Red cards, Substitutions)
        - Last 5 Team Form matches for BOTH home and away teams (even minor cup clubs!)
        - Head-to-head meetings
        """
        cache_key = f"extra:{_norm(home)}:{_norm(away)}:{date_str or ''}"
        now = time.monotonic()
        cached = self._detail_cache.get(cache_key)
        if cached and now - cached[0] < 90.0:
            return cached[1]

        mid = await self.find_match_id(home, away, date_str)
        if not mid:
            return {
                "source": "flashscore",
                "found": False,
                "stats": [],
                "events": [],
                "home_form": [],
                "away_form": [],
                "h2h": [],
            }

        if self._client is None:
            await self.start()
        assert self._client is not None

        import asyncio

        r_sum, r_stats, r_h2h = await asyncio.gather(
            self._client.get(f"{MOBI_BASE}/match/{mid}/"),
            self._client.get(f"{MOBI_BASE}/match/{mid}/?t=stats"),
            self._client.get(f"{MOBI_BASE}/match/{mid}/?t=h2h"),
            return_exceptions=True,
        )

        # Detect if Flashscore lists sides reversed compared to caller
        reversed_sides = False
        fs_home_name = home
        fs_away_name = away
        if isinstance(r_sum, httpx.Response) and r_sum.status_code == 200:
            s_sum = BeautifulSoup(r_sum.text, "html.parser")
            h3 = s_sum.find("h3")
            if h3:
                h3_txt = h3.get_text(" ", strip=True)
                if " - " in h3_txt:
                    p0, p1 = h3_txt.split(" - ", 1)
                    fs_home_name, fs_away_name = p0.strip(), p1.strip()
                    if _team_match(fs_home_name, away) and _team_match(fs_away_name, home):
                        reversed_sides = True
        else:
            s_sum = None

        # 1. Deep Stats (`?t=stats`, deduplicated by label keeping first/top occurrence)
        stats: List[Dict[str, str]] = []
        if isinstance(r_stats, httpx.Response) and r_stats.status_code == 200:
            s_stats = BeautifulSoup(r_stats.text, "html.parser")
            seen_labels: set[str] = set()
            for row in s_stats.find_all("div", class_="statisticsMobi"):
                parts = [t.strip() for t in row.stripped_strings if t.strip()]
                if len(parts) < 3:
                    continue
                hv, label, av = parts[0], parts[1], parts[-1]
                lk = label.lower()
                if lk in seen_labels:
                    continue
                seen_labels.add(lk)
                if reversed_sides:
                    hv, av = av, hv
                stats.append({"label": label, "home": hv, "away": av})

        # 2. Timeline Events (`/` summary incidents: Goals + Assists, Cards, Substitutions)
        events: List[Dict[str, Any]] = []
        if s_sum is not None:
            home_tag = _norm(fs_home_name)[:3].upper()
            away_tag = _norm(fs_away_name)[:3].upper()
            for inc in s_sum.find_all("div", class_="incident"):
                time_el = inc.find("p", class_="time")
                icon_el = inc.find("p", class_="icon")
                if not time_el or not icon_el:
                    continue
                min_raw = time_el.get_text(strip=True)
                mm = re.search(r"(\d+)", min_raw)
                minute = int(mm.group(1)) if mm else 0
                icon_cls = " ".join(icon_el.get("class") or []).lower()
                if "ball" in icon_cls or "goal" in icon_cls:
                    ev_type = "goal"
                elif "y-card" in icon_cls and "yr-card" not in icon_cls:
                    ev_type = "yellow"
                elif "r-card" in icon_cls or "yr-card" in icon_cls:
                    ev_type = "red"
                elif "substitution" in icon_cls or "sub" in icon_cls:
                    ev_type = "sub"
                else:
                    continue

                # Extract raw text after time & icon
                full_txt = inc.get_text(" ", strip=True)
                body = re.sub(r"^\d+(?:\+\d+)?'\s*", "", full_txt).strip()
                tag_match = re.search(r"\[([A-Z0-9]{2,5})\]\s*$", body)
                team_code = tag_match.group(1) if tag_match else ""
                if tag_match:
                    body = body[: tag_match.start()].strip()

                # Determine side (`home` or `away`) using explicit CSS class first, then team tag
                inc_cls = " ".join(inc.get("class") or []).lower()
                side = "home"
                if any(k in inc_cls for k in ("away", "fr", "right", "p2")):
                    side = "away"
                elif any(k in inc_cls for k in ("home", "fl", "left", "p1")):
                    side = "home"
                elif team_code:
                    tc_up = team_code.upper()
                    def _tag_score(team_str: str) -> int:
                        s = unicodedata.normalize("NFKD", team_str or "")
                        s = "".join(ch for ch in s if not unicodedata.combining(ch)).upper()
                        words = re.findall(r"[A-Z]+", s)
                        joined = "".join(words)
                        cands = set()
                        if joined:
                            cands.add(joined[:3])
                        if len(words) >= 2:
                            cands.add(words[0][0] + words[1][:2])
                            cands.add(words[0][:2] + words[1][0])
                            cands.add("".join(w[0] for w in words[:3]))
                            cands.add(words[-1][:3])
                        if tc_up in cands:
                            return 10
                        # Character-in-order subsequence match score
                        pos = 0
                        for ch in tc_up:
                            idx = joined.find(ch, pos)
                            if idx < 0:
                                return 0
                            pos = idx + 1
                        return 4
                    score_h = _tag_score(fs_home_name)
                    score_a = _tag_score(fs_away_name)
                    if score_a > score_h:
                        side = "away"
                if reversed_sides:
                    side = "away" if side == "home" else "home"

                assist_or_out: Optional[str] = None
                sub_out_el = inc.find("span", class_="substitution-out")
                if sub_out_el is not None:
                    assist_or_out = sub_out_el.get_text(strip=True).strip("() ")
                    body = body.replace(sub_out_el.get_text(strip=True), "").strip()
                else:
                    pm = re.search(r"\(([^()]{2,})\)", body)
                    if pm:
                        cand = pm.group(1).strip()
                        if cand.lower() not in ("pen.", "penalty", "o.g.", "own goal"):
                            assist_or_out = cand
                        body = re.sub(r"\([^()]*\)", "", body).strip()

                player_name = re.sub(r"\s+", " ", body).strip(" ()-")
                if not player_name:
                    continue
                events.append(
                    {
                        "minute": minute,
                        "type": ev_type,
                        "side": side,
                        "player": player_name,
                        "assist": assist_or_out,
                    }
                )

        # 3. Last 5 Team Form + H2H (`?t=h2h`)
        home_form: List[Dict[str, Any]] = []
        away_form: List[Dict[str, Any]] = []
        h2h_rows: List[Dict[str, Any]] = []

        def parse_match_table(tbl: Any) -> List[Dict[str, Any]]:
            rows_out: List[Dict[str, Any]] = []
            if tbl is None:
                return rows_out
            for tr in tbl.find_all("tr"):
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
                rows_out.append(
                    {
                        "date": iso_date,
                        "home_name": t_parts[0].strip(),
                        "away_name": t_parts[1].strip(),
                        "home_score": int(sm.group(1)),
                        "away_score": int(sm.group(2)),
                    }
                )
            return rows_out

        if isinstance(r_h2h, httpx.Response) and r_h2h.status_code == 200:
            s_h2h = BeautifulSoup(r_h2h.text, "html.parser")
            for h4 in s_h2h.find_all(["h4", "h5"]):
                heading = h4.get_text(" ", strip=True)
                hlow = heading.lower()
                tbl = h4.find_next_sibling("table")
                if tbl is None:
                    continue
                parsed_rows = parse_match_table(tbl)
                if "head-to-head" in hlow:
                    h2h_rows = parsed_rows
                elif hlow.startswith("last matches:"):
                    tname = heading.split(":", 1)[1].strip()
                    if _team_match(tname, home):
                        home_form = parsed_rows
                    elif _team_match(tname, away):
                        away_form = parsed_rows

        result = {
            "source": "flashscore",
            "found": bool(stats or events or home_form or away_form or h2h_rows),
            "match_id": mid,
            "stats": stats,
            "events": events,
            "home_form": home_form,
            "away_form": away_form,
            "h2h": h2h_rows,
        }
        self._detail_cache[cache_key] = (now, result)
        return result

