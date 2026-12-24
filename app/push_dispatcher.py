"""Free 100% server-side FCM push dispatcher for ScoreLive (runs on Render).

Eliminates the need for Firebase Blaze / Cloud Functions:
- Uses `firebase-admin` (FCM is 100% free & unlimited; Firestore Spark gives
  50K reads/day & 20K writes/day).
- Hooks directly into Render's existing 10s live snapshot loop (6x faster than
  a 1-minute Cloud Function schedule!).
- Supports ONLY the 6 approved events:
    match_start, goal (with assist bundled in SAME message), assist (coupled
    preference/player trigger), red_card, half_time, match_over
  plus VAR cancelled-goal & scorer/assist correction updates reusing the exact
  same `collapse_tag` (Android `tag` / APNs `apns-collapse-id`).
- Reads `FIREBASE_SERVICE_ACCOUNT_JSON` (raw JSON or base64) or
  `GOOGLE_APPLICATION_CREDENTIALS` strictly from environment variables.
  Zero secrets in code or logs; gracefully disables when unset.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
import re
import time
import unicodedata
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("scorelive.push")

ALLOWED_EVENTS = ("match_start", "goal", "assist", "red_card", "half_time", "match_over")
ANDROID_CHANNEL_ID = "scorelive_match_events"


def norm_person(raw: Optional[str]) -> str:
    s = unicodedata.normalize("NFD", str(raw or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub(r"[^a-z0-9\u0600-\u06ff]+", "_", s)
    return s.strip("_")


_TEAM_AR_EN_ALIASES: Dict[str, str] = {
    "النادي الصفاقسي": "cs sfaxien",
    "الصفاقسي": "cs sfaxien",
    "الترجي الرياضي التونسي": "esperance tunis",
    "الترجي التونسي": "esperance tunis",
    "الترجي": "esperance tunis",
    "النادي الإفريقي": "club africain",
    "النادي الافريقي": "club africain",
    "الإفريقي": "club africain",
    "الافريقي": "club africain",
    "النجم الرياضي الساحلي": "etoile sahel",
    "النجم الساحلي": "etoile sahel",
    "الأولمبي الباجي": "olympique beja",
    "الاولمبي الباجي": "olympique beja",
    "الملعب التونسي": "stade tunisien",
    "الاتحاد المنستيري": "us monastir",
    "النادي البنزرتي": "ca bizertin",
    "الأهلي": "al ahly",
    "الاهلي": "al ahly",
    "الأهلي المصري": "al ahly",
    "الزمالك": "zamalek",
    "بيراميدز": "pyramids",
    "الوداد الرياضي": "wydad casablanca",
    "الوداد": "wydad casablanca",
    "الرجاء الرياضي": "raja casablanca",
    "الرجاء": "raja casablanca",
    "الجيش الملكي": "as far rabat",
    "نهضة بركان": "rs berkane",
    "الهلال": "al hilal",
    "النصر": "al nassr",
    "الاتحاد": "al ittihad",
    "مولودية الجزائر": "mc alger",
    "شباب بلوزداد": "cr belouizdad",
    "اتحاد العاصمة": "usm alger",
    "شبيبة القبائل": "js kabylie",
    "برشلونة": "barcelona",
    "ريال مدريد": "real madrid",
    "مانشستر سيتي": "manchester city",
    "مانشستر يونايتد": "manchester united",
    "ليفربول": "liverpool",
    "أرسنال": "arsenal",
    "ارسنال": "arsenal",
    "تشيلسي": "chelsea",
    "توتنهام": "tottenham",
    "بايرن ميونخ": "bayern munich",
    "باريس سان جيرمان": "paris saint germain",
    "إنتر ميلان": "inter milan",
    "يوفنتوس": "juventus",
    "ميلان": "ac milan",
}

_TEAM_STOP_RE = re.compile(
    r"\b(fc|sc|cf|cs|ac|as|us|ca|es|cd|ud|rc|rcd|afc|ssc|fk|sk|bk|ik|club|sporting|sportif|sportive|olympique|de|el|al|the|st|fs|t)\b"
)


def norm_team_key(raw: Optional[str]) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    if txt.startswith("fs_t_"):
        txt = txt[5:].replace("_", " ")
    # Normalize Arabic diacritics & alif/ta variants
    txt = re.sub(r"[\u064B-\u065F\u0670\u0640]", "", txt)
    mapped = _TEAM_AR_EN_ALIASES.get(txt)
    if mapped:
        txt = mapped
    else:
        for ar_k, en_v in _TEAM_AR_EN_ALIASES.items():
            if ar_k in txt:
                txt = en_v
                break
    s = unicodedata.normalize("NFD", txt)
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub(r"[^a-z0-9\u0600-\u06ff\s]+", " ", s)
    core = re.sub(r"\s+", " ", _TEAM_STOP_RE.sub(" ", s)).strip()
    out = core if len(core) >= 3 else re.sub(r"\s+", " ", s).strip()
    return out.replace(" ", "")


def same_team_key(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) >= 5 and len(b) >= 5 and (a in b or b in a):
        return True
    return False


def parse_minute(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        return max(0, int(round(raw)))
    m = re.search(r"(\d+)", str(raw or ""))
    return int(m.group(1)) if m else 0


def map_status(raw_status: Any) -> str:
    if isinstance(raw_status, dict):
        if raw_status.get("cancelled"):
            return "cancelled"
        if raw_status.get("finished"):
            return "finished"
        raw_m = str(raw_status.get("minute") or raw_status.get("raw") or "").lower().strip()
        if raw_m in ("ht", "halftime", "half time", "half-time", "استراحة"):
            return "ht"
        if raw_status.get("live"):
            return "live"
        if raw_status.get("started"):
            return "live"
        return "upcoming"
    s = str(raw_status or "").lower().strip()
    if s in ("ht", "halftime", "half_time", "half-time"):
        return "ht"
    if s in ("finished", "ft", "final", "aet", "pen"):
        return "finished"
    if s in ("live", "in_progress", "1h", "2h", "et"):
        return "live"
    if s in ("cancelled", "canceled", "postponed"):
        return "cancelled"
    return "upcoming"


def build_event_key(
    kind: str,
    is_home: bool,
    minute: int,
    player_name: str,
    index_fallback: int = 0,
) -> str:
    side = "h" if is_home else "a"
    pn = norm_person(player_name) or f"idx{index_fallback}"
    prefix = "g" if kind == "goal" else "r"
    return f"{prefix}_{side}_{minute}_{pn}"


def _goal_slot_sig(g: Dict[str, Any]) -> str:
    return f"{'h' if g.get('isHome') else 'a'}:{g.get('minute', 0)}:{'og' if g.get('isOwnGoal') else 'n'}"


@dataclass
class MatchSnapshot:
    match_id: str
    league_name: str
    home_team_id: str
    away_team_id: str
    home_team_name: str
    away_team_name: str
    home_score: int
    away_score: int
    status: str
    minute: int
    goals: List[Dict[str, Any]] = field(default_factory=list)
    red_cards: List[Dict[str, Any]] = field(default_factory=list)
    emitted_keys: List[str] = field(default_factory=list)
    updated_at_ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "matchId": self.match_id,
            "leagueName": self.league_name,
            "homeTeamId": self.home_team_id,
            "awayTeamId": self.away_team_id,
            "homeTeamName": self.home_team_name,
            "awayTeamName": self.away_team_name,
            "homeScore": self.home_score,
            "awayScore": self.away_score,
            "status": self.status,
            "minute": self.minute,
            "goals": self.goals,
            "redCards": self.red_cards,
            "emittedKeys": self.emitted_keys,
            "updatedAtMs": self.updated_at_ms,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "MatchSnapshot":
        return cls(
            match_id=str(d.get("matchId") or ""),
            league_name=str(d.get("leagueName") or ""),
            home_team_id=str(d.get("homeTeamId") or ""),
            away_team_id=str(d.get("awayTeamId") or ""),
            home_team_name=str(d.get("homeTeamName") or "Home"),
            away_team_name=str(d.get("awayTeamName") or "Away"),
            home_score=int(d.get("homeScore") or 0),
            away_score=int(d.get("awayScore") or 0),
            status=str(d.get("status") or "upcoming"),
            minute=int(d.get("minute") or 0),
            goals=list(d.get("goals") or []),
            red_cards=list(d.get("redCards") or []),
            emitted_keys=list(d.get("emittedKeys") or []),
            updated_at_ms=int(d.get("updatedAtMs") or 0),
        )


def diff_match_events(
    prev: Optional[MatchSnapshot],
    nxt: MatchSnapshot,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Pure state-diff engine matching `functions/src/eventEngine.ts`."""
    emitted: Set[str] = set(prev.emitted_keys if prev else [])
    events: List[Dict[str, Any]] = []

    def emit_once(ev: Dict[str, Any]) -> None:
        ek = ev["eventKey"]
        if ek in emitted:
            return
        emitted.add(ek)
        events.append(ev)

    base = {
        "matchId": nxt.match_id,
        "leagueName": nxt.league_name,
        "homeTeamId": nxt.home_team_id,
        "awayTeamId": nxt.away_team_id,
        "homeTeamName": nxt.home_team_name,
        "awayTeamName": nxt.away_team_name,
    }

    # 1. Match Start
    if nxt.status == "live" and (prev is None or prev.status == "upcoming") and "match_start" not in emitted:
        is_transition = prev is not None and prev.status == "upcoming"
        is_early = prev is None and nxt.minute <= 5
        if is_transition or is_early:
            emit_once({
                **base,
                "eventKey": "match_start",
                "collapseTag": f"status:{nxt.match_id}:start",
                "type": "match_start",
                "revision": 1,
                "homeScore": nxt.home_score,
                "awayScore": nxt.away_score,
                "minute": nxt.minute,
            })
        else:
            emitted.add("match_start")

    # 2. Half Time
    if nxt.status == "ht" and (prev is None or prev.status != "ht"):
        emit_once({
            **base,
            "eventKey": "half_time",
            "collapseTag": f"status:{nxt.match_id}:ht",
            "type": "half_time",
            "revision": 1,
            "homeScore": nxt.home_score,
            "awayScore": nxt.away_score,
            "minute": 45,
        })

    # 3. Match Over
    if nxt.status == "finished" and (prev is None or prev.status != "finished"):
        emit_once({
            **base,
            "eventKey": "match_over",
            "collapseTag": f"status:{nxt.match_id}:ft",
            "type": "match_over",
            "revision": 1,
            "homeScore": nxt.home_score,
            "awayScore": nxt.away_score,
            "minute": nxt.minute or 90,
        })

    # 4. Goals (bundling Assist in the SAME message) + VAR cancel + correction
    prev_goals = prev.goals if prev else []
    next_goals = nxt.goals or []
    prev_by_key = {str(g.get("key") or ""): g for g in prev_goals}
    next_by_key = {str(g.get("key") or ""): g for g in next_goals}
    prev_by_slot = {_goal_slot_sig(g): g for g in prev_goals}
    handled_prev: Set[str] = set()

    for g in next_goals:
        gk = str(g.get("key") or "")
        exact = prev_by_key.get(gk)
        if exact is not None:
            handled_prev.add(gk)
            assist_changed = (
                norm_person(exact.get("assistPlayerName")) != norm_person(g.get("assistPlayerName"))
                or str(exact.get("assistPlayerId") or "") != str(g.get("assistPlayerId") or "")
            )
            if assist_changed and g.get("assistPlayerName"):
                emit_once({
                    **base,
                    "eventKey": f"goal_upd:{gk}:{norm_person(g.get('assistPlayerName'))}",
                    "collapseTag": f"goal:{nxt.match_id}:{gk}",
                    "type": "goal",
                    "correction": "updated",
                    "revision": 2,
                    "homeScore": int(g.get("homeScoreAfter", nxt.home_score)),
                    "awayScore": int(g.get("awayScoreAfter", nxt.away_score)),
                    "minute": int(g.get("minute") or nxt.minute),
                    "teamId": str(g.get("teamId") or ""),
                    "playerId": g.get("playerId"),
                    "playerName": g.get("playerName"),
                    "assistPlayerId": g.get("assistPlayerId"),
                    "assistPlayerName": g.get("assistPlayerName"),
                    "isOwnGoal": bool(g.get("isOwnGoal")),
                    "isPenalty": bool(g.get("isPenalty")),
                })
            continue

        slot_prev = prev_by_slot.get(_goal_slot_sig(g))
        if slot_prev is not None and str(slot_prev.get("key") or "") not in next_by_key:
            spk = str(slot_prev.get("key") or "")
            handled_prev.add(spk)
            emit_once({
                **base,
                "eventKey": f"goal_upd:{spk}:{norm_person(g.get('playerName'))}:{norm_person(g.get('assistPlayerName'))}",
                "collapseTag": f"goal:{nxt.match_id}:{spk}",
                "type": "goal",
                "correction": "updated",
                "revision": 2,
                "homeScore": int(g.get("homeScoreAfter", nxt.home_score)),
                "awayScore": int(g.get("awayScoreAfter", nxt.away_score)),
                "minute": int(g.get("minute") or nxt.minute),
                "teamId": str(g.get("teamId") or ""),
                "playerId": g.get("playerId"),
                "playerName": g.get("playerName"),
                "assistPlayerId": g.get("assistPlayerId"),
                "assistPlayerName": g.get("assistPlayerName"),
                "isOwnGoal": bool(g.get("isOwnGoal")),
                "isPenalty": bool(g.get("isPenalty")),
            })
            continue

        emit_once({
            **base,
            "eventKey": f"goal:{gk}",
            "collapseTag": f"goal:{nxt.match_id}:{gk}",
            "type": "goal",
            "revision": 1,
            "homeScore": int(g.get("homeScoreAfter", nxt.home_score)),
            "awayScore": int(g.get("awayScoreAfter", nxt.away_score)),
            "minute": int(g.get("minute") or nxt.minute),
            "teamId": str(g.get("teamId") or ""),
            "playerId": g.get("playerId"),
            "playerName": g.get("playerName"),
            "assistPlayerId": g.get("assistPlayerId"),
            "assistPlayerName": g.get("assistPlayerName"),
            "isOwnGoal": bool(g.get("isOwnGoal")),
            "isPenalty": bool(g.get("isPenalty")),
        })

    # Cancelled / VAR-disallowed goals
    for old_g in prev_goals:
        ok = str(old_g.get("key") or "")
        if ok in handled_prev or ok in next_by_key:
            continue
        emit_once({
            **base,
            "eventKey": f"goal_cancelled:{ok}",
            "collapseTag": f"goal:{nxt.match_id}:{ok}",
            "type": "goal",
            "correction": "cancelled",
            "revision": 3,
            "homeScore": nxt.home_score,
            "awayScore": nxt.away_score,
            "minute": int(old_g.get("minute") or nxt.minute),
            "teamId": str(old_g.get("teamId") or ""),
            "playerId": old_g.get("playerId"),
            "playerName": old_g.get("playerName"),
            "assistPlayerId": old_g.get("assistPlayerId"),
            "assistPlayerName": old_g.get("assistPlayerName"),
        })

    # Score-only fallback (when itemized goal events aren't available yet)
    if prev is not None and len(next_goals) == len(prev_goals):
        if nxt.home_score > prev.home_score:
            k = f"score_h_{nxt.home_score}"
            emit_once({
                **base,
                "eventKey": k,
                "collapseTag": f"goal:{nxt.match_id}:{k}",
                "type": "goal",
                "revision": 1,
                "homeScore": nxt.home_score,
                "awayScore": nxt.away_score,
                "minute": nxt.minute,
                "teamId": nxt.home_team_id,
            })
        if nxt.away_score > prev.away_score:
            k = f"score_a_{nxt.away_score}"
            emit_once({
                **base,
                "eventKey": k,
                "collapseTag": f"goal:{nxt.match_id}:{k}",
                "type": "goal",
                "revision": 1,
                "homeScore": nxt.home_score,
                "awayScore": nxt.away_score,
                "minute": nxt.minute,
                "teamId": nxt.away_team_id,
            })
        if nxt.home_score < prev.home_score or nxt.away_score < prev.away_score:
            k = f"score_drop_{nxt.home_score}_{nxt.away_score}"
            emit_once({
                **base,
                "eventKey": k,
                "collapseTag": f"score:{nxt.match_id}:correction",
                "type": "goal",
                "correction": "cancelled",
                "revision": 3,
                "homeScore": nxt.home_score,
                "awayScore": nxt.away_score,
                "minute": nxt.minute,
            })

    # 5. Red Cards
    prev_red_keys = {str(r.get("key") or "") for r in (prev.red_cards if prev else [])}
    for r in nxt.red_cards or []:
        rk = str(r.get("key") or "")
        if rk in prev_red_keys:
            continue
        emit_once({
            **base,
            "eventKey": f"red:{rk}",
            "collapseTag": f"red:{nxt.match_id}:{rk}",
            "type": "red_card",
            "revision": 1,
            "homeScore": nxt.home_score,
            "awayScore": nxt.away_score,
            "minute": int(r.get("minute") or nxt.minute),
            "teamId": str(r.get("teamId") or ""),
            "playerId": r.get("playerId"),
            "playerName": r.get("playerName"),
        })

    return events, sorted(emitted)


