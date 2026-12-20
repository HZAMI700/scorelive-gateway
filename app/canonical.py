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
    # Arabic & MENA / African / Asian competitions
    CanonicalLeagueEntry("544", "tun.1", "3266", "Tunisian Ligue Professionnelle 1", "الدوري التونسي للمحترفين", "Tunisia"),
    CanonicalLeagueEntry("530", "mar.1", "2639", "Botola Pro Inwi", "البطولة المغربية الاحترافية إنوي", "Morocco"),
    CanonicalLeagueEntry("519", "egy.1", "1880", "Egyptian Premier League", "الدوري المصري الممتاز", "Egypt"),
    CanonicalLeagueEntry("536", "ksa.1", "2980", "Saudi Pro League", "دوري روشن السعودي", "Saudi Arabia"),
    CanonicalLeagueEntry("516", "alg.1", "1429", "Algerian Ligue 1", "الدوري الجزائري للمحترفين", "Algeria"),
    CanonicalLeagueEntry("524", "irq.1", "2353", "Iraq Stars League", "دوري نجوم العراق", "Iraq"),
    CanonicalLeagueEntry("ss_929", "jor.1", "2419", "Jordan Pro League", "الدوري الأردني للمحترفين", "Jordan"),
    CanonicalLeagueEntry("538", "uae.1", "3354", "UAE Pro League", "الدوري الإماراتي للمحترفين", "UAE"),
    CanonicalLeagueEntry("535", "qat.1", "2881", "Qatar Stars League", "دوري نجوم قطر", "Qatar"),
    CanonicalLeagueEntry("529", "kuw.1", "2452", "Kuwait Premier League", "الدوري الكويتي", "Kuwait"),
    CanonicalLeagueEntry("526", "caf.champions", "1286", "CAF Champions League", "دوري أبطال إفريقيا", "Africa"),
    CanonicalLeagueEntry("525", "afc.champions", "1528", "AFC Champions League Elite", "دوري أبطال آسيا للنخبة", "Asia"),
    # European top competitions (WinWin deep player/team stats enrichment in English)
    CanonicalLeagueEntry("42", "uefa.champions", "2001", "UEFA Champions League", "دوري أبطال أوروبا", "Europe", is_arabic=False),
    CanonicalLeagueEntry("73", "uefa.europa", "2012", "UEFA Europa League", "الدوري الأوروبي", "Europe", is_arabic=False),
    CanonicalLeagueEntry("47", "eng.1", "1924", "Premier League", "الدوري الإنجليزي الممتاز", "England", is_arabic=False),
    CanonicalLeagueEntry("87", "esp.1", "3167", "La Liga", "الدوري الإسباني", "Spain", is_arabic=False),
    CanonicalLeagueEntry("55", "ita.1", "2375", "Serie A", "الدوري الإيطالي", "Italy", is_arabic=False),
    CanonicalLeagueEntry("54", "ger.1", "2243", "Bundesliga", "الدوري الألماني", "Germany", is_arabic=False),
    CanonicalLeagueEntry("53", "fra.1", "2188", "Ligue 1", "الدوري الفرنسي", "France", is_arabic=False),
)

WINWIN_STAT_LABELS_EN: Dict[str, str] = {
    "goal_involvements": "Goal Involvements",
    "goals": "Goals",
    "penalty_goals": "Penalty Goals",
    "assists": "Assists",
    "goalAssists": "Assists",
    "bookings": "Yellow & Red Cards",
    "yellowCards": "Yellow Cards",
    "totalRedCards": "Red Cards",
    "own_goals": "Own Goals",
    "fouled": "Fouls Drawn",
    "fouls": "Fouls Committed",
    "totalFoulsConceded": "Fouls Committed",
    "offsides": "Offsides",
    "interceptions": "Interceptions",
    "clean_sheets": "Clean Sheets",
    "cleanSheets": "Clean Sheets",
    "saves": "Saves",
    "savesMade": "Saves",
    "savesMadeFromInsideBox": "Saves Inside Box",
    "goalsConceded": "Goals Conceded",
    "penaltyGoalsConceded": "Penalties Conceded",
    "catches": "Catches",
    "punches": "Punches",
    "gamesPlayed": "Appearances",
    "timePlayed": "Minutes Played",
    "shotsCreated": "Chances Created",
    "recoveries": "Ball Recoveries",
    "totalTackles": "Tackles",
    "tacklesWon": "Tackles Won",
    "tacklesLost": "Tackles Lost",
    "totalShots": "Total Shots",
    "shotsOnTarget": "Shots on Target",
    "shotsOffTarget": "Shots off Target",
    "foulWonPenalty": "Penalties Won",
    "totalBigChancesCreated": "Big Chances Created",
    "totalBigChancesMissed": "Big Chances Missed",
    "totalBigChancesScored": "Big Chances Scored",
    "headedGoals": "Headed Goals",
    "goalsFromInsideBox": "Goals Inside Box",
    "successfulDribbles": "Successful Dribbles",
    "totalPasses": "Total Passes",
    "totalSuccessfulPasses": "Accurate Passes",
    "totalUnsuccessfulPasses": "Inaccurate Passes",
    "successfulLongPasses": "Accurate Long Balls",
    "successfulShortPasses": "Accurate Short Passes",
    "unsuccessfulShortPasses": "Missed Short Passes",
    "forwardPasses": "Forward Passes",
    "successfulPassesOppositionHalf": "Passes in Opp. Half",
    "totalLossesOfPossession": "Possession Lost",
    "keyPasses": "Key Passes",
    "blockedShots": "Blocked Shots",
    "blocks": "Defensive Blocks",
    "totalClearances": "Clearances",
    "duels": "Total Duels",
    "duelsWon": "Duels Won",
    "duelsLost": "Duels Lost",
    "aerialDuels": "Aerial Duels",
    "aerialDuelsWon": "Aerial Duels Won",
    "aerialDuelsLost": "Aerial Duels Lost",
}

