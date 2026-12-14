from __future__ import annotations

from fastapi.testclient import TestClient
import httpx

from app.config import GatewaySettings
from app.main import create_app


def _mock_espn_client() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/sports/soccer/eng.1/scoreboard" in url:
            return httpx.Response(
                200,
                json={
                    "leagues": [
                        {
                            "name": "Premier League",
                            "logos": [{"href": "https://a.espncdn.com/i/leaguelogos/soccer/500/23.png"}],
                        }
                    ],
                    "events": [
                        {
                            "id": "401879212",
                            "date": "2026-12-06T17:30Z",
                            "competitions": [
                                {
                                    "id": "401879212",
                                    "date": "2026-12-06T17:30Z",
                                    "status": {
                                        "displayClock": "67'",
                                        "type": {"state": "in", "completed": False, "shortDetail": "67'"},
                                    },
                                    "competitors": [
                                        {
                                            "id": "364",
                                            "homeAway": "home",
                                            "score": "1",
                                            "team": {
                                                "id": "364",
                                                "displayName": "Liverpool",
                                                "abbreviation": "LIV",
                                                "logo": "https://a.espncdn.com/i/teamlogos/soccer/500/364.png",
                                            },
                                        },
                                        {
                                            "id": "359",
                                            "homeAway": "away",
                                            "score": "0",
                                            "team": {
                                                "id": "359",
                                                "displayName": "Arsenal",
                                                "abbreviation": "ARS",
                                                "logo": "https://a.espncdn.com/i/teamlogos/soccer/500/359.png",
                                            },
                                        },
                                    ],
                                }
                            ],
                        }
                    ],
                },
            )
        if "/scoreboard" in url:
            return httpx.Response(200, json={"leagues": [], "events": []})

        if "/sports/soccer/eng.1/summary" in url:
            return httpx.Response(
                200,
                json={
                    "gameInfo": {
                        "venue": {"fullName": "Anfield", "address": {"city": "Liverpool", "country": "England"}},
                        "attendance": 60120,
                    },
                    "boxscore": {
                        "teams": [
                            {
                                "homeAway": "home",
                                "statistics": [
                                    {"name": "possessionPct", "label": "Possession", "displayValue": "62%"},
                                    {"name": "totalShots", "label": "Total Shots", "displayValue": "14"},
                                ],
                            },
                            {
                                "homeAway": "away",
                                "statistics": [
                                    {"name": "possessionPct", "label": "Possession", "displayValue": "38%"},
                                    {"name": "totalShots", "label": "Total Shots", "displayValue": "8"},
                                ],
                            },
                        ]
                    },
                    "rosters": [
                        {
                            "homeAway": "home",
                            "formation": "4-2-3-1",
                            "roster": [
                                {
                                    "jersey": "1",
                                    "starter": True,
                                    "position": {"abbreviation": "G"},
                                    "athlete": {"id": "101", "displayName": "Alisson Becker"},
                                }
                            ],
                        }
                    ],
                    "keyEvents": [
                        {
                            "id": "551",
                            "type": {"type": "goal", "text": "Goal"},
                            "clock": {"displayValue": "54'"},
                            "scoringPlay": True,
                            "team": {"id": "364"},
                            "text": "Goal! Mohamed Salah",
                            "participants": [{"athlete": {"id": "99", "displayName": "Mohamed Salah"}}],
                        }
                    ],
                },
            )

        if "/apis/v2/sports/soccer/eng.1/standings" in url:
            return httpx.Response(
                200,
                json={
                    "children": [
                        {
                            "name": "Premier League",
                            "standings": {
                                "entries": [
                                    {
                                        "team": {
                                            "id": "364",
                                            "displayName": "Liverpool",
                                            "abbreviation": "LIV",
                                            "logos": [{"href": "https://a.espncdn.com/i/teamlogos/soccer/500/364.png"}],
                                        },
                                        "stats": [
                                            {"name": "rank", "value": 1},
                                            {"name": "gamesPlayed", "value": 34},
                                            {"name": "wins", "value": 25},
                                            {"name": "ties", "value": 7},
                                            {"name": "losses", "value": 2},
                                            {"name": "pointDifferential", "value": 45},
                                            {"name": "points", "value": 82},
                                        ],
                                    }
                                ]
                            },
                        }
                    ]
                },
            )

        if "/athletes/45843/overview" in url:
            return httpx.Response(
                200,
                json={
                    "statistics": {
                        "displayNames": ["Starts", "Total Goals", "Assists"],
                        "splits": [
                            {"displayName": "2026 MLS", "teamId": "20232", "stats": ["14", "11", "5"]}
                        ],
                    },
                    "gameLog": {
                        "events": {
                            "401933739": {
                                "eventId": "401933739",
                                "gameDate": "2026-12-01T00:00Z",
                                "score": "3-1",
                                "gameResult": "W",
                                "atVs": "vs",
                                "opponent": {"id": "999", "displayName": "NYC FC"},
                            }
                        }
                    },
                },
            )

        if "/athletes/45843" in url:
            return httpx.Response(
                200,
                json={
                    "athlete": {
                        "id": "45843",
                        "displayName": "Lionel Messi",
                        "age": 37,
                        "displayDOB": "24/6/1987",
                        "displayHeight": "1.70 m",
                        "jersey": "10",
                        "position": {"displayName": "Forward"},
                        "team": {"id": "20232", "displayName": "Inter Miami"},
                        "headshot": {"href": "https://a.espncdn.com/i/headshots/soccer/players/full/45843.png"},
                    }
                },
            )

        if "/apis/search/v2" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "type": "player",
                            "contents": [
                                {
                                    "id": "uuid-messi",
                                    "displayName": "Lionel Messi",
                                    "sport": "soccer",
                                    "subtitle": "Inter Miami",
                                    "image": {
                                        "default": "https://a.espncdn.com/i/headshots/soccer/players/full/45843.png"
                                    },
                                }
                            ],
                        },
                        {
                            "type": "team",
                            "contents": [
                                {
                                    "id": "uuid-rm",
                                    "displayName": "Inter Miami",
                                    "sport": "soccer",
                                    "image": {
                                        "default": "https://a.espncdn.com/i/teamlogos/soccer/500/20232.png"
                                    },
                                }
                            ],
                        },
                    ]
                },
            )

        return httpx.Response(404, json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_espn_sports_events_summary_standings_player_and_search():
    settings = GatewaySettings(data_provider="espn")
    app = create_app(settings=settings, espn_client=_mock_espn_client())
    with TestClient(app) as client:
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["espn_ok"] is True

        sports = client.get("/api/mobile/v1/sports").json()["data"]
        assert len(sports) == 21
        assert sports[0]["slug"] == "football"

        events = client.get("/api/mobile/v1/events", params={"sport": "football"}).json()["data"]
        assert len(events) == 1
        ev = events[0]
        assert ev["id"] == 401879212
        assert ev["status"] == "live"
        assert ev["clock"] == "67'"
        assert ev["home"]["logo_url"].endswith("/364.png")
        assert ev["score"]["home"] == 1
        assert ev["score"]["away"] == 0

        stats_slice = client.get("/api/mobile/v1/events/401879212/slices/statistics").json()["data"]
        stats = stats_slice["payload"]
        assert stats["periods"][0]["groups"][0]["statisticsItems"][0]["home"] == "62%"

        lineups = client.get("/api/mobile/v1/events/401879212/slices/lineups").json()["data"]["payload"]
        assert lineups["home"]["formation"] == "4-2-3-1"

        incidents = client.get("/api/mobile/v1/events/401879212/slices/incidents").json()["data"]["payload"]
        assert incidents["incidents"][0]["incidentType"] == "goal"

        standings = client.get("/api/mobile/v1/seasons/10017/standings").json()["data"]
        row0 = standings["tables"][0]["rows"][0]
        assert row0["team"]["name"] == "Liverpool"
        assert row0["points"] == 82
        assert row0["team"]["logo_url"].endswith("/364.png")

        player = client.get("/api/mobile/v1/players/45843").json()["data"]
        assert player["participant"]["name"] == "Lionel Messi"
        assert player["participant"]["age"] == 37
        assert player["participant"]["season_stats"][1]["value"] == "11"
        assert len(player["recent_events"]) == 1

        search = client.get("/api/mobile/v1/search", params={"q": "Messi"}).json()["data"]
        assert any(c["id"] == 45843 and c["kind"] == "player" for c in search["catalog"])
        assert any(c["id"] == 20232 and c["kind"] == "team" for c in search["catalog"])