def should_notify_device(sub: Dict[str, Any], ev: Dict[str, Any]) -> bool:
    if sub.get("notificationsEnabled") is False:
        return False
    tokens = sub.get("tokens") or []
    if not tokens:
        return False

    team_ids = set(str(x) for x in (sub.get("teamIds") or []))
    team_name_keys = [
        k for k in (norm_team_key(x) for x in (sub.get("teamNames") or [])) if k
    ]
    # Also derive name keys from `fs_t_*` IDs if stored in teamIds
    for tid in team_ids:
        if tid.startswith("fs_t_"):
            tk = norm_team_key(tid)
            if tk:
                team_name_keys.append(tk)

    player_ids = set(str(x) for x in (sub.get("playerIds") or []))
    player_name_keys = {
        k for k in (norm_person(x) for x in (sub.get("playerNames") or [])) if k
    }

    home_id = str(ev.get("homeTeamId") or "")
    away_id = str(ev.get("awayTeamId") or "")
    home_nk = norm_team_key(ev.get("homeTeamName"))
    away_nk = norm_team_key(ev.get("awayTeamName"))

    follows_home = (home_id in team_ids) or (
        bool(home_nk) and any(same_team_key(home_nk, k) for k in team_name_keys)
    )
    follows_away = (away_id in team_ids) or (
        bool(away_nk) and any(same_team_key(away_nk, k) for k in team_name_keys)
    )
    pid = str(ev.get("playerId") or "")
    aid = str(ev.get("assistPlayerId") or "")
    p_nk = norm_person(ev.get("playerName"))
    a_nk = norm_person(ev.get("assistPlayerName"))
    follows_scorer = bool((pid and pid in player_ids) or (p_nk and p_nk in player_name_keys))
    follows_assister = bool((aid and aid in player_ids) or (a_nk and a_nk in player_name_keys))

    if not (follows_home or follows_away or follows_scorer or follows_assister):
        return False

    prefs = sub.get("eventPrefs") or {}

    def enabled(k: str) -> bool:
        return prefs.get(k, True) is not False

    ev_type = str(ev.get("type") or "")
    if ev_type == "goal":
        if ev.get("correction") in ("cancelled", "updated"):
            return enabled("goal") or (follows_assister and enabled("assist"))
        if enabled("goal"):
            return True
        if ev.get("assistPlayerName") and enabled("assist") and (
            follows_assister or follows_home or follows_away
        ):
            return True
        return False
    return enabled(ev_type)


