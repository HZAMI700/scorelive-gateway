import asyncio
import pytest
from fastapi.testclient import TestClient

from app.main import GatewaySettings, create_app
from app.winwin_provider import (
    WinWinProvider,
    merge_winwin_into_live,
    parse_winwin_match_summary,
    parse_winwin_payload,
    parse_winwin_standings,
)


SAMPLE_WINWIN_PAYLOAD = [
    {
        "league": {
            "id": 2980,
            "name": "دوري روشن السعودي",
            "logo": "https://assets.winwin.com/saudi.png",
            "link": "/كرة-قدم/الدوريات/الدوري-السعودي",
        },
        "matches": [
            {
                "id": 9001,
                "status": "live",
                "period": "2h",
                "minuteTotal": 67,
                "minuteLabel": "67'",
                "team1Score": 2,
                "team2Score": 1,
                "kickoffTime": "18:00:00",
                "date": "2026-04-20",
                "stadium": "المملكة أرينا",
                "matchChannels": ["SSC 1"],
                "team1": {"id": 101, "name": "الهلال", "shortName": "الهلال", "logo": "https://assets.winwin.com/hilal.png"},
                "team2": {"id": 102, "name": "النصر", "shortName": "النصر", "logo": "https://assets.winwin.com/nassr.png"},
            },
            {
                "id": 9002,
                "status": "ended",
                "team1Score": 1,
                "team2Score": 0,
                "kickoffTime": "15:00:00",
                "date": "2026-04-20",
                "team1": {"id": 103, "name": "الاتحاد", "shortName": "الاتحاد"},
                "team2": {"id": 104, "name": "الأهلي", "shortName": "الأهلي"},
            },
        ],
    },
    {
        "league": {
            "id": 2144,
            "name": "دوري أبطال أوروبا للشباب",
            "logo": "https://assets.winwin.com/uyl.png",
            "link": "/uyl",
        },
        "matches": [
            {
                "id": 9003,
                "status": "live",
                "minuteLabel": "22'",
                "team1Score": 0,
                "team2Score": 0,
                "team1": {"id": 201, "name": "Barcelona U19"},
                "team2": {"id": 202, "name": "Arsenal U19"},
            }
        ],
    },
]


def test_parse_winwin_payload_filters():
    leagues, matches = parse_winwin_payload(SAMPLE_WINWIN_PAYLOAD)
    assert len(leagues) == 2
    assert len(matches) == 3

    ar_leagues, ar_matches = parse_winwin_payload(SAMPLE_WINWIN_PAYLOAD, arabic_only=True)
    assert len(ar_leagues) == 1
    assert ar_leagues[0]["winwin_id"] == "2980"
    assert len(ar_matches) == 2

    _, live_matches = parse_winwin_payload(SAMPLE_WINWIN_PAYLOAD, arabic_only=True, live_only=True)
    assert len(live_matches) == 1
    m = live_matches[0]
    assert m["id"] == "ww_9001"
    assert m["status"]["live"] is True
    assert m["status"]["started"] is True
    assert m["status"]["finished"] is False
    assert m["status"]["minute"] == "67'"
    assert m["home"]["score"] == 2
    assert m["away"]["score"] == 1
    assert m["stadium"] == "المملكة أرينا"


def test_merge_winwin_into_live_deduplicates():
    existing = [
        {"id": "ss_1", "home": {"name": "الهلال"}, "away": {"name": "النصر"}},
    ]
    _, ww_matches = parse_winwin_payload(SAMPLE_WINWIN_PAYLOAD, live_only=True)
    merged = merge_winwin_into_live(existing, ww_matches)
    assert len(merged) == 2
    assert merged[0]["id"] == "ss_1"
    assert merged[1]["id"] == "ww_9003"


