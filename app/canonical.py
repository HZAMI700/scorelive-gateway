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


# Multilingual alias groups: (Official English Display Name, league_id_hint_or_None, variant1, variant2, ...)
_TEAM_DISPLAY_DEFS: tuple[tuple[str, Optional[str], tuple[str, ...]], ...] = (
    # Tunisia (544)
    ("Espérance de Tunis", "544", ("esperance de tunis", "esperance tunis", "es tunis", "الترجي التونسي", "الترجي الرياضي التونسي", "الترجي الرياضي", "الترجي")),
    ("Club Africain", "544", ("club africain", "النادي الافريقي", "الافريقي")),
    ("Étoile du Sahel", "544", ("etoile du sahel", "etoile sportive du sahel", "es sahel", "النجم الساحلي", "النجم الرياضي الساحلي")),
    ("CS Sfaxien", "544", ("cs sfaxien", "النادي الصفاقسي", "النادي الرياضي الصفاقسي", "الصفاقسي")),
    ("US Ben Guerdane", "544", ("us ben guerdane", "اتحاد بنقردان", "اتحاد بن قردان", "الاتحاد الرياضي ببنقردان")),
    ("Stade Tunisien", "544", ("stade tunisien", "الملعب التونسي")),
    ("US Monastir", "544", ("us monastir", "الاتحاد المنستيري", "الاتحاد الرياضي المنستيري")),
    ("CA Bizertin", "544", ("ca bizertin", "النادي البنزرتي", "النادي الرياضي البنزرتي")),
    ("ES Zarzis", "544", ("es zarzis", "الترجي الجرجيسي", "الترجي الرياضي الجرجيسي")),
    ("ES Métlaoui", "544", ("es metlaoui", "نجم المتلوي", "النجم الرياضي بالمتلوي")),
    ("Olympique Béja", "544", ("olympique beja", "الأولمبي الباجي", "الاولمبي الباجي")),
    ("JS Omrane", "544", ("js omrane", "شبيبة العمران")),
    ("AS Soliman", "544", ("as soliman", "مستقبل سليمان")),
    ("AS Gabès", "544", ("as gabes", "مستقبل قابس")),
    ("EGS Gafsa", "544", ("egs gafsa", "قوافل قفصة")),
    ("US Tataouine", "544", ("us tataouine", "اتحاد تطاوين")),
    # Morocco (530)
    ("Wydad AC", "530", ("wydad ac", "wydad casablanca", "الوداد الرياضي", "الوداد البيضاوي", "الوداد")),
    ("Raja Casablanca", "530", ("raja casablanca", "raja club athletic", "الرجاء الرياضي", "الرجاء البيضاوي", "الرجاء")),
    ("AS FAR Rabat", "530", ("as far", "far rabat", "الجيش الملكي")),
    ("RS Berkane", "530", ("rs berkane", "renaissance berkane", "نهضه بركان", "النهضه البركانيه")),
    ("FUS Rabat", "530", ("fath union sport", "fus rabat", "الفتح الرباطي")),
    ("MAS Fès", "530", ("maghreb de fes", "mas fes", "المغرب الفاسي")),
    ("Olympic Safi", "530", ("olympic safi", "أولمبيك آسفي", "اولمبيك اسفي")),
    ("Hassania Agadir", "530", ("hassania agadir", "حسنية أكادير", "حسنيه اكادير")),
    ("IR Tanger", "530", ("ir tanger", "اتحاد طنجة")),
    ("Difaâ El Jadidi", "530", ("difaa el jadidi", "الدفاع الحسني الجديدي")),
    ("Union Touarga", "530", ("union touarga", "اتحاد تواركة")),
    ("CODM Meknès", "530", ("codm meknes", "النادي المكناسي")),
    ("RCA Zemamra", "530", ("renaissance zemamra", "نهضة الزمامرة")),
    ("Moghreb Tétouan", "530", ("moghreb tetouan", "المغرب التطواني")),
    # Egypt (519)
    ("Al Ahly", "519", ("al ahly", "al ahly cairo", "الاهلي المصري", "الاهلي")),
    ("Zamalek", "519", ("zamalek", "الزمالك")),
    ("Pyramids FC", "519", ("pyramids", "بيراميدز")),
    ("Al Masry", "519", ("al masry", "المصري", "المصري البورسعيدي")),
    ("Ismaily", "519", ("ismaily", "الإسماعيلي", "الاسماعيلي")),
    ("Al Ittihad Alexandria", "519", ("ittihad alexandria", "الاتحاد السكندري")),
    ("Ceramica Cleopatra", "519", ("ceramica cleopatra", "سيراميكا كليوباترا")),
    ("Future FC", "519", ("modern sport", "مودرن سبورت", "فيوتشر")),
    ("ZED FC", "519", ("zed fc", "زد إف سي", "زد")),
    ("ENPPI", "519", ("enppi", "إنبي", "انبي")),
    ("Smouha", "519", ("smouha", "سموحة")),
    ("National Bank of Egypt", "519", ("national bank", "البنك الأهلي", "البنك الاهلي")),
    ("Tala'ea El Gaish", "519", ("talaea el gaish", "طلائع الجيش")),
    ("Pharco FC", "519", ("pharco", "فاركو")),
    ("El Gouna", "519", ("el gouna", "الجونة")),
    ("Ghazl El Mahalla", "519", ("ghazl el mahalla", "غزل المحلة")),
    ("Petrojet", "519", ("petrojet", "بتروجيت")),
    ("Haras El Hodoud", "519", ("haras el hodoud", "حرس الحدود")),
    # Saudi Arabia (536)
    ("Al Hilal", "536", ("al hilal", "al hilal riyadh", "الهلال السعودي", "الهلال")),
    ("Al Nassr", "536", ("al nassr", "النصر السعودي", "النصر")),
    ("Al Ittihad", "536", ("al ittihad", "al ittihad jeddah", "الاتحاد السعودي", "الاتحاد")),
    ("Al Ahli Saudi", "536", ("al ahli jeddah", "al ahli saudi", "الاهلي السعودي", "الأهلي")),
    ("Al Shabab", "536", ("al shabab", "الشباب السعودي", "الشباب")),
    ("Al Qadsiah", "536", ("al qadisiyah", "al qadsiah", "القادسيه السعودي", "القادسيه")),
    ("Al Ettifaq", "536", ("al ettifaq", "الاتفاق السعودي", "الاتفاق")),
    ("Al Taawoun", "536", ("al taawoun", "التعاون السعودي", "التعاون")),
    ("Al Fateh", "536", ("al fateh", "الفتح السعودي", "الفتح")),
    ("Damac FC", "536", ("damac", "ضمك")),
    ("Al Fayha", "536", ("al fayha", "الفيحاء")),
    ("Al Khaleej", "536", ("al khaleej", "الخليج")),
    ("Al Riyadh", "536", ("al riyadh", "الرياض")),
    ("Al Okhdood", "536", ("al okhdood", "الأخدود", "الاخدود")),
    ("Al Kholood", "536", ("al kholood", "الخلود")),
    ("Al Raed", "536", ("al raed", "الرائد")),
    ("Al Wehda", "536", ("al wehda", "الوحدة السعودي", "الوحدة")),
    ("Al Orobah", "536", ("al orobah", "العروبة")),
    ("Al Hazem", "536", ("al hazem", "الحزم")),
    ("Neom SC", "536", ("neom sc", "نيوم")),
    ("Al Najma", "536", ("al najma", "النجمة")),
    # Algeria (516)
    ("MC Alger", "516", ("mc alger", "مولوديه الجزائر")),
    ("USM Alger", "516", ("usm alger", "اتحاد الجزائر", "اتحاد العاصمه")),
    ("CR Belouizdad", "516", ("cr belouizdad", "شباب بلوزداد")),
    ("JS Kabylie", "516", ("js kabylie", "شبيبه القبائل")),
    ("ES Sétif", "516", ("es setif", "وفاق سطيف")),
    ("CS Constantine", "516", ("cs constantine", "شباب قسنطينة")),
    ("Paradou AC", "516", ("paradou", "نادي بارادو", "بارادو")),
    ("MC Oran", "516", ("mc oran", "مولودية وهران")),
    ("ASO Chlef", "516", ("aso chlef", "أولمبي الشلف", "اولمبي الشلف")),
    ("JS Saoura", "516", ("js saoura", "شبيبة الساورة")),
    ("USM Khenchela", "516", ("usm khenchela", "اتحاد خنشلة")),
    # UAE (538), Qatar (535), Kuwait (529), Iraq (524), Jordan (ss_929), CAF (526)
    ("Al Ain", "538", ("al ain", "العين الإماراتي", "العين")),
    ("Shabab Al Ahli", "538", ("shabab al ahli", "شباب الأهلي", "شباب الاهلي")),
    ("Al Wasl", "538", ("al wasl", "الوصل")),
    ("Al Jazira", "538", ("al jazira", "الجزيرة الإماراتي", "الجزيرة")),
    ("Sharjah FC", "538", ("sharjah", "الشارقة")),
    ("Al Wahda UAE", "538", ("al wahda uae", "الوحدة الإماراتي")),
    ("Al Sadd", "535", ("al sadd", "السد القطري", "السد")),
    ("Al Duhail", "535", ("al duhail", "الدحيل")),
    ("Al Rayyan", "535", ("al rayyan", "الريان")),
    ("Al Gharafa", "535", ("al gharafa", "الغرافة")),
    ("Al Arabi Qatar", "535", ("al arabi qatar", "العربي القطري")),
    ("Al Wakrah", "535", ("al wakrah", "الوكرة")),
    ("Al Kuwait", "529", ("al kuwait", "الكويت الكويتي", "نادي الكويت")),
    ("Qadsia SC", "529", ("qadsia sc", "القادسية الكويتي")),
    ("Al Arabi Kuwait", "529", ("al arabi kuwait", "العربي الكويتي")),
    ("Al Shorta", "524", ("al shorta", "الشرطة العراقي", "الشرطة")),
    ("Al Quwa Al Jawiya", "524", ("al quwa al jawiya", "القوة الجوية")),
    ("Al Zawraa", "524", ("al zawraa", "الزوراء")),
    ("Al Faisaly Jordan", "ss_929", ("al faisaly", "الفيصلي الأردني", "الفيصلي")),
    ("Al Wehdat", "ss_929", ("al wehdat", "الوحدات")),
    ("Al Hussein Irbid", "ss_929", ("al hussein", "الحسين إربد", "الحسين")),
    ("Mamelodi Sundowns", "526", ("mamelodi sundowns", "ماميلودي صن داونز", "صن داونز")),
    ("Orlando Pirates", "526", ("orlando pirates", "اورلاندو بايرتس")),
    ("Al Hilal Omdurman", "526", ("al hilal omdurman", "الهلال السوداني")),
    ("Young Africans", "526", ("young africans", "يانغ أفريكانز", "يانج افريكانز")),
    ("Simba SC", "526", ("simba sc", "سيمبا")),
    ("TP Mazembe", "526", ("tp mazembe", "مازيمبي")),
    # Arab & International National Teams
    ("Morocco", None, ("morocco", "المغرب", "منتخب المغرب")),
    ("Tunisia", None, ("tunisia", "تونس", "منتخب تونس")),
    ("Egypt", None, ("egypt", "مصر", "منتخب مصر")),
    ("Algeria", None, ("algeria", "الجزائر", "منتخب الجزائر")),
    ("Saudi Arabia", None, ("saudi arabia", "السعودية", "السعوديه", "منتخب السعودية")),
    ("Qatar", None, ("qatar", "قطر", "منتخب قطر")),
    ("Iraq", None, ("iraq", "العراق", "منتخب العراق")),
    ("Jordan", None, ("jordan", "الأردن", "الاردن", "منتخب الأردن")),
    ("United Arab Emirates", None, ("uae", "الإمارات", "الامارات")),
    ("Kuwait", None, ("kuwait", "الكويت")),
    ("Oman", None, ("oman", "عمان", "عُمان")),
    ("Bahrain", None, ("bahrain", "البحرين")),
    ("Palestine", None, ("palestine", "فلسطين")),
    ("Syria", None, ("syria", "سوريا")),
    ("Lebanon", None, ("lebanon", "لبنان")),
    ("Libya", None, ("libya", "ليبيا")),
    ("Sudan", None, ("sudan", "السودان")),
    ("Mauritania", None, ("mauritania", "موريتانيا")),
)