def select_unique_recipients(
    subs: List[Dict[str, Any]],
    ev: Dict[str, Any],
    already_sent_keys: Optional[Set[str]] = None,
) -> List[Dict[str, str]]:
    sent_set = already_sent_keys or set()
    seen_uids: Set[str] = set()
    seen_tokens: Set[str] = set()
    out: List[Dict[str, str]] = []

    for sub in subs:
        uid = str(sub.get("uid") or "")
        if not uid or uid in seen_uids:
            continue
        if not should_notify_device(sub, ev):
            continue
        sent_key = f"{uid}:{ev['matchId']}:{ev['eventKey']}"
        if sent_key in sent_set:
            continue
        seen_uids.add(uid)
        loc = str(sub.get("localeCode") or "en")
        locale = loc if loc in ("ar", "fr") else "en"
        for tok in sub.get("tokens") or []:
            tok_s = str(tok or "").strip()
            if not tok_s or tok_s in seen_tokens:
                continue
            seen_tokens.add(tok_s)
            out.append({"uid": uid, "token": tok_s, "localeCode": locale, "sentKey": sent_key})
    return out


def render_push_payload(ev: Dict[str, Any], locale: str = "en") -> Dict[str, Any]:
    score = f"{ev['homeScore']} - {ev['awayScore']}"
    matchup = f"{ev['homeTeamName']} {score} {ev['awayTeamName']}"
    minute = int(ev.get("minute") or 0)
    min_tag = f"{minute}'" if minute > 0 else ""
    league = str(ev.get("leagueName") or "")
    ev_type = str(ev.get("type") or "")
    corr = ev.get("correction")

    title = matchup
    body = league

    if ev_type == "match_start":
        title = (
            f"بداية المباراة • {ev['homeTeamName']} × {ev['awayTeamName']}"
            if locale == "ar"
            else f"Coup d'envoi • {ev['homeTeamName']} - {ev['awayTeamName']}"
            if locale == "fr"
            else f"Kick-off • {ev['homeTeamName']} vs {ev['awayTeamName']}"
        )
        body = league
    elif ev_type == "half_time":
        title = (
            f"استراحة الشوطين • {matchup}"
            if locale == "ar"
            else f"Mi-temps • {matchup}"
            if locale == "fr"
            else f"Half Time • {matchup}"
        )
    elif ev_type == "match_over":
        title = (
            f"نهاية المباراة • {matchup}"
            if locale == "ar"
            else f"Fin du match • {matchup}"
            if locale == "fr"
            else f"Full Time • {matchup}"
        )
    elif ev_type == "red_card":
        who = str(ev.get("playerName") or "")
        title = (
            f"بطاقة حمراء {min_tag} • {who}"
            if locale == "ar"
            else f"Carton rouge {min_tag} • {who}"
            if locale == "fr"
            else f"Red Card {min_tag} • {who}"
        )
        body = matchup
    elif ev_type == "goal":
        if corr == "cancelled":
            title = (
                f"إلغاء هدف (VAR) • {matchup}"
                if locale == "ar"
                else f"But annulé (VAR) • {matchup}"
                if locale == "fr"
                else f"Goal Disallowed (VAR) • {matchup}"
            )
            p_name = str(ev.get("playerName") or "")
            if p_name:
                body = (
                    f"تم إلغاء هدف {p_name} ({min_tag})"
                    if locale == "ar"
                    else f"But de {p_name} annulé ({min_tag})"
                    if locale == "fr"
                    else f"{p_name}'s {min_tag} goal was ruled out"
                )
        else:
            prefix = (
                ("تصحيح هدف" if locale == "ar" else "Mise à jour du but" if locale == "fr" else "Goal Updated")
                if corr == "updated"
                else ("هدف!" if locale == "ar" else "BUT !" if locale == "fr" else "GOAL!")
            )
            scorer = str(ev.get("playerName") or "")
            tag_sfx = " (OG)" if ev.get("isOwnGoal") else " (Pen)" if ev.get("isPenalty") else ""
            assist_name = str(ev.get("assistPlayerName") or "").strip()
            assist_part = ""
            if assist_name:
                assist_part = (
                    f" • صناعة: {assist_name}"
                    if locale == "ar"
                    else f" • Passe: {assist_name}"
                    if locale == "fr"
                    else f" • Assist: {assist_name}"
                )
            title = re.sub(r"\s+", " ", f"{prefix} {min_tag} • {matchup}").strip()
            body = f"{scorer}{tag_sfx}{assist_part}" if scorer else league

    collapse = str(ev.get("collapseTag") or f"match:{ev['matchId']}")
    return {
        "title": title,
        "body": body,
        "androidTag": collapse,
        "apnsCollapseId": collapse[:64],
        "data": {
            "eventType": ev_type,
            "correction": str(corr or ""),
            "revision": str(ev.get("revision", 1)),
            "matchId": str(ev["matchId"]),
            "route": f"/match/{ev['matchId']}",
            "homeTeamId": str(ev.get("homeTeamId") or ""),
            "awayTeamId": str(ev.get("awayTeamId") or ""),
            "homeScore": str(ev["homeScore"]),
            "awayScore": str(ev["awayScore"]),
            "tag": collapse,
            "eventKey": str(ev["eventKey"]),
        },
    }