WINWIN_STAT_GROUPS_EN: Dict[str, str] = {
    "أبرز الإحصائيات": "Top Stats",
    "الهجوم": "Attack",
    "التمرير وصناعة اللعب": "Passing & Creativity",
    "الدفاع": "Defense",
    "حراسة المرمى": "Goalkeeping",
    "الانضباط والأخطاء": "Discipline",
}


def english_stat_label(key: str, fallback_ar: str = "") -> str:
    if key in WINWIN_STAT_LABELS_EN:
        return WINWIN_STAT_LABELS_EN[key]
    # Humanize camelCase / snake_case key
    cleaned = re.sub(r"([a-z])([A-Z])", r"\1 \2", key or "").replace("_", " ").strip()
    return cleaned.title() if cleaned else fallback_ar


def english_stat_group(ar_group: str) -> str:
    return WINWIN_STAT_GROUPS_EN.get((ar_group or "").strip(), (ar_group or "").strip() or "Stats")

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
    ("ca bizertin", "النادي البنزرتي", "البنزرتي"),
    ("olympique beja", "الاولمبي الباجي"),
    ("as soliman", "مستقبل سليمان"),
    ("egs gafsa", "قوافل قفصه"),
    ("wydad ac", "wydad casablanca", "الوداد الرياضي", "الوداد البيضاوي", "الوداد"),
    ("raja casablanca", "raja club athletic", "الرجاء الرياضي", "الرجاء البيضاوي", "الرجاء"),
    ("as far", "far rabat", "الجيش الملكي"),
    ("rs berkane", "renaissance berkane", "نهضه بركان", "النهضه البركانيه"),
    ("fath union sport", "fus rabat", "الفتح الرباطي"),
    ("mas fes", "maghreb fes", "المغرب الفاسي"),
    ("hassania agadir", "حسنيه اكادير"),
    ("olympic safi", "اولمبيك اسفي"),
    ("ittihad tanger", "اتحاد طنجه"),
    ("al ahly", "al ahly cairo", "الاهلي المصري", "الاهلي"),
    ("zamalek", "الزمالك"),
    ("pyramids", "بيراميدز"),
    ("al masry", "المصري", "المصري البورسعيدي"),
    ("ismaily", "al ismaily", "الاسماعيلي"),
    ("ceramica cleopatra", "سيراميكا كليوباترا"),
    ("smouha", "سموحه"),
    ("enppi", "انبي"),
    ("al ittihad alexandria", "الاتحاد السكندري"),
    ("modern sport", "future", "مودرن سبورت", "فيوتشر"),
    ("zed", "زد"),
    ("national bank of egypt", "bank al ahly", "البنك الاهلي"),
    ("pharco", "فاركو"),
    ("talaea el gaish", "طلائع الجيش"),
    ("el gouna", "الجونه"),
    ("al mokawloon", "المقاولون العرب"),
    ("tersana", "الترسانه"),
    ("al hilal", "al hilal riyadh", "الهلال السعودي", "الهلال"),
    ("al hilal omdurman", "al hilal sudan", "الهلال السوداني"),
    ("al nassr", "النصر السعودي", "النصر"),
    ("al ittihad", "al ittihad jeddah", "الاتحاد السعودي", "الاتحاد"),
    ("al ahli jeddah", "al ahli saudi", "الاهلي السعودي"),
    ("al shabab", "الشباب السعودي", "الشباب"),
    ("al qadisiyah", "al qadsiah", "القادسيه السعودي", "القادسيه"),
    ("al riyadh", "الرياض"),
    ("al taawoun", "al taawon", "التعاون"),
    ("al faisaly", "الفيصلي"),
    ("al khaleej", "الخليج"),
    ("al diriyah", "الدرعيه"),
    ("al ettifaq", "الاتفاق"),
    ("al fateh", "الفتح"),
    ("al fayha", "الفيحاء"),
    ("al raed", "الرائد"),
    ("al wehda", "الوحده"),
    ("al okhdood", "الاخدود"),
    ("al orubah", "العروبه"),
    ("al kholood", "الخلود"),
    ("damac", "ضمك"),
    ("abha", "ابها"),
    ("al hazem", "الحزم"),
    ("al ain", "العين"),
    ("al sadd", "السد"),
    ("al duhail", "الدحيل"),
    ("al rayyan", "الريان"),
    ("al gharafa", "الغرافه"),
    ("al wasl", "الوصل"),
    ("al jazira", "الجزيره"),
    ("shabab al ahli", "شباب الاهلي"),
    ("sharjah", "الشارقه"),
    ("mc alger", "مولوديه الجزائر"),
    ("usm alger", "اتحاد الجزائر", "اتحاد العاصمه"),
    ("cr belouizdad", "شباب بلوزداد"),
    ("js kabylie", "شبيبه القبائل"),
    ("es setif", "وفاق سطيف"),
    ("cs constantine", "شباب قسنطينه"),
    ("mc oran", "مولوديه وهران"),
    ("js saoura", "شبيبه الساوره"),
    ("mamelodi sundowns", "ماميلودي صن داونز", "صن داونز"),
    ("orlando pirates", "اورلاندو بايرتس"),
    ("young africans", "yanga", "يانج افريكانز", "يانغ افريكانز"),
    ("petro de luanda", "petro atletico", "بترو اتلتيكو", "بترو دي لواندا"),
    ("tp mazembe", "mazembe", "مازيمبي"),
    ("simba", "simba sc", "سيمبا"),
    ("asec mimosas", "اسيك ميموزا"),
    ("maniema union", "as maniema union", "مانيما يونيون"),
    ("stellenbosch", "ستيلينبوش"),
    ("stade d abidjan", "ستاد ابيدجان"),
    ("djoliba", "جوليبا"),
    ("sagrada esperanca", "ساجرادا"),
    ("al wehdat", "الوحدات"),
    ("al hussein irbid", "الحسين اربد"),
    ("al quwa al jawiya", "القوه الجويه"),
    ("al shorta", "الشرطه"),
    ("al zawraa", "الزوراء"),
    ("kuwait sc", "الكويت"),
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


