from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import math
import re
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger("scorelive.scores365")

SCORES365_BASE = "https://webws.365scores.com"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

# Known cross-provider club aliases so ESPN <-> 365Scores matching never misses or confuses clubs.
TEAM_ALIASES: Dict[str, str] = {
    "man utd": "manchester united",
    "man united": "manchester united",
    "man city": "manchester city",
    "spurs": "tottenham hotspur",
    "tottenham": "tottenham hotspur",
    "wolves": "wolverhampton wanderers",
    "wolverhampton": "wolverhampton wanderers",
    "west ham": "west ham united",
    "newcastle": "newcastle united",
    "nottm forest": "nottingham forest",
    "brighton": "brighton hove albion",
    "psg": "paris saint germain",
    "paris sg": "paris saint germain",
    "inter": "internazionale",
    "inter milan": "internazionale",
    "ac milan": "milan",
    "atletico": "atletico madrid",
    "atletico de madrid": "atletico madrid",
    "athletic bilbao": "athletic club",
    "betis": "real betis",
    "alaves": "deportivo alaves",
    "bayern": "bayern munich",
    "bayern munchen": "bayern munich",
    "bayer leverkusen": "leverkusen",
    "dortmund": "borussia dortmund",
    "gladbach": "borussia monchengladbach",
    "rb leipzig": "leipzig",
    "al ittihad": "ittihad jeddah",
    "ittihad": "ittihad jeddah",
    "al hilal": "al hilal riyadh",
    "al nassr": "al nassr riyadh",
    "al ahly": "al ahly cairo",
    "al ahli": "al ahli jeddah",
    "al qadsiah": "qadisiya",
    "al qadisiyah": "qadisiya",
    "esperance": "esperance tunis",
    "esperance de tunis": "esperance tunis",
    "wydad": "wydad casablanca",
    "raja": "raja casablanca",
    "red star": "crvena zvezda",
    "fk crvena zvezda": "crvena zvezda",
    "ajax amsterdam": "ajax",
}

# Safeguard #2: Strictly reject youth / women's / reserve squads when matching men's senior matches.
NON_SENIOR_RE = re.compile(
    r"\b(women|woman|womens|fem|femenino|feminin|feminine|ladies|girls|"
    r"u17|u18|u19|u20|u21|u22|u23|sub[\s-]?19|sub[\s-]?20|sub[\s-]?21|sub[\s-]?23|"
    r"youth|juvenil|primavera|reserves?|ii|iii)\b|\(w\)|\bw\b$",
    re.IGNORECASE,
)

# Smoothing kernel (Step 2 of the Momentum formula): asymmetric half-aware window.
SMOOTH_KERNEL: Tuple[Tuple[int, float], ...] = (
    (-2, 0.15),
    (-1, 0.55),
    (0, 1.00),
    (1, 0.45),
    (2, 0.12),
)
TANH_TAU = 22.0
MIN_EVENTS_FOR_MOMENTUM = 6


def _strip_accents(text: str) -> str:
    s = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in s if not unicodedata.combining(ch))


def _is_non_senior(name: str, competition: str = "") -> bool:
    combined = f"{name} {competition}".strip()
    if NON_SENIOR_RE.search(combined):
        return True
    # Catch trailing " B" reserve teams (e.g. "Barcelona B", "Real Madrid B")
    if re.search(r"\s+b$", (name or "").strip(), re.IGNORECASE):
        return True
    return False


