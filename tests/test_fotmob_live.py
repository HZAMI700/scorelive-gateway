from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from fastapi.testclient import TestClient

from app.config import GatewaySettings
from app.fotmob_provider import FotMobLiveProvider, normalize_entity_id, normalize_league_id
from app.main import create_app


class _FakeFotMob:
    def __init__(self) -> None:
        self.calls = 0
        self.fail_next = False

    async def live_games(self) -> List[Dict[str, Any]]:
        self.calls += 1
        if self.fail_next:
            raise Exception("API request failed: 429 Too Many Requests")
        return [{"id": 9991, "leagueId": 536, "home": {"name": "Al-Hilal"}, "away": {"name": "Al-Nassr"}, "status": {}}]

    async def standings(self, league_id: int) -> Dict[str, Any]:
        self.calls += 1
        if self.fail_next:
            raise Exception("API request failed: 401 Unauthorized")
        return {"leagueId": league_id, "table": [{"pos": 1, "name": "Al-Hilal"}]}

    async def get_match_details(self, match_id: int) -> Dict[str, Any]:
        self.calls += 1
        if self.fail_next:
            raise Exception("403 Forbidden")
        return {"general": {"matchId": match_id}}

    async def get_team(self, team_id: int) -> Dict[str, Any]:
        self.calls += 1
        return {"details": {"id": team_id, "name": "Al-Hilal"}}

    async def get_player(self, player_id: int) -> Dict[str, Any]:
        self.calls += 1
        return {"id": player_id, "name": "Salem Al-Dawsari"}

    def get_team_logo(self, team_id: int) -> str:
        return f"https://images.fotmob.com/image_resources/logo/teamlogo/{team_id}.png"

    def get_player_image(self, player_id: int) -> str:
        return f"https://images.fotmob.com/image_resources/logo/playerimages/{player_id}.png"


def test_id_normalization() -> None:
    assert normalize_league_id("ksa.1") == "536"
    assert normalize_league_id("fotmob_536") == "536"
    assert normalize_league_id(" 544 ") == "544"
    assert normalize_entity_id("espn_12345") == "12345"
    assert normalize_entity_id("fotmob_67890") == "67890"


def test_ttl_cache_and_stale_on_error() -> None:
    fake = _FakeFotMob()
    provider = FotMobLiveProvider(fotmob_client=fake)
    provider.TTL_LIVE = 0.05  # short TTL for test

    async def _run() -> None:
        first = await provider.get_live()
        assert first["cached"] is False
        assert first["stale"] is False
        assert first["data"]["count"] == 1
        assert fake.calls == 1

        # Fresh cache hit
        second = await provider.get_live()
        assert second["cached"] is True
        assert second["stale"] is False
        assert fake.calls == 1

        # Wait for TTL expiry, then simulate 429 error -> stale fallback
        await asyncio.sleep(0.06)
        fake.fail_next = True
        stale = await provider.get_live()
        assert stale["cached"] is True
        assert stale["stale"] is True
        assert stale["data"]["count"] == 1

    asyncio.run(_run())


def test_fastapi_fotmob_routes() -> None:
    app = create_app(GatewaySettings(data_provider="espn"))
    fake = _FakeFotMob()
    with TestClient(app) as client:
        app.state.gateway.fotmob = FotMobLiveProvider(fotmob_client=fake)

        r_live = client.get("/live")
        assert r_live.status_code == 200
        assert r_live.json()["data"]["count"] == 1

        r_standings = client.get("/standings/ksa.1")
        assert r_standings.status_code == 200
        assert r_standings.json()["data"]["league_id"] == "536"

        r_match = client.get("/match/9991")
        assert r_match.status_code == 200
        assert r_match.json()["data"]["match_id"] == "9991"

        r_team = client.get("/team/2529")
        assert r_team.status_code == 200
        assert "teamlogo/2529.png" in r_team.json()["data"]["logo_url"]

        r_player = client.get("/player/30893")
        assert r_player.status_code == 200
        assert "playerimages/30893.png" in r_player.json()["data"]["photo_url"]