_CANONICAL_TEAM_ALIAS: Dict[str, str] = {}
_EN_NAME_BY_NORM_LEAGUE: Dict[tuple[str, Optional[str]], str] = {}
_EN_NAME_BY_NORM: Dict[str, str] = {}

for _en_name, _lid_hint, _variants in _TEAM_DISPLAY_DEFS:
    _root = normalize_multilang_name(_en_name)
    for _variant in (_en_name, *_variants):
        _nv = normalize_multilang_name(_variant)
        if not _nv:
            continue
        _CANONICAL_TEAM_ALIAS.setdefault(_nv, _root)
        _EN_NAME_BY_NORM_LEAGUE[(_nv, _lid_hint)] = _en_name
        _EN_NAME_BY_NORM.setdefault(_nv, _en_name)

_WIKIDATA_EN_CACHE: Dict[str, Optional[str]] = {}


def english_team_name(raw_name: str, league_id: Optional[str] = None) -> str:
    """Resolve an Arabic WinWin team name to its official English name when known."""
    s = (raw_name or "").strip()
    if not s:
        return s
    nv = normalize_multilang_name(s)
    if league_id:
        canon_l = resolve_canonical_league_id(league_id)
        hit = _EN_NAME_BY_NORM_LEAGUE.get((nv, canon_l))
        if hit:
            return hit
    hit_any = _EN_NAME_BY_NORM.get(nv)
    if hit_any:
        return hit_any
    cached = _WIKIDATA_EN_CACHE.get(nv)
    if cached:
        return cached
    return s