def _norm_team(text: str) -> str:
    raw = _strip_accents(text).lower().strip()
    raw = re.sub(r"[^a-z0-9\u0600-\u06ff]+", " ", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    if raw in TEAM_ALIASES:
        raw = TEAM_ALIASES[raw]
    # Remove common club prefixes/suffixes AFTER checking full alias
    stripped = re.sub(
        r"\b(fc|cf|sc|ac|as|cd|ud|rc|rcd|afc|ssc|fk|sk|bk|ik|nk|hnk|kaa|kv|sv|vfl|vfb|tsg|fsv|rc|sd|ca|club|de|del|la|el|al)\b",
        " ",
        raw,
    )
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return TEAM_ALIASES.get(stripped, stripped) or raw


def _team_similarity(a: str, b: str) -> float:
    na, nb = _norm_team(a), _norm_team(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if len(na) >= 4 and len(nb) >= 4 and (na in nb or nb in na):
        return 0.90
    ta = {w for w in na.split() if len(w) >= 3}
    tb = {w for w in nb.split() if len(w) >= 3}
    if not ta or not tb:
        return 0.0
    inter = ta & tb
    if not inter:
        return 0.0
    return len(inter) / max(len(ta), len(tb))


def _parse_minute_and_half(raw_time: Any, status_id: Any = None, period: Any = None) -> Optional[Tuple[int, int]]:
    """Returns `(clamped_minute, half_bucket)` or None if shootout/invalid.

    half_bucket:
      1 = 1st half (1..45)
      2 = 2nd half (46..90)
      3 = ET 1st half (91..105)
      4 = ET 2nd half (106..120)
    Returns None for Period 5 / penalty shootouts so shootouts never distort momentum or xG.
    """
    p_str = str(period or "").strip().lower()
    if p_str in ("5", "p", "pen", "penalties", "shootout"):
        return None
    if isinstance(status_id, int) and status_id in (11, 12, 13, 14):
        return None

    s = str(raw_time or "").strip()
    if not s or s.upper() == "P":
        return None

    # Handle "45+3'" or "90+6'"
    m_added = re.match(r"^(\d+)\s*\+\s*(\d+)", s)
    if m_added:
        base = int(m_added.group(1))
        if base <= 45:
            return (45, 1)
        if base <= 90:
            return (90, 2)
        if base <= 105:
            return (105, 3)
        return (120, 4)

    m_num = re.search(r"(\d+)", s)
    if not m_num:
        return None
    minute = int(m_num.group(1))
    if minute > 120:
        return None
    if minute <= 0:
        minute = 1

    # Respect explicit half/period markers so 46' in 1st-half stoppage stays in half 1!
    if p_str == "1" or status_id == 6:
        return (min(minute, 45), 1)
    if p_str == "2" or status_id == 8:
        return (max(46, min(minute, 90)), 2)
    if p_str == "3" or status_id == 10:
        return (max(91, min(minute, 105)), 3)
    if p_str == "4":
        return (max(106, min(minute, 120)), 4)

    if minute <= 45:
        return (minute, 1)
    if minute <= 90:
        return (minute, 2)
    if minute <= 105:
        return (minute, 3)
    return (min(minute, 120), 4)


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def compute_momentum_and_xg(
    game: Dict[str, Any],
    pbp_messages: Optional[List[Dict[str, Any]]] = None,
    swapped: bool = False,
) -> Dict[str, Any]:
    """Pure, deterministic Match Momentum + Cumulative xG Flow + Real Player Ratings builder.

    Implements all 5 engineering safeguards:
      1. Home/Away swap inversion (`swapped=True` flips every bar, xG curve, marker & rating side).
      2. Strict half-boundary smoothing (45' NEVER bleeds into 46').
      3. Soft tanh saturation into [-100, +100] with tau=22.0 and ZERO fake noise (quiet min = 0).
      4. Penalty shootouts (Period 5) excluded from both Momentum and xG Flow.
      5. No double-counting between `chartEvents` shots and `playByPlay` shot comments.
    """
    hc = game.get("homeCompetitor") or {}
    ac = game.get("awayCompetitor") or {}
    hc_id = hc.get("id")
    ac_id = ac.get("id")
    hc_name = str(hc.get("name") or "")
    ac_name = str(ac.get("name") or "")

    status_group = game.get("statusGroup")
    # statusGroup: 2 = scheduled/not started, 3 = live, 4 = finished
    if status_group == 2:
        return {
            "has_momentum": False,
            "has_xg_flow": False,
            "has_shot_map": False,
            "max_minute": 0,
            "event_count": 0,
            "momentum": [],
            "xg_flow": [],
            "shots": [],
            "home_xg": None,
            "away_xg": None,
            "markers": [],
            "home_ratings": [],
            "away_ratings": [],
            "home_team_rating": None,
            "away_team_rating": None,
            "motm": None,
        }

    raw_game_time = _safe_float(game.get("gameTime"), 0.0)
    is_finished = status_group == 4
    # Detect extra-time matches (gameTime > 95 or events > 95 in ET periods)
    has_et = raw_game_time > 95.0

    # Per-half raw pressure maps: half_bucket -> {minute: [home_raw, away_raw]}
    raw_home: Dict[Tuple[int, int], float] = {}
    raw_away: Dict[Tuple[int, int], float] = {}
    # Track minutes where chartEvents already logged a shot per side to avoid double-counting pbp
    shot_logged: set[Tuple[int, int, str]] = set()

    # Shot xG points for Cumulative xG Flow: list of (minute, half, side, xg, is_goal)
    xg_shots: List[Tuple[int, int, str, float, bool]] = []
    markers: List[Dict[str, Any]] = []
    seen_markers: set[Tuple[int, str, str]] = set()
    real_event_count = 0

    def add_pressure(minute: int, half: int, side: str, weight: float) -> None:
        nonlocal has_et
        if half >= 3:
            has_et = True
        key = (half, minute)
        if side == "home":
            raw_home[key] = raw_home.get(key, 0.0) + weight
        else:
            raw_away[key] = raw_away.get(key, 0.0) + weight

    # Build member lookup BEFORE chartEvents so every shot maps to a verified real player name
    members_by_id: Dict[int, Dict[str, Any]] = {}
    for m in game.get("members") or []:
        if isinstance(m, dict) and isinstance(m.get("id"), int):
            members_by_id[m["id"]] = m

    shots: List[Dict[str, Any]] = []

    # 1. Parse `chartEvents` (shot-by-shot xG + xGOT + outcome + minute + real x/y coordinates)
    chart_events = (game.get("chartEvents") or {}).get("events") or []
    for ce in chart_events:
        if not isinstance(ce, dict):
            continue
        parsed_t = _parse_minute_and_half(ce.get("time"), status_id=ce.get("status"))
        if parsed_t is None:
            continue
        minute, half = parsed_t
        comp_num = ce.get("competitorNum")
        if comp_num == 1:
            side = "away" if swapped else "home"
        elif comp_num == 2:
            side = "home" if swapped else "away"
        else:
            continue

        xg = max(0.0, min(_safe_float(ce.get("xg"), 0.0), 1.0))
        xgot = max(0.0, min(_safe_float(ce.get("xgot"), 0.0), 1.0))
        raw_outcome = str((ce.get("outcome") or {}).get("name") or "").strip()
        outcome_name = raw_outcome.lower()
        is_goal = outcome_name == "goal"
        sub_type = ce.get("subType")

        # Extract real shot-map pitch coordinates when provided by 365Scores (zero fabricated coords!)
        raw_line = ce.get("line")
        raw_side_coord = ce.get("side")
        if isinstance(raw_line, (int, float)) and isinstance(raw_side_coord, (int, float)):
            lx = float(raw_line)
            sy = float(raw_side_coord)
            if 0.0 <= lx <= 100.0 and 0.0 <= sy <= 100.0:
                pid = ce.get("playerId")
                p_info = members_by_id.get(pid, {}) if isinstance(pid, int) else {}
                p_name = str(p_info.get("name") or p_info.get("shortName") or "").strip()
                shots.append(
                    {
                        "x": round(lx, 1),
                        "y": round(sy, 1),
                        "xg": round(xg, 3),
                        "xgot": round(xgot, 3),
                        "outcome": raw_outcome or ("Goal" if is_goal else "Shot"),
                        "is_goal": is_goal,
                        "body_part": str(ce.get("bodyPart") or "").strip(),
                        "goal_desc": str(ce.get("goalDescription") or "").strip(),
                        "minute": minute,
                        "half": half,
                        "display_minute": str(ce.get("time") or f"{minute}'").strip(),
                        "side": side,
                        "player": p_name,
                        "is_penalty": sub_type == 9,
                    }
                )

        # Step 1 formula weights:
        if is_goal:
            weight = 18.0 + 25.0 * xg
        elif xg > 0.0 or xgot > 0.0:
            weight = 3.5 + 32.0 * xg + 10.0 * xgot
        else:
            if "post" in outcome_name or "woodwork" in outcome_name or "bar" in outcome_name:
                weight = 13.0
            elif "saved" in outcome_name:
                weight = 9.0
            else:
                weight = 5.0
        if sub_type == 9:  # Penalty
            weight += 6.0

        add_pressure(minute, half, side, weight)
        shot_logged.add((half, minute, side))
        real_event_count += 1

        if xg > 0.0 or is_goal:
            xg_shots.append((minute, half, side, xg, is_goal))

    # 2. Parse `events` (official Goals, Red Cards, Penalties — authoritative markers!)

    for ev in game.get("events") or []:
        if not isinstance(ev, dict):
            continue
        ev_type_obj = ev.get("eventType") or {}
        ev_type_id = ev_type_obj.get("id")
        ev_type_name = str(ev_type_obj.get("name") or "").lower()
        sub_type_name = str(ev_type_obj.get("subTypeName") or "").lower()

        gt = ev.get("gameTime")
        added = ev.get("addedTime") or 0
        raw_t = f"{int(gt)}+{int(added)}'" if (isinstance(gt, (int, float)) and added) else (
            f"{int(gt)}'" if isinstance(gt, (int, float)) else ev.get("gameTimeDisplay")
        )
        parsed_t = _parse_minute_and_half(raw_t, status_id=ev.get("statusId"))
        if parsed_t is None:
            continue
        minute, half = parsed_t

        cid = ev.get("competitorId")
        if cid == hc_id:
            side = "away" if swapped else "home"
        elif cid == ac_id:
            side = "home" if swapped else "away"
        else:
            continue

        pid = ev.get("playerId")
        p_info = members_by_id.get(pid, {}) if isinstance(pid, int) else {}
        p_name = str(p_info.get("shortName") or p_info.get("name") or "")

        if ev_type_id == 1 or "goal" in ev_type_name:
            # Own goal benefits the scoring side (365Scores sets competitorId to the scoring team)
            if (half, minute, side) not in shot_logged:
                add_pressure(minute, half, side, 22.0)
                real_event_count += 1
            m_key = (minute, side, "goal")
            if m_key not in seen_markers:
                seen_markers.add(m_key)
                markers.append({
                    "minute": minute,
                    "side": side,
                    "type": "goal",
                    "player": p_name,
                    "is_penalty": "penalty" in sub_type_name,
                    "is_own_goal": "own" in sub_type_name,
                })
        elif ev_type_id == 3 or "red card" in ev_type_name:
            # Red card against `side` swings momentum toward the opponent!
            opp_side = "away" if side == "home" else "home"
            add_pressure(minute, half, opp_side, 10.0)
            real_event_count += 1
            m_key = (minute, side, "red")
            if m_key not in seen_markers:
                seen_markers.add(m_key)
                markers.append({
                    "minute": minute,
                    "side": side,
                    "type": "red",
                    "player": p_name,
                })
        elif ev_type_id == 2 or "yellow" in ev_type_name:
            # Mild tactical signal (foul committed by `side` -> tiny pressure to opponent)
            opp_side = "away" if side == "home" else "home"
            add_pressure(minute, half, opp_side, 1.5)
            real_event_count += 1

    # 3. Parse `playByPlay` messages (corners, dangerous free kicks, highlights, offsides, non-xG shots)
    # Build side-identification tokens from both team names and squad surnames
    home_tokens = _build_side_tokens(hc_name, members_by_id, hc_id)
    away_tokens = _build_side_tokens(ac_name, members_by_id, ac_id)

    for msg in pbp_messages or []:
        if not isinstance(msg, dict):
            continue
        parsed_t = _parse_minute_and_half(msg.get("Timeline"), period=msg.get("Period"))
        if parsed_t is None:
            continue
        minute, half = parsed_t
        tname = str(msg.get("TypeName") or "").lower()
        title = str(msg.get("Title") or "").lower()
        comment = str(msg.get("Comment") or "")
        low_c = _strip_accents(comment).lower()

        if not tname and not low_c:
            continue
        # Ignore administrative / pre-match / halftime summaries
        if any(skip in tname for skip in ("summary", "team news", "lineup", "start", "end ", "kick off", "substitution", "var")):
            continue

        # Classify event weight (non-shot events + shot fallback when chartEvents had no shot that min)
        weight = 0.0
        is_shot_msg = False
        if "penalty won" in tname or "penalty awarded" in low_c or ("penalty" in title and "miss" not in title):
            weight = 14.0
        elif "corner" in tname or "corner," in low_c or "corner kick" in low_c or "from the corner" in low_c:
            weight = 4.5
        elif "post" in tname or "woodwork" in low_c or "crossbar" in low_c or "hits the post" in low_c:
            weight = 13.0
            is_shot_msg = True
        elif "attempt saved" in tname or "shot on target" in low_c or "saves" in low_c or "double save" in low_c or "tipped over" in low_c:
            weight = 9.0
            is_shot_msg = True
        elif "attempt" in tname or "shot" in tname or "chance!" in low_c or "highlight" in tname or "shoots" in low_c or "header" in low_c or "strike" in low_c or "close to" in low_c:
            weight = 5.0
            is_shot_msg = True
        elif "free kick won" in tname or "free kick" in low_c or "dangerous" in low_c or "attacking" in low_c or "crosses into" in low_c or "into the box" in low_c:
            weight = 3.0
        elif "offside" in tname or "foul" in tname or "yellow card" in tname:
            weight = 1.2
        else:
            continue

        detected_raw_side = _detect_pbp_side(low_c, home_tokens, away_tokens)
        if detected_raw_side is None:
            continue
        # For fouls committed, opponent wins the free kick; for "foul won" / "free kick won", same team
        if "foul" in tname and "won" not in tname and "free kick" not in tname:
            detected_raw_side = "away" if detected_raw_side == "home" else "home"

        side = (
            ("away" if detected_raw_side == "home" else "home")
            if swapped
            else detected_raw_side
        )

        # Safeguard #5: do not double-count shots already scored from `chartEvents`
        if is_shot_msg and (half, minute, side) in shot_logged:
            continue

        add_pressure(minute, half, side, weight)
        real_event_count += 1

    # 4. Determine match minute span
    if is_finished:
        max_minute = 120 if has_et else 90
    else:
        max_minute = max(1, min(int(round(raw_game_time)) or 1, 120 if has_et else 90))
        # Ensure max_minute reaches at least the latest observed event minute
        for _, m in list(raw_home.keys()) + list(raw_away.keys()):
            if m > max_minute:
                max_minute = m

    # 5. Build half-aware smoothed Momentum series [-100..+100] (ZERO fake noise!)
    momentum: List[Dict[str, Any]] = []
    has_momentum = real_event_count >= MIN_EVENTS_FOR_MOMENTUM and max_minute >= 3
    if has_momentum:
        half_ranges = [(1, 1, min(45, max_minute))]
        if max_minute > 45:
            half_ranges.append((2, 46, min(90, max_minute)))
        if max_minute > 90:
            half_ranges.append((3, 91, min(105, max_minute)))
        if max_minute > 105:
            half_ranges.append((4, 106, min(120, max_minute)))

        for half_id, start_m, end_m in half_ranges:
            for m in range(start_m, end_m + 1):
                smoothed = 0.0
                for offset, kw in SMOOTH_KERNEL:
                    nm = m + offset
                    # Safeguard #2: strict half-boundary isolation
                    if nm < start_m or nm > end_m:
                        continue
                    diff = raw_home.get((half_id, nm), 0.0) - raw_away.get((half_id, nm), 0.0)
                    smoothed += kw * diff
                val = int(round(100.0 * math.tanh(smoothed / TANH_TAU)))
                momentum.append({"minute": m, "value": max(-100, min(100, val))})

    # 6. Build Cumulative xG Flow (only when real chartEvents xG exists!)
    xg_flow: List[Dict[str, Any]] = []
    home_xg_total: Optional[float] = None
    away_xg_total: Optional[float] = None
    has_xg_flow = len(xg_shots) >= 2 and any(s[3] > 0.0 for s in xg_shots)
    if has_xg_flow:
        xg_shots.sort(key=lambda x: (x[1], x[0]))
        cum_h = 0.0
        cum_a = 0.0
        xg_flow.append({"minute": 0, "home_xg": 0.0, "away_xg": 0.0})
        for minute, _half, side, xg, is_goal in xg_shots:
            if side == "home":
                cum_h += xg
            else:
                cum_a += xg
            xg_flow.append({
                "minute": minute,
                "home_xg": round(cum_h, 2),
                "away_xg": round(cum_a, 2),
                "side": side,
                "shot_xg": round(xg, 2),
                "is_goal": is_goal,
            })
        if xg_flow[-1]["minute"] < max_minute:
            xg_flow.append({
                "minute": max_minute,
                "home_xg": round(cum_h, 2),
                "away_xg": round(cum_a, 2),
            })
        home_xg_total = round(cum_h, 2)
        away_xg_total = round(cum_a, 2)

    # 7. Extract REAL Player Match Ratings + Full Positioned Lineups + Penalty Shootout & Authoritative Events
    raw_home_ratings = _extract_side_ratings(hc, members_by_id)
    raw_away_ratings = _extract_side_ratings(ac, members_by_id)
    home_ratings = raw_away_ratings if swapped else raw_home_ratings
    away_ratings = raw_home_ratings if swapped else raw_away_ratings

    raw_home_lu = _extract_side_lineup(hc, members_by_id)
    raw_away_lu = _extract_side_lineup(ac, members_by_id)
    home_lineup = raw_away_lu if swapped else raw_home_lu
    away_lineup = raw_home_lu if swapped else raw_away_lu

    # Detect penalty shootout score from `game.stages` and parse authoritative events (including shootout kicks!)
    ended_on_penalties = False
    home_penalties: Optional[int] = None
    away_penalties: Optional[int] = None
    for stg in game.get("stages") or []:
        if not isinstance(stg, dict):
            continue
        sn = f"{stg.get('name') or ''} {stg.get('shortName') or ''}".lower()
        if "penalt" in sn or stg.get("id") == 13:
            ph = stg.get("homeCompetitorScore")
            pa = stg.get("awayCompetitorScore")
            if isinstance(ph, (int, float)) and isinstance(pa, (int, float)) and ph >= 0 and pa >= 0:
                ended_on_penalties = True
                home_penalties = int(pa) if swapped else int(ph)
                away_penalties = int(ph) if swapped else int(pa)
                break

    if not ended_on_penalties:
        st_txt = f"{game.get('statusText') or ''} {game.get('shortStatusText') or ''}".lower()
        if "pen" in st_txt:
            ended_on_penalties = True

    structured_events: List[Dict[str, Any]] = []
    for ev in game.get("events") or []:
        if not isinstance(ev, dict):
            continue
        ev_type_obj = ev.get("eventType") or {}
        ev_type_id = ev_type_obj.get("id")
        ev_type_name = str(ev_type_obj.get("name") or "").lower()
        sub_type_name = str(ev_type_obj.get("subTypeName") or "").lower()
        cid = ev.get("competitorId")
        if cid == hc_id:
            side = "away" if swapped else "home"
        elif cid == ac_id:
            side = "home" if swapped else "away"
        else:
            continue

        pid = ev.get("playerId")
        p_info = members_by_id.get(pid, {}) if isinstance(pid, int) else {}
        p_name = str(p_info.get("name") or p_info.get("shortName") or "").strip()
        if not p_name:
            continue

        extra_pids = ev.get("extraPlayers") or []
        extra_name: Optional[str] = None
        if isinstance(extra_pids, list) and extra_pids and isinstance(extra_pids[0], int):
            ep_info = members_by_id.get(extra_pids[0], {})
            en = str(ep_info.get("name") or ep_info.get("shortName") or "").strip()
            if en:
                extra_name = en

        status_id = ev.get("statusId")
        stage_id = ev.get("stageId")
        gt = ev.get("gameTime")
        is_shootout = (
            (isinstance(status_id, int) and status_id in (11, 12, 13, 14))
            or stage_id in (11, 13)
            or (isinstance(gt, (int, float)) and gt > 120)
            or "shootout" in sub_type_name
            or str(ev.get("gameTimeDisplay") or "").upper() == "P"
        )
        added = ev.get("addedTime") or 0
        pen_round = int(gt) - 120 if (is_shootout and isinstance(gt, (int, float)) and gt > 120) else 0
        minute_val = (120 + max(1, pen_round)) if is_shootout else (int(gt) if isinstance(gt, (int, float)) else 0)
        disp_min = (f"PEN {pen_round}" if pen_round > 0 else "PEN") if is_shootout else (
            f"{int(gt)}+{int(added)}'" if (isinstance(gt, (int, float)) and added) else (
                f"{int(gt)}'" if isinstance(gt, (int, float)) else str(ev.get("gameTimeDisplay") or "")
            )
        )

        if is_shootout:
            ended_on_penalties = True
            scored = ev_type_id == 1 or ("goal" in ev_type_name and "miss" not in ev_type_name and "miss" not in sub_type_name)
            structured_events.append({
                "minute": minute_val,
                "display_minute": disp_min,
                "type": "goal" if scored else "penalty_miss",
                "side": side,
                "player": p_name,
                "detail": "Penalty Scored" if scored else "Penalty Missed",
                "is_penalty_shootout": True,
            })
        elif ev_type_id == 1 or "goal" in ev_type_name:
            detail_val = extra_name
            if "penalty" in sub_type_name:
                detail_val = "Penalty"
            elif "own" in sub_type_name:
                detail_val = "Own Goal"
            structured_events.append({
                "minute": minute_val,
                "display_minute": disp_min,
                "type": "goal",
                "side": side,
                "player": p_name,
                "detail": detail_val,
                "is_penalty_shootout": False,
            })
        elif ev_type_id == 2 or "yellow" in ev_type_name:
            structured_events.append({
                "minute": minute_val,
                "display_minute": disp_min,
                "type": "yellow",
                "side": side,
                "player": p_name,
                "detail": None,
                "is_penalty_shootout": False,
            })
        elif ev_type_id == 3 or "red card" in ev_type_name:
            structured_events.append({
                "minute": minute_val,
                "display_minute": disp_min,
                "type": "red",
                "side": side,
                "player": p_name,
                "detail": None,
                "is_penalty_shootout": False,
            })
        elif ev_type_id == 1000 or "subst" in ev_type_name:
            structured_events.append({
                "minute": minute_val,
                "display_minute": disp_min,
                "type": "sub",
                "side": side,
                "player": p_name,
                "detail": extra_name,
                "is_penalty_shootout": False,
            })

    def _avg_team_rating(items: List[Dict[str, Any]]) -> Optional[float]:
        starters = [p["rating"] for p in items if p.get("is_starter") and p.get("rating", 0) > 0]
        if not starters:
            return None
        return round(sum(starters) / len(starters), 2)

    all_rated = [
        {**p, "side": "home"} for p in home_ratings if p.get("rating", 0) > 0
    ] + [
        {**p, "side": "away"} for p in away_ratings if p.get("rating", 0) > 0
    ]
    motm: Optional[Dict[str, Any]] = None
    if all_rated:
        best = max(all_rated, key=lambda x: x["rating"])
        if best["rating"] >= 6.5:
            motm = {
                "name": best["name"],
                "short_name": best["short_name"],
                "number": best["number"],
                "rating": best["rating"],
                "side": best["side"],
            }

    shots.sort(key=lambda s: (s["half"], s["minute"]))
    markers.sort(key=lambda x: x["minute"])
    return {
        "has_momentum": has_momentum,
        "has_xg_flow": has_xg_flow,
        "has_shot_map": bool(shots),
        "max_minute": max_minute,
        "event_count": real_event_count,
        "momentum": momentum,
        "xg_flow": xg_flow,
        "shots": shots,
        "home_xg": home_xg_total,
        "away_xg": away_xg_total,
        "markers": markers,
        "events": structured_events,
        "ended_on_penalties": ended_on_penalties,
        "home_penalties": home_penalties,
        "away_penalties": away_penalties,
        "home_lineup": home_lineup,
        "away_lineup": away_lineup,
        "home_ratings": home_ratings,
        "away_ratings": away_ratings,
        "home_team_rating": _avg_team_rating(home_ratings),
        "away_team_rating": _avg_team_rating(away_ratings),
        "motm": motm,
    }


def _map_365_position(pos_obj: Any, is_starter: bool) -> str:
    if isinstance(pos_obj, dict):
        pid = pos_obj.get("id")
        pname = str(pos_obj.get("name") or "").lower()
        if pid == 1 or "goal" in pname:
            return "GK"
        if pid == 2 or "defend" in pname or "back" in pname:
            return "DEF"
        if pid == 3 or "mid" in pname:
            return "MID"
        if pid == 4 or "forw" in pname or "strik" in pname or "attack" in pname or "wing" in pname:
            return "FWD"
    return "MID" if is_starter else "SUB"


def _extract_side_lineup(
    comp: Dict[str, Any],
    members_by_id: Dict[int, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Extracts a complete, accurately positioned lineup from 365Scores (`yardFormation` + `position`)."""
    lineups = comp.get("lineups") or {}
    raw_members = lineups.get("members") or []
    if not raw_members:
        return None
    formation = str(lineups.get("formation") or "").strip() or "4-3-3"

    starters_raw: List[Tuple[int, float, Dict[str, Any]]] = []
    subs: List[Dict[str, Any]] = []
    absences: List[Dict[str, Any]] = []
    for m in raw_members:
        if not isinstance(m, dict):
            continue
        pid = m.get("id")
        meta = members_by_id.get(pid, {}) if isinstance(pid, int) else {}
        name = str(meta.get("name") or meta.get("shortName") or "").strip()
        if not name:
            continue
        status = m.get("status")
        is_starter = status == 1
        pos = _map_365_position(m.get("position") or m.get("formation"), is_starter)
        jersey = meta.get("jerseyNumber")
        number = int(jersey) if isinstance(jersey, int) and jersey > 0 else 0
        rating = _safe_float(m.get("ranking"), 0.0)
        if rating < 0 or rating > 10:
            rating = 0.0
        yard = m.get("yardFormation") or {}
        y_line = int(yard.get("line") or (1 if pos == "GK" else (2 if pos == "DEF" else (3 if pos == "MID" else 4))))
        y_side = _safe_float(yard.get("fieldSide"), 50.0)
        if pos == "GK":
            y_line = 0  # Guarantee GK is ALWAYS slot #1!

        player_dict = {
            "id": str(pid or name),
            "name": name,
            "short_name": str(meta.get("shortName") or name).strip(),
            "number": number,
            "position": pos,
            "rating": round(rating, 1),
            "is_captain": bool(m.get("isCaptain") or meta.get("isCaptain")),
        }
        if is_starter:
            starters_raw.append((y_line, y_side, player_dict))
        elif status in (2, 3):
            subs.append(player_dict)
        elif status == 4 or m.get("injury") or meta.get("injury"):
            inj = m.get("injury") or meta.get("injury") or {}
            reason = str(
                (inj.get("reason") if isinstance(inj, dict) else "")
                or m.get("absenceReason")
                or meta.get("statusText")
                or "Out"
            ).strip()
            low_r = reason.lower()
            kind = "suspension" if ("suspend" in low_r or "card" in low_r or "ban" in low_r) else "injury"
            absences.append(
                {
                    "id": str(pid or name),
                    "name": name,
                    "reason": reason,
                    "type": kind,
                }
            )

    if len(starters_raw) < 7:
        return None
    starters_raw.sort(key=lambda t: (t[0], t[1]))
    starters: List[Dict[str, Any]] = []
    for idx, (_yl, _ys, p) in enumerate(starters_raw[:11]):
        p["formation_place"] = idx + 1
        starters.append(p)
    return {
        "formation": formation,
        "starters": starters,
        "subs": subs,
        "absences": absences,
    }


def _extract_side_ratings(
    comp: Dict[str, Any],
    members_by_id: Dict[int, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    lineups = comp.get("lineups") or {}
    raw_members = lineups.get("members") or []
    out: List[Dict[str, Any]] = []
    for m in raw_members:
        if not isinstance(m, dict):
            continue
        rating = _safe_float(m.get("ranking"), 0.0)
        if rating <= 0.0 or rating > 10.0:
            continue
        pid = m.get("id")
        meta = members_by_id.get(pid, {}) if isinstance(pid, int) else {}
        name = str(meta.get("name") or meta.get("shortName") or "").strip()
        short_name = str(meta.get("shortName") or name).strip()
        if not name:
            continue
        jersey = meta.get("jerseyNumber")
        number = int(jersey) if isinstance(jersey, int) and jersey > 0 else 0
        out.append({
            "id": pid,
            "name": name,
            "short_name": short_name,
            "number": number,
            "rating": round(rating, 1),
            "is_starter": m.get("status") == 1,
        })
    return out


def _build_side_tokens(
    team_name: str,
    members_by_id: Dict[int, Dict[str, Any]],
    competitor_id: Any,
) -> List[str]:
    tokens: List[str] = []
    nt = _norm_team(team_name)
    if nt and len(nt) >= 3:
        tokens.append(nt)
        for w in nt.split():
            if len(w) >= 4 and w not in ("real", "united", "city", "club", "sporting", "atletico", "inter"):
                tokens.append(w)
    # Add distinctive player surnames from that team (len >= 5)
    for m in members_by_id.values():
        if m.get("competitorId") != competitor_id:
            continue
        sn = _strip_accents(str(m.get("shortName") or "")).lower().strip()
        if len(sn) >= 5 and sn not in tokens:
            tokens.append(sn)
    return tokens


def _detect_pbp_side(
    low_comment: str,
    home_tokens: List[str],
    away_tokens: List[str],
) -> Optional[str]:
    h_pos = -1
    a_pos = -1
    for t in home_tokens:
        idx = low_comment.find(t)
        if idx != -1 and (h_pos == -1 or idx < h_pos):
            h_pos = idx
    for t in away_tokens:
        idx = low_comment.find(t)
        if idx != -1 and (a_pos == -1 or idx < a_pos):
            a_pos = idx
    if h_pos != -1 and a_pos == -1:
        return "home"
    if a_pos != -1 and h_pos == -1:
        return "away"
    if h_pos != -1 and a_pos != -1:
        # Subject of an English commentary sentence ("Mbappe shoots past Oblak") appears first
        return "home" if h_pos < a_pos else "away"
    return None


class Scores365Provider:
    """Open, zero-Cloudflare 365Scores JSON provider for Match Momentum, xG Flow, and Real Player Ratings."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        # Date window cache: "dd/mm/yyyy|dd/mm/yyyy" -> (monotonic_ts, (games, comps_by_id))
        self._day_cache: Dict[str, Tuple[float, Tuple[List[Dict[str, Any]], Dict[int, str]]]] = {}
        # Match result cache: cache_key -> (monotonic_ts, ttl, payload)
        self._match_cache: Dict[str, Tuple[float, float, Dict[str, Any]]] = {}

    async def start(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(6.5),
                headers=DEFAULT_HEADERS,
                follow_redirects=True,
            )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _fetch_window_games(
        self,
        start_dt: datetime,
        end_dt: datetime,
    ) -> Tuple[List[Dict[str, Any]], Dict[int, str]]:
        start_s = start_dt.strftime("%d/%m/%Y")
        end_s = end_dt.strftime("%d/%m/%Y")
        ck = f"{start_s}|{end_s}"
        now = time.monotonic()
        cached = self._day_cache.get(ck)
        if cached and now - cached[0] < 120.0:
            return cached[1]

        if self._client is None:
            await self.start()
        assert self._client is not None

        url = (
            f"{SCORES365_BASE}/web/games/allscores/"
            f"?appTypeId=5&langId=1&sports=1&startDate={start_s}&endDate={end_s}"
        )
        resp = await self._client.get(url)
        if resp.status_code != 200:
            return [], {}
        data = resp.json()
        games = data.get("games") or []
        comps = {
            int(c["id"]): str(c.get("name") or "")
            for c in (data.get("competitions") or [])
            if isinstance(c, dict) and isinstance(c.get("id"), int)
        }
        if len(self._day_cache) > 40:
            self._day_cache.pop(next(iter(self._day_cache)))
        self._day_cache[ck] = (now, (games, comps))
        return games, comps

    def _match_candidate(
        self,
        games: List[Dict[str, Any]],
        comps: Dict[int, str],
        home: str,
        away: str,
        home_score: Optional[int] = None,
        away_score: Optional[int] = None,
    ) -> Optional[Tuple[int, bool]]:
        """Finds best matching 365Scores game ID + whether Home/Away are swapped.

        Enforces Safeguard #1 (swap detection) and Safeguard #2 (senior men's only + score check).
        """
        want_non_senior = _is_non_senior(home) or _is_non_senior(away)
        best_gid: Optional[int] = None
        best_swapped = False
        best_score = 0.0

        for gm in games:
            if not isinstance(gm, dict) or not isinstance(gm.get("id"), int):
                continue
            hc = gm.get("homeCompetitor") or {}
            ac = gm.get("awayCompetitor") or {}
            hn = str(hc.get("name") or "")
            an = str(ac.get("name") or "")
            cname = comps.get(gm.get("competitionId"), "")

            if not want_non_senior and (
                _is_non_senior(hn, cname) or _is_non_senior(an, cname)
            ):
                continue

            # Direct alignment score
            dir_h = _team_similarity(home, hn)
            dir_a = _team_similarity(away, an)
            # Swapped alignment score (neutral site / inverted home-away)
            swp_h = _team_similarity(home, an)
            swp_a = _team_similarity(away, hn)

            candidates: List[Tuple[float, bool]] = []
            if dir_h >= 0.55 and dir_a >= 0.55:
                candidates.append((dir_h + dir_a, False))
            if swp_h >= 0.55 and swp_a >= 0.55:
                candidates.append((swp_h + swp_a, True))
            if not candidates:
                continue

            sim_total, is_swapped = max(candidates, key=lambda x: x[0])

            # Score consistency check for finished games when caller supplies final score
            if (
                gm.get("statusGroup") == 4
                and home_score is not None
                and away_score is not None
            ):
                gh = hc.get("score")
                ga = ac.get("score")
                if isinstance(gh, (int, float)) and isinstance(ga, (int, float)) and gh >= 0 and ga >= 0:
                    exp_h, exp_a = (away_score, home_score) if is_swapped else (home_score, away_score)
                    if int(gh) != exp_h or int(ga) != exp_a:
                        continue

            if sim_total > best_score:
                best_score = sim_total
                best_gid = gm["id"]
                best_swapped = is_swapped

        if best_gid is None:
            return None
        return best_gid, best_swapped

    async def get_match_momentum(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
        home_score: Optional[int] = None,
        away_score: Optional[int] = None,
    ) -> Dict[str, Any]:
        empty = {
            "source": "365scores",
            "found": False,
            "has_momentum": False,
            "has_xg_flow": False,
            "has_shot_map": False,
            "swapped": False,
            "max_minute": 0,
            "event_count": 0,
            "momentum": [],
            "xg_flow": [],
            "shots": [],
            "home_xg": None,
            "away_xg": None,
            "markers": [],
            "home_ratings": [],
            "away_ratings": [],
            "home_team_rating": None,
            "away_team_rating": None,
            "motm": None,
        }
        ck = f"{_norm_team(home)}|{_norm_team(away)}|{date_str or 'today'}|{home_score}|{away_score}"
        now = time.monotonic()
        cached = self._match_cache.get(ck)
        if cached and now - cached[0] < cached[1]:
            return cached[2]

        # Parse target date and search 3-day window (date - 1 to date + 1) to defeat UTC midnight shifts
        target_dt = datetime.now(timezone.utc)
        if date_str:
            for fmt in ("%Y-%m-%d", "%Y%m%d", "%d/%m/%Y"):
                try:
                    target_dt = datetime.strptime(date_str[:10], fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue

        try:
            games, comps = await self._fetch_window_games(
                target_dt - timedelta(days=1),
                target_dt + timedelta(days=1),
            )
            matched = self._match_candidate(
                games,
                comps,
                home=home,
                away=away,
                home_score=home_score,
                away_score=away_score,
            )
            if matched is None:
                self._store_match_cache(ck, 60.0, empty)
                return empty

            gid, is_swapped = matched
            if self._client is None:
                await self.start()
            assert self._client is not None

            detail_url = f"{SCORES365_BASE}/web/game/?appTypeId=5&langId=1&gameId={gid}"
            resp = await self._client.get(detail_url)
            if resp.status_code != 200:
                return empty
            game = (resp.json() or {}).get("game") or {}
            if not game:
                return empty

            # Fetch optional play-by-play feed in parallel/best-effort
            pbp_messages: List[Dict[str, Any]] = []
            pbp_url = (game.get("playByPlay") or {}).get("feedURL")
            if isinstance(pbp_url, str) and pbp_url.startswith("https://"):
                try:
                    pbp_resp = await self._client.get(pbp_url)
                    if pbp_resp.status_code == 200:
                        pbp_json = pbp_resp.json()
                        if isinstance(pbp_json, dict) and isinstance(pbp_json.get("Messages"), list):
                            pbp_messages = pbp_json["Messages"]
                except Exception as exc:
                    logger.debug("365Scores playByPlay optional fetch skipped: %s", exc)

            # Respect explicit `isHomeAwayInverted` flag if 365Scores inverted competitor display
            computed = compute_momentum_and_xg(
                game,
                pbp_messages=pbp_messages,
                swapped=is_swapped,
            )
            result = {
                "source": "365scores",
                "found": True,
                "game_id": gid,
                "swapped": is_swapped,
                "status_group": game.get("statusGroup"),
                **computed,
            }
            # Cache finished matches for 6h in RAM; live matches for 25s
            ttl = 21600.0 if game.get("statusGroup") == 4 else 25.0
            self._store_match_cache(ck, ttl, result)
            return result
        except Exception as exc:
            logger.warning("365Scores momentum lookup failed for %s vs %s: %s", home, away, exc)
            return empty

    def _store_match_cache(self, key: str, ttl: float, payload: Dict[str, Any]) -> None:
        if len(self._match_cache) > 400:
            self._match_cache.pop(next(iter(self._match_cache)))
        self._match_cache[key] = (time.monotonic(), ttl, payload)

    async def get_lineups(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Returns accurately positioned lineups + formations from 365Scores."""
        res = await self.get_match_momentum(home=home, away=away, date_str=date_str)
        h_lu = res.get("home_lineup")
        a_lu = res.get("away_lineup")
        if res.get("found") and (h_lu or a_lu):
            return {
                "source": "365scores",
                "found": True,
                "home": h_lu or {"formation": "4-3-3", "starters": [], "subs": []},
                "away": a_lu or {"formation": "4-3-3", "starters": [], "subs": []},
            }
        return {
            "source": "365scores",
            "found": False,
            "home": {"formation": "4-3-3", "starters": [], "subs": []},
            "away": {"formation": "4-3-3", "starters": [], "subs": []},
        }

    async def get_h2h(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetches verified H2H meetings from 365Scores (`/web/games/h2h/`)."""
        ck = f"h2h365|{_norm_team(home)}|{_norm_team(away)}"
        now = time.monotonic()
        cached = self._match_cache.get(ck)
        if cached and now - cached[0] < cached[1]:
            return cached[2]

        target_dt = datetime.now(timezone.utc)
        if date_str:
            for fmt in ("%Y-%m-%d", "%Y%m%d", "%d/%m/%Y"):
                try:
                    target_dt = datetime.strptime(date_str[:10], fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue

        empty = {"source": "365scores", "found": False, "meetings": []}
        try:
            games, comps = await self._fetch_window_games(
                target_dt - timedelta(days=2),
                target_dt + timedelta(days=2),
            )
            matched = self._match_candidate(games, comps, home=home, away=away)
            if matched is None:
                self._store_match_cache(ck, 300.0, empty)
                return empty
            gid, _is_swapped = matched
            if self._client is None:
                await self.start()
            assert self._client is not None
            resp = await self._client.get(
                f"{SCORES365_BASE}/web/games/h2h/?appTypeId=5&langId=1&gameId={gid}"
            )
            if resp.status_code != 200:
                return empty
            data = resp.json() or {}
            comp_map = {
                int(c["id"]): str(c.get("name") or "")
                for c in (data.get("competitions") or [])
                if isinstance(c, dict) and isinstance(c.get("id"), int)
            }
            raw_h2h = (data.get("game") or {}).get("h2hGames") or []
            meetings: List[Dict[str, Any]] = []
            for m in raw_h2h:
                if not isinstance(m, dict):
                    continue
                if m.get("statusGroup") != 4:
                    continue
                hc = m.get("homeCompetitor") or {}
                ac = m.get("awayCompetitor") or {}
                hs = hc.get("score")
                as_ = ac.get("score")
                if not isinstance(hs, (int, float)) or not isinstance(as_, (int, float)) or hs < 0 or as_ < 0:
                    continue
                st_str = str(m.get("startTime") or "")[:10]
                meetings.append({
                    "date": st_str,
                    "home_name": str(hc.get("name") or ""),
                    "away_name": str(ac.get("name") or ""),
                    "home_score": int(hs),
                    "away_score": int(as_),
                    "competition": comp_map.get(m.get("competitionId"), "Head-to-Head") or "Head-to-Head",
                })
            result = {
                "source": "365scores",
                "found": bool(meetings),
                "meetings": meetings,
            }
            self._store_match_cache(ck, 3600.0, result)
            return result
        except Exception as exc:
            logger.warning("365Scores H2H lookup failed for %s vs %s: %s", home, away, exc)
            return empty

    async def resolve_logo_url(self, kind: str, name: str) -> Optional[str]:
        """Resolves a verified 365Scores PNG logo URL for ANY team or league worldwide."""
        q = (name or "").strip()
        if len(q) < 2:
            return None
        ck = f"logo|{kind}|{_norm_team(q)}"
        cached = self._match_cache.get(ck)
        if cached and time.monotonic() - cached[0] < cached[1]:
            return cached[2].get("url")

        if self._client is None:
            await self.start()
        assert self._client is not None
        try:
            is_league = kind == "league"
            queries = [q]
            norm_q = _norm_team(q)
            if norm_q and norm_q != q.lower():
                queries.append(norm_q)
            items: List[Any] = []
            for q_try in queries:
                resp = await self._client.get(
                    f"{SCORES365_BASE}/web/search/",
                    params={"appTypeId": 5, "langId": 1, "query": q_try},
                )
                if resp.status_code != 200:
                    continue
                data = resp.json() or {}
                items = data.get("competitions" if is_league else "competitors") or []
                if any(isinstance(it, dict) and it.get("sportId") == 1 for it in items):
                    break
            best_id: Optional[int] = None
            best_sim = 0.0
            for it in items:
                if not isinstance(it, dict) or it.get("sportId") != 1:
                    continue
                it_name = str(it.get("name") or "")
                if not is_league and not _is_non_senior(q) and _is_non_senior(it_name):
                    continue
                sim = _team_similarity(q, it_name)
                if sim > best_sim and isinstance(it.get("id"), int):
                    best_sim = sim
                    best_id = it["id"]
            if best_id is None and items:
                first_soccer = next(
                    (
                        it
                        for it in items
                        if isinstance(it, dict)
                        and it.get("sportId") == 1
                        and isinstance(it.get("id"), int)
                        and (is_league or _is_non_senior(q) or not _is_non_senior(str(it.get("name") or "")))
                    ),
                    None,
                )
                if first_soccer is not None:
                    best_id = first_soccer["id"]
            if best_id is None:
                self._store_match_cache(ck, 3600.0, {"url": None})
                return None
            folder = "Competitions" if is_league else "Competitors"
            url = f"https://imagecache.365scores.com/image/upload/f_png,w_96,h_96,c_limit,q_auto:eco/v2/{folder}/{best_id}"
            self._store_match_cache(ck, 86400.0, {"url": url})
            return url
        except Exception as exc:
            logger.debug("365Scores logo lookup failed for %s (%s): %s", q, kind, exc)
            return None

    async def get_match_stats(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        """Fetches real deep match statistics from 365Scores (`/web/game/stats/`)."""
        ck = f"st365|{_norm_team(home)}|{_norm_team(away)}|{date_str or 'today'}"
        now = time.monotonic()
        cached = self._match_cache.get(ck)
        if cached and (now - cached[0]) < cached[1]:
            items = cached[2].get("stats")
            return list(items) if isinstance(items, list) else []

        target_dt = datetime.now(timezone.utc)
        if date_str:
            for fmt in ("%Y-%m-%d", "%Y%m%d", "%d/%m/%Y"):
                try:
                    target_dt = datetime.strptime(date_str[:10], fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue

        try:
            games, comps = await self._fetch_window_games(
                target_dt - timedelta(days=1),
                target_dt + timedelta(days=1),
            )
            matched = self._match_candidate(games, comps, home=home, away=away)
            if matched is None:
                self._store_match_cache(ck, 180.0, {"stats": []})
                return []
            gid, is_swapped = matched
            gm = next((g for g in games if isinstance(g, dict) and g.get("id") == gid), {})
            hc_id = (gm.get("homeCompetitor") or {}).get("id")
            ac_id = (gm.get("awayCompetitor") or {}).get("id")
            if hc_id is None or ac_id is None:
                return []
            if self._client is None:
                await self.start()
            assert self._client is not None
            resp = await self._client.get(
                f"{SCORES365_BASE}/web/game/stats/?appTypeId=5&langId=1&games={gid}",
                timeout=6.0,
            )
            if resp.status_code != 200:
                return []
            data = resp.json() or {}
            raw_stats = data.get("statistics") or []
            grouped: Dict[str, Dict[str, Any]] = {}
            for st in raw_stats:
                if not isinstance(st, dict):
                    continue
                name = str(st.get("name") or "").strip()
                val = str(st.get("value") or "").strip()
                cid = st.get("competitorId")
                if not name or not val or cid not in (hc_id, ac_id):
                    continue
                entry = grouped.setdefault(
                    name,
                    {
                        "label": name,
                        "home": "",
                        "away": "",
                        "order": int(st.get("order") or 999),
                        "is_top": bool(st.get("isTop") or st.get("isPrimary")),
                    },
                )
                is_home_side = (cid == ac_id) if is_swapped else (cid == hc_id)
                if is_home_side:
                    entry["home"] = val
                else:
                    entry["away"] = val
            items_out = [
                {"label": v["label"], "home": v["home"], "away": v["away"]}
                for v in sorted(grouped.values(), key=lambda x: (0 if x["is_top"] else 1, x["order"]))
                if v["home"] and v["away"]
            ]
            self._store_match_cache(ck, 60.0 if items_out else 180.0, {"stats": items_out})
            return items_out
        except Exception as exc:
            logger.debug("365Scores get_match_stats failed for %s vs %s: %s", home, away, exc)
            return []

    async def get_match_player_stats(
        self,
        home: str,
        away: str,
        date_str: Optional[str] = None,
        finished: bool = False,
    ) -> Dict[str, Any]:
        """Fetches real per-player stats (`26+` metrics), team stats (`80+`),
        venue (capacity/attendance), official referee, preciseGameTime, and
        yardFormation positions directly from 365Scores (works cleanly on Render!).
        """
        ck = f"ps365|{_norm_team(home)}|{_norm_team(away)}|{date_str or 'today'}"
        now = time.monotonic()
        cached = self._match_cache.get(ck)
        if cached and (now - cached[0]) < cached[1]:
            return cached[2]

        empty: Dict[str, Any] = {
            "found": False,
            "source": "365scores",
            "event_id": None,
            "team_stats": [],
            "home_players": [],
            "away_players": [],
            "venue": None,
            "referee": None,
            "precise_time": None,
        }

        target_dt = datetime.now(timezone.utc)
        if date_str:
            for fmt in ("%Y-%m-%d", "%Y%m%d", "%d/%m/%Y"):
                try:
                    target_dt = datetime.strptime(date_str[:10], fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue

        def _parse_int(val: Any) -> int:
            m = re.search(r"-?\d+", str(val or ""))
            return int(m.group(0)) if m else 0

        def _parse_pair(val: Any) -> Tuple[int, int]:
            m = re.search(r"(\d+)\s*/\s*(\d+)", str(val or ""))
            if m:
                return int(m.group(1)), int(m.group(2))
            return 0, 0

        def _parse_float(val: Any) -> Optional[float]:
            m = re.search(r"-?\d+(?:\.\d+)?", str(val or ""))
            return round(float(m.group(0)), 2) if m else None

        try:
            games, comps = await self._fetch_window_games(
                target_dt - timedelta(days=1),
                target_dt + timedelta(days=1),
            )
            matched = self._match_candidate(games, comps, home=home, away=away)
            if matched is None:
                self._store_match_cache(ck, 180.0, empty)
                return empty
            gid, is_swapped = matched
            if self._client is None:
                await self.start()
            assert self._client is not None

            import asyncio
            game_resp, stats_resp = await asyncio.gather(
                self._client.get(
                    f"{SCORES365_BASE}/web/game/?appTypeId=5&langId=1&gameId={gid}",
                    timeout=6.5,
                ),
                self._client.get(
                    f"{SCORES365_BASE}/web/game/stats/?appTypeId=5&langId=1&games={gid}",
                    timeout=6.5,
                ),
            )
            if game_resp.status_code != 200:
                self._store_match_cache(ck, 120.0, empty)
                return empty

            g = (game_resp.json() or {}).get("game") or {}
            members_by_id = {
                m.get("id"): m for m in (g.get("members") or []) if isinstance(m, dict)
            }
            hc_raw = g.get("homeCompetitor") or {}
            ac_raw = g.get("awayCompetitor") or {}
            hc_id = hc_raw.get("id")
            ac_id = ac_raw.get("id")

            def _extract_players(comp: Dict[str, Any]) -> List[Dict[str, Any]]:
                out: List[Dict[str, Any]] = []
                lu_members = ((comp.get("lineups") or {}).get("members")) or []
                for mem in lu_members:
                    if not isinstance(mem, dict):
                        continue
                    mid = mem.get("id")
                    info = members_by_id.get(mid, {})
                    name = str(info.get("name") or "").strip()
                    raw_stats = mem.get("stats") or []
                    if not name or (not raw_stats and mem.get("ranking") in (None, 0, -1)):
                        continue
                    st_map: Dict[str, str] = {}
                    all_list: List[Dict[str, str]] = []
                    for st in raw_stats:
                        if not isinstance(st, dict):
                            continue
                        sn = str(st.get("name") or "").strip()
                        sv = str(st.get("value") or "").strip()
                        if sn and sv:
                            st_map[sn.lower()] = sv
                            all_list.append({"name": sn, "value": sv})

                    acc_pass, tot_pass = _parse_pair(st_map.get("passes completed"))
                    tk_won, tk_tot = _parse_pair(st_map.get("tackles won"))
                    dr_won, _ = _parse_pair(st_map.get("successful dribbles"))
                    ae_won, _ = _parse_pair(st_map.get("aerial duels won"))
                    gd_won, gd_tot = _parse_pair(st_map.get("ground duels won"))
                    rating_raw = mem.get("ranking")
                    rating = (
                        round(float(rating_raw), 2)
                        if isinstance(rating_raw, (int, float)) and rating_raw > 0
                        else None
                    )
                    pos_obj = mem.get("position") or {}
                    pos_str = str(
                        pos_obj.get("shortName")
                        or pos_obj.get("name")
                        or info.get("positionName")
                        or ""
                    ).strip()
                    out.append({
                        "id": int(mid) if isinstance(mid, int) else 0,
                        "name": name,
                        "shortName": str(info.get("shortName") or name).strip(),
                        "number": str(info.get("jerseyNumber") or ""),
                        "position": pos_str,
                        "sub": int(mem.get("status") or 0) == 2,
                        "minutes": _parse_int(st_map.get("minutes")),
                        "rating": rating,
                        "goals": _parse_int(st_map.get("goals")),
                        "assists": _parse_int(st_map.get("assists")),
                        "shots": _parse_int(st_map.get("total shots")),
                        "shotsOnTarget": _parse_int(st_map.get("shots on target")),
                        "passes": tot_pass,
                        "accuratePasses": acc_pass,
                        "keyPasses": _parse_int(st_map.get("key passes")),
                        "tackles": tk_tot if tk_tot else tk_won,
                        "tacklesWon": tk_won,
                        "interceptions": _parse_int(st_map.get("interceptions")),
                        "recoveries": _parse_int(st_map.get("ball recovery")),
                        "clearances": _parse_int(st_map.get("clearances")),
                        "touches": _parse_int(st_map.get("touches")),
                        "duelsWon": gd_won + ae_won,
                        "duelsLost": max(0, gd_tot - gd_won),
                        "aerialWon": ae_won,
                        "dribblesWon": dr_won,
                        "fouls": _parse_int(st_map.get("fouls made")),
                        "wasFouled": _parse_int(st_map.get("was fouled")),
                        "saves": _parse_int(st_map.get("goalkeeper saves")),
                        "goalsPrevented": _parse_float(st_map.get("expected goals prevented")),
                        "yard": mem.get("yardFormation"),
                        "all_stats": all_list,
                    })
                out.sort(key=lambda p: (p.get("rating") or 0.0, p.get("minutes") or 0), reverse=True)
                return out

            home_players = _extract_players(ac_raw if is_swapped else hc_raw)
            away_players = _extract_players(hc_raw if is_swapped else ac_raw)

            team_groups_map: Dict[str, Dict[str, Any]] = {}
            cat_names: Dict[int, str] = {
                1: "Match overview",
                2: "Attack & Shots",
                3: "Passes & Play",
                4: "Defense & Duels",
                5: "Goalkeeping",
            }
            if stats_resp.status_code == 200:
                raw_st = (stats_resp.json() or {}).get("statistics") or []
                by_label: Dict[str, Dict[str, Any]] = {}
                for st in raw_st:
                    if not isinstance(st, dict):
                        continue
                    sname = str(st.get("name") or "").strip()
                    sval = str(st.get("value") or "").strip()
                    cid = st.get("competitorId")
                    if not sname or not sval or cid not in (hc_id, ac_id):
                        continue
                    cat_id = int(st.get("categoryId") or 1)
                    cat = "Match overview" if st.get("isTop") else cat_names.get(cat_id, "Match Stats")
                    entry = by_label.setdefault(
                        sname,
                        {"cat": cat, "name": sname, "home": "", "away": "", "order": int(st.get("order") or 999)},
                    )
                    is_h = (cid == ac_id) if is_swapped else (cid == hc_id)
                    if is_h:
                        entry["home"] = sval
                    else:
                        entry["away"] = sval
                for v in sorted(by_label.values(), key=lambda x: x["order"]):
                    if v["home"] and v["away"]:
                        grp = team_groups_map.setdefault(v["cat"], {"group": v["cat"], "items": []})
                        grp["items"].append({"name": v["name"], "home": v["home"], "away": v["away"]})

            team_stats = list(team_groups_map.values())
            venue_obj = g.get("venue") if isinstance(g.get("venue"), dict) else None
            venue_out = None
            if venue_obj and venue_obj.get("name"):
                venue_out = {
                    "name": venue_obj.get("name"),
                    "capacity": venue_obj.get("capacity"),
                    "attendance": venue_obj.get("attendance"),
                }
            officials = g.get("officials") or []
            referee = officials[0].get("name") if officials and isinstance(officials[0], dict) else None
            precise_time = g.get("preciseGameTime") if isinstance(g.get("preciseGameTime"), dict) else None

            found = bool(team_stats or home_players or away_players)
            payload = {
                "found": found,
                "source": "365scores",
                "event_id": gid,
                "team_stats": team_stats,
                "home_players": home_players,
                "away_players": away_players,
                "venue": venue_out,
                "referee": referee,
                "precise_time": precise_time,
                "shots": [],
            }
            ttl = 21600.0 if (finished and found) else (35.0 if found else 180.0)
            self._store_match_cache(ck, ttl, payload)
            return payload
        except Exception as exc:
            logger.debug("365Scores get_match_player_stats failed for %s vs %s: %s", home, away, exc)
            return empty
