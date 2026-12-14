from __future__ import annotations

import hashlib
import hmac
import json
import time

from fastapi.testclient import TestClient
import httpx

from app.config import GatewaySettings
from app.main import create_app


def _mock_scraper() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/health":
            return httpx.Response(200, json={"data": {"status": "ok"}})
        if path == "/api/v1/sports":
            return httpx.Response(
                200,
                json={"data": [{"slug": "football", "name": "Football", "score_family": "football"}], "page": {"limit": 21, "next_cursor": None}},
            )
        if path == "/api/v1/events":
            return httpx.Response(200, json={"data": [], "page": {"limit": 50, "next_cursor": None}})
        if path == "/api/v1/catalog/suggest":
            return httpx.Response(200, json={"data": [], "page": {"limit": 15, "next_cursor": None}})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    return httpx.AsyncClient(base_url="https://scraper.test", transport=httpx.MockTransport(handler))


def test_health_and_read_only_routes():
    settings = GatewaySettings(
        data_provider="scraper",
        sofascore_scraper_url="https://scraper.test",
        sofascore_scraper_token="secret-token",
    )
    app = create_app(settings=settings, http_client=_mock_scraper())
    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["upstream_ok"] is True

        sports = client.get("/api/mobile/v1/sports")
        assert sports.status_code == 200
        assert sports.json()["data"][0]["slug"] == "football"

        # Ensure admin routes from scraper are not exposed on gateway
        assert client.get("/api/v1/settings").status_code == 404
        assert client.get("/api/v1/logs").status_code == 404


def test_webhook_hmac_verification_and_deduplication():
    secret = "test-webhook-secret"
    settings = GatewaySettings(
        data_provider="scraper",
        sofascore_scraper_url="https://scraper.test",
        webhook_secret=secret,
        webhook_allow_unsigned=False,
    )
    app = create_app(settings=settings, http_client=_mock_scraper())
    with TestClient(app) as client:
        payload = {
            "schema": "sofascore.webhook/1",
            "sink": "gateway",
            "events": [
                {
                    "stream": "live",
                    "seq": 101,
                    "type": "live.score_changed",
                    "ts": "2026-12-06T12:00:00Z",
                    "event_id": 555,
                    "sport": "football",
                    "tournament_id": 17,
                    "source": "poll",
                    "data": {"home": 1, "away": 0},
                }
            ],
        }
        raw = json.dumps(payload).encode("utf-8")
        ts = int(time.time())
        sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()

        bad = client.post("/webhooks/sofascore", content=raw, headers={"X-Sofascore-Signature": "t=1,v1=deadbeef"})
        assert bad.status_code == 401

        ok1 = client.post(
            "/webhooks/sofascore",
            content=raw,
            headers={"X-Sofascore-Signature": f"t={ts},v1={sig}", "Content-Type": "application/json"},
        )
        assert ok1.status_code == 200
        assert ok1.json() == {"status": "ok", "delivered": 1, "deduplicated": 0}

        # Replay with same seq should deduplicate
        ok2 = client.post(
            "/webhooks/sofascore",
            content=raw,
            headers={"X-Sofascore-Signature": f"t={ts},v1={sig}", "Content-Type": "application/json"},
        )
        assert ok2.status_code == 200
        assert ok2.json() == {"status": "ok", "delivered": 0, "deduplicated": 1}


def test_websocket_receives_webhook_event():
    secret = "ws-secret"
    settings = GatewaySettings(
        sofascore_scraper_url="https://scraper.test",
        webhook_secret=secret,
        webhook_allow_unsigned=False,
    )
    app = create_app(settings=settings, http_client=_mock_scraper())
    with TestClient(app) as client:
        with client.websocket_connect("/ws/live") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "system.hello"

            payload = {
                "schema": "sofascore.webhook/1",
                "sink": "gateway",
                "events": [
                    {
                        "stream": "live",
                        "seq": 202,
                        "type": "live.status_changed",
                        "ts": "2026-12-06T12:01:00Z",
                        "event_id": 777,
                        "sport": "basketball",
                        "tournament_id": 132,
                        "source": "push",
                        "data": {"status": "live"},
                    }
                ],
            }
            raw = json.dumps(payload).encode("utf-8")
            ts = int(time.time())
            sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
            resp = client.post(
                "/webhooks/sofascore",
                content=raw,
                headers={"X-Sofascore-Signature": f"t={ts},v1={sig}", "Content-Type": "application/json"},
            )
            assert resp.status_code == 200
            pushed = ws.receive_json()
            assert pushed["event_id"] == 777
            assert pushed["sport"] == "basketball"
            assert pushed["seq"] == 202