def has_arabic_chars(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06FF]", text or ""))


async def resolve_english_name_wikidata(
    ar_name: str,
    http_client: Any,
    league_id: Optional[str] = None,
) -> str:
    """Resolve an unknown Arabic club/team name via Wikidata API (cached permanently in RAM)."""
    direct = english_team_name(ar_name, league_id=league_id)
    if not has_arabic_chars(direct):
        return direct
    nv = normalize_multilang_name(ar_name)
    if nv in _WIKIDATA_EN_CACHE:
        return _WIKIDATA_EN_CACHE[nv] or ar_name
    if http_client is None:
        return ar_name
    try:
        resp = await http_client.get(
            "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbsearchentities",
                "search": ar_name,
                "language": "ar",
                "uselang": "en",
                "format": "json",
                "limit": "3",
            },
            headers={"User-Agent": "ScoreLiveGateway/2.0 (contact@scorelive.app)"},
            timeout=4.0,
        )
        if resp.status_code == 200:
            hits = (resp.json() or {}).get("search") or []
            for h in hits:
                desc = str(h.get("description") or "").lower()
                lbl = str(h.get("label") or "").strip()
                if lbl and not has_arabic_chars(lbl):
                    if any(k in desc for k in ("football", "soccer", "club", "team", "sport")) or len(hits) == 1:
                        _WIKIDATA_EN_CACHE[nv] = lbl
                        return lbl
    except Exception:
        pass
    _WIKIDATA_EN_CACHE[nv] = None
    return ar_name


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