def _load_service_account_dict() -> Optional[Dict[str, Any]]:
    raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw:
        if raw.startswith("{"):
            return json.loads(raw)
        decoded = base64.b64decode(raw).decode("utf-8")
        return json.loads(decoded)
    return None


class FirebasePushDispatcher:
    """Free FCM + Firestore Spark dispatcher embedded in Render's 10s live loop."""

    def __init__(
        self,
        event_fetcher: Optional[Callable[[str, str, str], Awaitable[Dict[str, Any]]]] = None,
    ) -> None:
        self._event_fetcher = event_fetcher
        self._enabled = False
        self._init_error: Optional[str] = None
        self._project_id: Optional[str] = None
        self._db: Any = None
        self._messaging: Any = None
        self._firestore_mod: Any = None
        self._ram_states: Dict[str, MatchSnapshot] = {}
        self._cached_subs: List[Dict[str, Any]] = []
        self._cached_subs_ts: float = 0.0
        self._last_run_at: Optional[str] = None
        self._last_sent_count: int = 0
        self._total_sent_count: int = 0
        self._last_error: Optional[str] = None
        self._running = False

    def start(self) -> None:
        try:
            sa_dict = _load_service_account_dict()
            gac_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
            if not sa_dict and not (gac_path and os.path.isfile(gac_path)):
                self._enabled = False
                self._init_error = "FIREBASE_SERVICE_ACCOUNT_JSON not configured"
                logger.info("Push dispatcher disabled (no FIREBASE_SERVICE_ACCOUNT_JSON set).")
                return

            import firebase_admin
            from firebase_admin import credentials, firestore, messaging

            if not firebase_admin._apps:
                cred = credentials.Certificate(sa_dict) if sa_dict else credentials.Certificate(gac_path)
                firebase_admin.initialize_app(cred)
            self._db = firestore.client()
            self._messaging = messaging
            self._firestore_mod = firestore
            self._project_id = (sa_dict or {}).get("project_id") or os.environ.get("GCLOUD_PROJECT") or "scorelive-aa7ee"
            self._enabled = True
            self._init_error = None
            logger.info("Push dispatcher ENABLED (free Render+FCM mode) for project=%s", self._project_id)
        except Exception as exc:
            self._enabled = False
            self._init_error = type(exc).__name__
            logger.warning("Push dispatcher init failed (%s)", type(exc).__name__)

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "mode": "render_free_fcm",
            "projectId": self._project_id,
            "subscribedDevicesCached": len(self._cached_subs),
            "trackedMatches": len(self._ram_states),
            "lastRunAt": self._last_run_at,
            "lastSentCount": self._last_sent_count,
            "totalSentCount": self._total_sent_count,
            "initNote": self._init_error,
            "lastError": self._last_error,
        }

    def _fetch_devices_sync(self) -> List[Dict[str, Any]]:
        docs = self._db.collection("devices").where("notificationsEnabled", "==", True).stream()
        out: List[Dict[str, Any]] = []
        for doc in docs:
            d = doc.to_dict() or {}
            tokens = [str(t) for t in (d.get("tokens") or []) if t]
            if not tokens:
                continue
            out.append({
                "uid": doc.id,
                "tokens": tokens,
                "teamIds": [str(x) for x in (d.get("teamIds") or [])],
                "teamNames": [str(x) for x in (d.get("teamNames") or []) if x],
                "playerIds": [str(x) for x in (d.get("playerIds") or [])],
                "playerNames": [str(x) for x in (d.get("playerNames") or []) if x],
                "leagueIds": [str(x) for x in (d.get("leagueIds") or [])],
                "eventPrefs": dict(d.get("eventPrefs") or {}),
                "localeCode": str(d.get("localeCode") or "en"),
                "notificationsEnabled": d.get("notificationsEnabled", True) is not False,
            })
        return out

    def register_device_sync(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Server-authoritative device registration (bypasses client Anonymous Auth failures)."""
        if not self._enabled or self._db is None:
            return {"ok": False, "error": "push_disabled"}
        device_id = re.sub(r"[^a-zA-Z0-9_:-]", "_", str(payload.get("deviceId") or "").strip())[:120]
        token = str(payload.get("token") or "").strip()
        if not device_id or not token:
            return {"ok": False, "error": "missing_device_or_token"}
        allowed_keys = ("match_start", "goal", "assist", "red_card", "half_time", "match_over")
        raw_prefs = payload.get("eventPrefs") if isinstance(payload.get("eventPrefs"), dict) else {}
        clean_prefs = {k: bool(raw_prefs.get(k, True)) for k in allowed_keys}
        loc = str(payload.get("localeCode") or "en")
        safe_loc = loc if loc in ("ar", "fr") else "en"
        enabled = payload.get("notificationsEnabled", True) is not False
        team_ids = [str(x).strip() for x in (payload.get("teamIds") or []) if str(x).strip()][:200]
        team_names = [str(x).strip() for x in (payload.get("teamNames") or []) if str(x).strip()][:200]
        player_ids = [str(x).strip() for x in (payload.get("playerIds") or []) if str(x).strip()][:200]
        player_names = [str(x).strip() for x in (payload.get("playerNames") or []) if str(x).strip()][:200]
        league_ids = [str(x).strip() for x in (payload.get("leagueIds") or []) if str(x).strip()][:100]
        doc_data = {
            "tokens": [token],
            "teamIds": team_ids,
            "teamNames": team_names,
            "playerIds": player_ids,
            "playerNames": player_names,
            "leagueIds": league_ids,
            "eventPrefs": clean_prefs,
            "localeCode": safe_loc,
            "countryCode": str(payload.get("countryCode") or "")[:4].upper(),
            "notificationsEnabled": enabled,
            "updatedAt": self._firestore_mod.SERVER_TIMESTAMP,
        }
        self._db.collection("devices").document(device_id).set(doc_data, merge=True)
        # Immediately refresh RAM cache so the very next 10s tick sees this device!
        self._cached_subs = self._fetch_devices_sync()
        self._cached_subs_ts = time.monotonic()
        return {
            "ok": True,
            "deviceId": device_id,
            "subscribedDevicesCached": len(self._cached_subs),
            "teamsCount": len(team_ids),
            "teamNamesCount": len(team_names),
        }

    def send_test_push_sync(
        self,
        token: str,
        locale_code: str = "en",
        sample_team: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Sends a real high-priority FCM test notification to verify end-to-end delivery."""
        if not self._enabled or self._messaging is None:
            return {"ok": False, "error": "push_disabled"}
        tok = str(token or "").strip()
        if not tok:
            return {"ok": False, "error": "missing_token"}
        loc = locale_code if locale_code in ("ar", "fr") else "en"
        team_label = (sample_team or "ScoreLive").strip()
        if loc == "ar":
            title = f"اختبار الإشعارات • {team_label}"
            body = "الإشعارات تعمل بنجاح! ستصلك الأهداف والبطاقات ونتائج فرقك المتابعة فوراً."
        elif loc == "fr":
            title = f"Test notification • {team_label}"
            body = "Les notifications fonctionnent ! Vous recevrez les buts et résultats en direct."
        else:
            title = f"Test Notification • {team_label}"
            body = "Push alerts are active! You will receive live goals, red cards & match results."
        messaging = self._messaging
        msg_kwargs: Dict[str, Any] = {
            "notification": messaging.Notification(title=title, body=body),
            "data": {
                "eventType": "test",
                "matchId": "",
                "route": "/",
                "tag": "scorelive_test",
            },
            "android": messaging.AndroidConfig(
                priority="high",
                notification=messaging.AndroidNotification(
                    tag="scorelive_test",
                    channel_id=ANDROID_CHANNEL_ID,
                ),
            ),
            "apns": messaging.APNSConfig(
                headers={"apns-priority": "10"},
                payload=messaging.APNSPayload(aps=messaging.Aps(sound="default")),
            ),
        }
        if ":" in tok:
            msg_kwargs["token"] = tok
        else:
            msg_kwargs["tokens"] = [tok]
        try:
            if "token" in msg_kwargs:
                msg_id = messaging.send(messaging.Message(**msg_kwargs))
                return {"ok": True, "messageId": str(msg_id)}
            msg = messaging.MulticastMessage(
                fids=[tok],
                notification=msg_kwargs["notification"],
                data=msg_kwargs["data"],
                android=msg_kwargs["android"],
                apns=msg_kwargs["apns"],
            )
            resp = messaging.send_each_for_multicast(msg)
            if resp.success_count > 0:
                return {"ok": True, "messageId": "fid_sent"}
            err = resp.responses[0].exception if resp.responses else None
            return {"ok": False, "error": type(err).__name__ if err else "send_failed"}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _get_match_state_sync(self, match_id: str) -> Optional[MatchSnapshot]:
        if match_id in self._ram_states:
            return self._ram_states[match_id]
        doc = self._db.collection("match_states").doc(match_id).get() if hasattr(self._db.collection("match_states"), "doc") else self._db.collection("match_states").document(match_id).get()
        if doc.exists:
            snap = MatchSnapshot.from_dict(doc.to_dict() or {})
            self._ram_states[match_id] = snap
            return snap
        return None

    def _acquire_event_lock_sync(self, match_id: str, ev: Dict[str, Any]) -> bool:
        doc_id = re.sub(r"[^a-zA-Z0-9_:-]", "_", f"{match_id}__{ev['eventKey']}")[:140]
        ref = self._db.collection("sent_events").document(doc_id)

        @self._firestore_mod.transactional
        def _tx_lock(tx: Any) -> bool:
            existing = ref.get(transaction=tx)
            if existing.exists:
                return False
            tx.set(ref, {
                "matchId": match_id,
                "eventKey": ev["eventKey"],
                "type": ev["type"],
                "correction": ev.get("correction"),
                "createdAt": self._firestore_mod.SERVER_TIMESTAMP,
            })
            return True

        return bool(_tx_lock(self._db.transaction()))

    def _send_multicast_sync(self, recipients: List[Dict[str, str]], ev: Dict[str, Any]) -> Tuple[int, Dict[str, List[str]]]:
        by_locale: Dict[str, List[Dict[str, str]]] = {}
        for r in recipients:
            by_locale.setdefault(r["localeCode"], []).append(r)
        sent = 0
        dead_by_uid: Dict[str, List[str]] = {}
        messaging = self._messaging
        for loc, batch_all in by_locale.items():
            rendered = render_push_payload(ev, loc)
            for i in range(0, len(batch_all), 500):
                batch = batch_all[i : i + 500]
                # Auto-route legacy FCM registration tokens (contain ':') vs
                # modern Firebase Installation IDs (FIDs, no ':').
                # Ordering tokens before fids matches firebase-admin response ordering.
                tok_items = [x for x in batch if ":" in x["token"]]
                fid_items = [x for x in batch if ":" not in x["token"]]
                ordered = tok_items + fid_items
                msg_kwargs: Dict[str, Any] = {
                    "notification": messaging.Notification(
                        title=rendered["title"],
                        body=rendered["body"],
                    ),
                    "data": rendered["data"],
                    "android": messaging.AndroidConfig(
                        priority="high",
                        notification=messaging.AndroidNotification(
                            tag=rendered["androidTag"],
                            channel_id=ANDROID_CHANNEL_ID,
                        ),
                    ),
                    "apns": messaging.APNSConfig(
                        headers={
                            "apns-collapse-id": rendered["apnsCollapseId"],
                            "apns-priority": "10",
                        },
                        payload=messaging.APNSPayload(
                            aps=messaging.Aps(sound="default", thread_id=str(ev["matchId"]))
                        ),
                    ),
                }
                if tok_items:
                    msg_kwargs["tokens"] = [x["token"] for x in tok_items]
                if fid_items:
                    msg_kwargs["fids"] = [x["token"] for x in fid_items]
                msg = messaging.MulticastMessage(**msg_kwargs)
                resp = messaging.send_each_for_multicast(msg)
                sent += int(resp.success_count)
                for idx, r in enumerate(resp.responses):
                    if not r.success and r.exception is not None:
                        err_name = type(r.exception).__name__
                        if "Unregistered" in err_name or "InvalidArgument" in err_name or "NotFound" in err_name:
                            owner = ordered[idx]["uid"]
                            dead_by_uid.setdefault(owner, []).append(ordered[idx]["token"])
        return sent, dead_by_uid

    async def process_live_matches(self, matches: List[Dict[str, Any]]) -> int:
        if not self._enabled or self._running or not matches:
            return 0
        self._running = True
        sent_total = 0
        try:
            now_m = time.monotonic()
            # Keep Firestore Spark reads low: cache active devices 15s when idle;
            # force re-read right before dispatching any event so unfollow stops IMMEDIATELY.
            if now_m - self._cached_subs_ts > 15.0:
                self._cached_subs = await asyncio.to_thread(self._fetch_devices_sync)
                self._cached_subs_ts = now_m
            if not self._cached_subs:
                self._last_run_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                self._last_sent_count = 0
                return 0

            watched_teams = {t for s in self._cached_subs for t in s["teamIds"]}
            watched_team_name_keys = [
                k
                for s in self._cached_subs
                for raw_t in [*(s.get("teamNames") or []), *(x for x in s["teamIds"] if x.startswith("fs_t_"))]
                for k in (norm_team_key(raw_t),)
                if k
            ]
            has_watched_players = any(s["playerIds"] or s.get("playerNames") for s in self._cached_subs)

            for m in matches:
                match_id = str(m.get("id") or "").strip()
                if not match_id:
                    continue
                home = m.get("home") or {}
                away = m.get("away") or {}
                home_id = str(home.get("id") or "").strip()
                away_id = str(away.get("id") or "").strip()
                home_name = str(home.get("name") or home.get("shortName") or "Home")
                away_name = str(away.get("name") or away.get("shortName") or "Away")
                home_nk = norm_team_key(home_name)
                away_nk = norm_team_key(away_name)
                team_watched = (
                    home_id in watched_teams
                    or away_id in watched_teams
                    or (bool(home_nk) and any(same_team_key(home_nk, k) for k in watched_team_name_keys))
                    or (bool(away_nk) and any(same_team_key(away_nk, k) for k in watched_team_name_keys))
                )
                if not (team_watched or has_watched_players):
                    continue
                st_raw = m.get("status")
                status = map_status(st_raw)
                if status in ("upcoming", "cancelled"):
                    continue

                prev = await asyncio.to_thread(self._get_match_state_sync, match_id)
                home_score = int(home.get("score") or 0)
                away_score = int(away.get("score") or 0)
                minute = parse_minute(st_raw.get("minute") if isinstance(st_raw, dict) else m.get("minute"))

                goals = list(prev.goals) if prev else []
                red_cards = list(prev.red_cards) if prev else []
                should_fetch_events = (
                    self._event_fetcher is not None
                    and (
                        prev is None
                        or prev.home_score != home_score
                        or prev.away_score != away_score
                        or prev.status != status
                    )
                )
                if should_fetch_events and self._event_fetcher is not None:
                    try:
                        extra = await asyncio.wait_for(
                            self._event_fetcher(match_id, home_name, away_name),
                            timeout=5.0,
                        )
                        raw_ev = extra.get("events") or []
                        if raw_ev:
                            parsed_g: List[Dict[str, Any]] = []
                            parsed_r: List[Dict[str, Any]] = []
                            gi = ri = 0
                            for e in raw_ev:
                                ek = str(e.get("type") or "").lower()
                                is_home = bool(e.get("isHome") or e.get("team") == "home")
                                ev_min = parse_minute(e.get("minute"))
                                p_name = str(e.get("player") or e.get("playerName") or "").strip()
                                if "goal" in ek or ek in ("penalty", "own_goal"):
                                    parsed_g.append({
                                        "key": build_event_key("goal", is_home, ev_min, p_name, gi),
                                        "kind": "goal",
                                        "minute": ev_min,
                                        "teamId": home_id if is_home else away_id,
                                        "isHome": is_home,
                                        "playerId": e.get("playerId"),
                                        "playerName": p_name,
                                        "assistPlayerId": e.get("assistId"),
                                        "assistPlayerName": str(e.get("assist") or e.get("assistName") or "").strip() or None,
                                        "isPenalty": "pen" in ek or bool(e.get("isPenalty")),
                                        "isOwnGoal": "own" in ek or bool(e.get("isOwnGoal")),
                                    })
                                    gi += 1
                                elif "red" in ek:
                                    parsed_r.append({
                                        "key": build_event_key("red_card", is_home, ev_min, p_name, ri),
                                        "kind": "red_card",
                                        "minute": ev_min,
                                        "teamId": home_id if is_home else away_id,
                                        "isHome": is_home,
                                        "playerId": e.get("playerId"),
                                        "playerName": p_name,
                                    })
                                    ri += 1
                            goals = parsed_g
                            red_cards = parsed_r
                    except Exception:
                        pass

                nxt = MatchSnapshot(
                    match_id=match_id,
                    league_name=str(m.get("leagueName") or (m.get("league") or {}).get("name") or ""),
                    home_team_id=home_id,
                    away_team_id=away_id,
                    home_team_name=home_name,
                    away_team_name=away_name,
                    home_score=home_score,
                    away_score=away_score,
                    status=status,
                    minute=minute,
                    goals=goals,
                    red_cards=red_cards,
                    emitted_keys=list(prev.emitted_keys) if prev else [],
                    updated_at_ms=int(time.time() * 1000),
                )

                events, next_keys = diff_match_events(prev, nxt)
                nxt.emitted_keys = next_keys
                self._ram_states[match_id] = nxt

                if prev is None or events or prev.home_score != home_score or prev.away_score != away_score or prev.status != status:
                    await asyncio.to_thread(
                        self._db.collection("match_states").document(match_id).set,
                        nxt.to_dict(),
                        True,
                    )

                if not events:
                    continue

                # Force-fresh devices read right before sending so unfollow stops pushes immediately.
                fresh_subs = await asyncio.to_thread(self._fetch_devices_sync)
                self._cached_subs = fresh_subs
                self._cached_subs_ts = time.monotonic()

                for ev in events:
                    locked = await asyncio.to_thread(self._acquire_event_lock_sync, match_id, ev)
                    if not locked:
                        continue
                    recipients = select_unique_recipients(fresh_subs, ev)
                    if not recipients:
                        continue
                    sent, dead_by_uid = await asyncio.to_thread(self._send_multicast_sync, recipients, ev)
                    sent_total += sent
                    for uid, bad_tokens in dead_by_uid.items():
                        try:
                            await asyncio.to_thread(
                                self._db.collection("devices").document(uid).update,
                                {"tokens": self._firestore_mod.ArrayRemove(bad_tokens)},
                            )
                        except Exception:
                            pass

            self._last_run_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            self._last_sent_count = sent_total
            self._total_sent_count += sent_total
            self._last_error = None
            return sent_total
        except Exception as exc:
            self._last_error = type(exc).__name__
            logger.warning("Push dispatch tick error (%s)", type(exc).__name__)
            return 0
        finally:
            self._running = False