def test_winwin_provider_cache_and_stale(monkeypatch):
    provider = WinWinProvider()
    calls = {"n": 0}

    async def fake_fetch(date=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return SAMPLE_WINWIN_PAYLOAD
        raise RuntimeError("upstream down")

    async def fake_league_matches(lid):
        return {"source": "winwin", "league_id": f"ww_{lid}", "count": 0, "teams": [], "matches": []}

    monkeypatch.setattr(provider, "_fetch_raw", fake_fetch)
    monkeypatch.setattr(provider, "get_league_matches", fake_league_matches)

    async def _run():
        res1 = await provider.get_matches(arabic_only=True)
        assert res1["count"] == 2
        res2 = await provider.get_matches(arabic_only=True)
        assert res2["count"] == 2
        assert calls["n"] == 1

        for k, (exp, payload) in list(provider._cache.items()):
            provider._cache[k] = (0.0, payload)
        res3 = await provider.get_matches(arabic_only=True)
        assert res3["stale"] is True
        assert res3["count"] == 2

    asyncio.run(_run())


def test_winwin_endpoint_in_app(monkeypatch):
    app = create_app(GatewaySettings(data_provider="espn"))
    with TestClient(app) as client:
        async def fake_fetch(date=None):
            return SAMPLE_WINWIN_PAYLOAD

        async def fake_league_matches(lid):
            return {"source": "winwin", "league_id": f"ww_{lid}", "count": 0, "teams": [], "matches": []}

        monkeypatch.setattr(app.state.gateway.winwin, "_fetch_raw", fake_fetch)
        monkeypatch.setattr(app.state.gateway.winwin, "get_league_matches", fake_league_matches)
        r = client.get("/winwin/matches?arabic_only=true&live_only=true")
        assert r.status_code == 200
        body = r.json()
        assert body["source"] == "winwin"
        assert body["count"] == 1
        assert body["matches"][0]["home"]["name"] == "Al Hilal"
        assert body["matches"][0]["home"]["nameAr"] == "الهلال"


def test_parse_winwin_standings():
    raw = {
        "seasons": [{"id": 1, "name": "2026/2027"}],
        "resultsList": [
            {
                "id": 86817,
                "title": "الدوري التونسي 2026/2027",
                "groups": [
                    {
                        "id": 398281,
                        "title": "",
                        "teams": [
                            {
                                "teamId": 7924,
                                "rank": 1,
                                "name": "الاتحاد الرياضي ببنقردان",
                                "logo": "https://assets.winwin.com/ben.png",
                                "played": 10,
                                "wins": 6,
                                "draws": 3,
                                "losses": 1,
                                "goalsFor": 16,
                                "goalsAgainst": 8,
                                "goalDifference": 8,
                                "points": 21,
                                "form": "DWLWW",
                                "standingStatus": {"key": "caf_cl", "color": "#22c55e"},
                            }
                        ],
                    }
                ],
            }
        ],
    }
    parsed = parse_winwin_standings(raw, "ww_3266")
    assert parsed["source"] == "winwin"
    assert parsed["data"]["league_id"] == "ww_3266"
    rows = parsed["data"]["standings"]
    assert len(rows) == 1
    assert rows[0]["team_id"] == "ww_7924"
    assert rows[0]["pts"] == 21
    assert rows[0]["form"] == "DWLWW"


def test_parse_winwin_match_summary():
    raw = {
        "match": {"id": 3298021, "status": "ended", "team1Score": 1, "team2Score": 6},
        "keyEvents": [
            {
                "title": "الشوط الثاني",
                "events": [
                    {"type": "playerIn", "time": 82, "whichTeam": "team1", "playerId": 10, "playerName": "لاعب 1"},
                    {"type": "goal", "time": 88, "whichTeam": "team2", "playerId": 20, "playerName": "لاعب 2"},
                ],
            }
        ],
        "matchStatItems": [{"title": "الاستحواذ", "team1Stat": 36.4, "team2Stat": 63.6, "isPercentage": True}],
        "matchLineups": {
            "team1Lineup": {
                "formation": {
                    "goalkeeper": {"playerId": 1, "playerName": "حارس", "playerNumber": 1, "playerLogo": "https://a/1.png", "winwinRating": 6.5},
                    "defenders": [],
                    "midfielders": [],
                    "forwards": [],
                },
                "substitutes": [{"playerId": 2, "playerName": "بديل", "playerNumber": 12}],
            }
        },
        "relatedArticles": [{"id": 99, "title": "خبر تجريبي", "link": "/news/99"}],
    }
    parsed = parse_winwin_match_summary(raw, "ww_3298021")
    assert len(parsed["events"]) == 2
    assert parsed["events"][0]["type"] == "playerIn"
    assert len(parsed["stats"]) == 1
    assert parsed["homeLineup"]["starters"][0]["photoUrl"] == "https://a/1.png"
    assert parsed["news"][0]["url"] == "https://www.winwin.com/news/99"


def test_canonical_resolution_and_multilang_aliases():
    from app.canonical import (
        canonical_team_key,
        resolve_canonical_league_id,
        resolve_winwin_league_id,
    )

    assert resolve_winwin_league_id("544") == "3266"
    assert resolve_winwin_league_id("tun.1") == "3266"
    assert resolve_canonical_league_id("ww_3266") == "544"
    assert resolve_canonical_league_id("caf.champions") == "526"
    assert canonical_team_key("Espérance de Tunis") == canonical_team_key(
        "الترجي الرياضي التونسي"
    )
    assert canonical_team_key("Wydad Casablanca") == canonical_team_key(
        "الوداد الرياضي"
    )
