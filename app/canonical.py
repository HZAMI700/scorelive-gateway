from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("scorelive.canonical")

# Uncertain cross-provider matches are logged here for audit instead of silently merging.
REVIEW_LOG: List[Dict[str, Any]] = []


@dataclass(frozen=True)
class CanonicalLeagueEntry:
    canonical_id: str
    espn_slug: Optional[str]
    winwin_id: Optional[str]
    name_en: str
    name_ar: str
    country: str
    is_arabic: bool = True
    confidence: float = 1.0


CANONICAL_LEAGUES: tuple[CanonicalLeagueEntry, ...] = (
    CanonicalLeagueEntry("544", "tun.1", "3266", "Tunisian Ligue 1", "الدوري التونسي للمحترفين", "Tunisia"),
    CanonicalLeagueEntry("530", "mar.1", "2639", "Moroccan Botola Pro", "البطولة المغربية الاحترافية إنوي", "Morocco"),
    CanonicalLeagueEntry("519", "egy.1", "1880", "Egyptian Premier League", "الدوري المصري", "Egypt"),
    CanonicalLeagueEntry("536", "ksa.1", "2980", "Saudi Pro League", "دوري روشن السعودي", "Saudi Arabia"),
    CanonicalLeagueEntry("516", "alg.1", "1429", "Algerian Ligue 1", "الدوري الجزائري للمحترفين", "Algeria"),
    CanonicalLeagueEntry("524", "irq.1", "2353", "Iraqi Stars League", "دوري نجوم العراق", "Iraq"),
    CanonicalLeagueEntry("ss_929", "jor.1", "2419", "Jordan Pro League", "الدوري الأردني للمحترفين", "Jordan"),
    CanonicalLeagueEntry("538", "uae.1", "3354", "UAE Pro League", "الدوري الإماراتي للمحترفين", "UAE"),
    CanonicalLeagueEntry("535", "qat.1", "2781", "Qatar Stars League", "دوري نجوم قطر", "Qatar"),
    CanonicalLeagueEntry("529", "kuw.1", "2459", "Kuwait Premier League", "الدوري الكويتي", "Kuwait"),
    CanonicalLeagueEntry("526", "caf.champions", "1286", "CAF Champions League", "دوري أبطال أفريقيا", "Africa"),
    CanonicalLeagueEntry("525", "afc.champions", "1528", "AFC Champions League Elite", "دوري أبطال آسيا للنخبة", "Asia"),
    CanonicalLeagueEntry("42", "uefa.champions", "2001", "UEFA Champions League", "دوري أبطال أوروبا", "Europe", is_arabic=False),
)

_BY_ANY_LEAGUE_ID: Dict[str, CanonicalLeagueEntry] = {}
for _e in CANONICAL_LEAGUES:
    _BY_ANY_LEAGUE_ID[_e.canonical_id.lower()] = _e
    if _e.espn_slug:
        _BY_ANY_LEAGUE_ID[_e.espn_slug.lower()] = _e
    if _e.winwin_id:
        _BY_ANY_LEAGUE_ID[_e.winwin_id] = _e
        _BY_ANY_LEAGUE_ID[f"ww_{_e.winwin_id}"] = _e


def lookup_canonical_league(any_id: str) -> Optional[CanonicalLeagueEntry]:
    return _BY_ANY_LEAGUE_ID.get(str(any_id or "").strip().lower())


def resolve_winwin_league_id(any_id: str) -> str:
    entry = lookup_canonical_league(any_id)
    if entry and entry.winwin_id:
        return entry.winwin_id
    s = str(any_id or "").strip()
    return s[3:] if s.startswith("ww_") else s


def resolve_canonical_league_id(any_id: str) -> str:
    entry = lookup_canonical_league(any_id)
    if entry:
        return entry.canonical_id
    return str(any_id or "").strip()


_AR_DIACRITICS = re.compile(r"[\u064B-\u065F\u0670\u0640]")
_CORP_TOKENS = re.compile(
    r"\b(fc|cf|sc|ac|as|cd|ud|rc|rcd|afc|ssc|us|mc|cr|cs|es|js|club|sportif|sportive|riyadi|رياضي|نادي|فريق)\b"
)