_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
_WIKIDATA_EN_CACHE: Dict[str, Optional[str]] = {}


def has_arabic_chars(text: str) -> bool:
    return bool(_ARABIC_RE.search(text or ""))


async def resolve_english_name_wikidata(
    arabic_name: str,
    client: Any,
    *,
    league_id: str = "",
) -> Optional[str]:
    """Cached best-effort Arabic -> English club name resolver (never raises)."""
    clean = (arabic_name or "").strip()
    if not clean or not has_arabic_chars(clean):
        return None
    if clean in _WIKIDATA_EN_CACHE:
        return _WIKIDATA_EN_CACHE[clean]
    # Fast local alias lookup first
    norm = normalize_multilang_name(clean)
    alias_root = _CANONICAL_TEAM_ALIAS.get(norm)
    if alias_root and not has_arabic_chars(alias_root):
        en_val = alias_root.title()
        _WIKIDATA_EN_CACHE[clean] = en_val
        return en_val
    if client is None:
        return None
    try:
        resp = await client.get(
            "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbsearchentities",
                "search": clean,
                "language": "ar",
                "uselang": "en",
                "format": "json",
                "limit": 1,
            },
            timeout=2.0,
        )
        if resp.status_code == 200:
            hits = (resp.json().get("search") or [])
            if hits and isinstance(hits[0], dict):
                label = str(hits[0].get("label") or "").strip()
                if label and not has_arabic_chars(label):
                    _WIKIDATA_EN_CACHE[clean] = label
                    return label
    except Exception:
        pass
    _WIKIDATA_EN_CACHE[clean] = None
    return None