def normalize_multilang_name(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return ""
    s = _AR_DIACRITICS.sub("", s)
    s = (
        s.replace("أ", "ا")
        .replace("إ", "ا")
        .replace("آ", "ا")
        .replace("ة", "ه")
        .replace("ى", "ي")
        .replace("ؤ", "و")
        .replace("ئ", "ي")
    )
    # Strip Latin accents (e.g. Espérance -> esperance)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower()
    s = _CORP_TOKENS.sub(" ", s)
    s = re.sub(r"[^\w\s\u0600-\u06FF]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# Multilingual alias groups mapping AR / FR / EN club names to one canonical key
_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("esperance de tunis", "esperance tunis", "es tunis", "الترجي التونسي", "الترجي الرياضي التونسي", "الترجي"),
    ("club africain", "النادي الافريقي", "الافريقي"),
    ("etoile du sahel", "etoile sportive du sahel", "es sahel", "النجم الساحلي", "النجم الرياضي الساحلي"),
    ("cs sfaxien", "النادي الصفاقسي", "الصفاقسي"),
    ("us ben guerdane", "اتحاد بنقردان", "الاتحاد الرياضي ببنقردان"),
    ("stade tunisien", "الملعب التونسي"),
    ("us monastir", "الاتحاد المنستيري"),
    ("wydad ac", "wydad casablanca", "الوداد الرياضي", "الوداد البيضاوي", "الوداد"),
    ("raja casablanca", "raja club athletic", "الرجاء الرياضي", "الرجاء البيضاوي", "الرجاء"),
    ("as far", "far rabat", "الجيش الملكي"),
    ("rs berkane", "renaissance berkane", "نهضه بركان", "النهضه البركانيه"),
    ("fath union sport", "fus rabat", "الفتح الرباطي"),
    ("al ahly", "al ahly cairo", "الاهلي المصري", "الاهلي"),
    ("zamalek", "الزمالك"),
    ("pyramids", "بيراميدز"),
    ("al masry", "المصري", "المصري البورسعيدي"),
    ("al hilal", "al hilal riyadh", "الهلال السعودي", "الهلال"),
    ("al nassr", "النصر السعودي", "النصر"),
    ("al ittihad", "al ittihad jeddah", "الاتحاد السعودي", "الاتحاد"),
    ("al ahli jeddah", "al ahli saudi", "الاهلي السعودي"),
    ("al shabab", "الشباب السعودي"),
    ("al qadisiyah", "al qadsiah", "القادسيه السعودي", "القادسيه"),
    ("mc alger", "مولوديه الجزائر"),
    ("usm alger", "اتحاد الجزائر", "اتحاد العاصمه"),
    ("cr belouizdad", "شباب بلوزداد"),
    ("js kabylie", "شبيبه القبائل"),
    ("mamelodi sundowns", "ماميلودي صن داونز", "صن داونز"),
    ("orlando pirates", "اورلاندو بايرتس"),
)

_CANONICAL_TEAM_ALIAS: Dict[str, str] = {}
for _grp in _ALIAS_GROUPS:
    _root = _grp[0]
    for _variant in _grp:
        _CANONICAL_TEAM_ALIAS[normalize_multilang_name(_variant)] = _root


def canonical_team_key(name: str) -> str:
    n = normalize_multilang_name(name)
    return _CANONICAL_TEAM_ALIAS.get(n, n)


def record_uncertain_match(
    *,
    entity_type: str,
    provider_a: str,
    id_a: str,
    name_a: str,
    provider_b: str,
    id_b: str,
    name_b: str,
    reason: str,
) -> None:
    if len(REVIEW_LOG) > 500:
        REVIEW_LOG.pop(0)
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "entity_type": entity_type,
        "provider_a": provider_a,
        "id_a": id_a,
        "name_a": name_a,
        "provider_b": provider_b,
        "id_b": id_b,
        "name_b": name_b,
        "reason": reason,
    }
    REVIEW_LOG.append(entry)
    logger.info("Canonical review needed (%s): %s vs %s (%s)", entity_type, name_a, name_b, reason)


def merge_field(
    existing: Any,
    incoming: Any,
    *,
    incoming_source: str,
    existing_source: Optional[str] = None,
    prefer_incoming: bool = False,
) -> tuple[Any, Optional[str], str]:
    """Never overwrite a filled field with an empty one; tracks source and updated_at."""
    now_iso = datetime.now(timezone.utc).isoformat()
    has_existing = existing is not None and existing != "" and existing != []
    has_incoming = incoming is not None and incoming != "" and incoming != []
    if not has_incoming:
        return existing, existing_source, now_iso
    if not has_existing or prefer_incoming:
        return incoming, incoming_source, now_iso
    return existing, existing_source, now_iso
