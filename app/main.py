from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import io
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
import httpx

from app.broadcaster import LiveBroadcaster
from app.canonical import CANONICAL_LEAGUES, REVIEW_LOG, lookup_canonical_league
from app.config import GatewaySettings
from app.espn_provider import EspnProvider
from app.filgoal_provider import FilGoalH2HProvider
from app.flashscore_provider import FlashscoreMobiProvider
from app.fotmob_provider import FotMobLiveProvider
from app.kooora_provider import KoooraLiveProvider
from app.push_dispatcher import FirebasePushDispatcher
from app.score24_provider import Score24H2HProvider
from app.scores365_provider import Scores365Provider
from app.security import verify_sofascore_signature
from app.winwin_provider import WinWinProvider, merge_winwin_into_live

logger = logging.getLogger("scorelive.gateway")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

WEBHOOK_SCHEMA = "sofascore.webhook/1"


class GatewayState:
    def __init__(
        self,
        settings: GatewaySettings,
        http_client: Optional[httpx.AsyncClient] = None,
        espn_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.settings = settings
        self.broadcaster = LiveBroadcaster()
        self._injected_client = http_client
        self._injected_espn_client = espn_client
        self.client: Optional[httpx.AsyncClient] = http_client
        self.espn_client: Optional[httpx.AsyncClient] = espn_client
        self.espn: Optional[EspnProvider] = None
        self.fotmob: Optional[FotMobLiveProvider] = None
        self.winwin: Optional[WinWinProvider] = None
        self.flashscore: Optional[FlashscoreMobiProvider] = None
        self.score24: Optional[Score24H2HProvider] = None
        self.scores365: Optional[Scores365Provider] = None
        self.filgoal: Optional[FilGoalH2HProvider] = None
        self.kooora: Optional[KoooraLiveProvider] = None
        self.push: Optional[FirebasePushDispatcher] = None
        self._poll_task: Optional[asyncio.Task[None]] = None
        self._espn_poll_task: Optional[asyncio.Task[None]] = None
        self._live_snapshot_task: Optional[asyncio.Task[None]] = None
        self._search_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}
        self._h2h_cache: Dict[str, tuple[float, float, Dict[str, Any]]] = {}
        self._last_live_snapshot: Dict[int, Tuple[str, Optional[int], Optional[int], str]] = {}
        self._live_seq: int = 1000
        self._cached_live_payload: Optional[Dict[str, Any]] = None
        self._cached_live_ts: float = 0.0
        self._cached_live_sig: str = ""
        self._cached_live_by_id: Dict[str, Tuple[Any, ...]] = {}
        self._live_sse_queues: set[asyncio.Queue[str]] = set()

    @property
    def uses_espn(self) -> bool:
        return self.settings.data_provider in ("espn", "hybrid")

    @property
    def uses_scraper(self) -> bool:
        return self.settings.data_provider in ("scraper", "hybrid") and (
            bool(self.settings.scraper_base_url) or self._injected_client is not None
        )

    def upstream_headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {"Accept": "application/json"}
        token = self.settings.sofascore_scraper_token.strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def start(self) -> None:
        if self.client is None and self.settings.scraper_base_url:
            self.client = httpx.AsyncClient(
                base_url=self.settings.scraper_base_url,
                timeout=httpx.Timeout(self.settings.request_timeout_seconds),
            )
        if self.espn_client is None:
            self.espn_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.settings.request_timeout_seconds),
                follow_redirects=True,
            )
        self.espn = EspnProvider(
            self.espn_client,
            scoreboard_ttl=self.settings.espn_cache_ttl_seconds,
            static_ttl=self.settings.espn_static_cache_ttl_seconds,
        )
        self.fotmob = FotMobLiveProvider(espn_provider=self.espn)
        await self.fotmob.start()
        self.winwin = WinWinProvider()
        await self.winwin.start()
        self.flashscore = FlashscoreMobiProvider()
        await self.flashscore.start()
        self.score24 = Score24H2HProvider()
        await self.score24.start()
        self.scores365 = Scores365Provider()
        await self.scores365.start()
        self.filgoal = FilGoalH2HProvider()
        await self.filgoal.start()
        self.kooora = KoooraLiveProvider()
        await self.kooora.start()

        async def _fetch_push_events(match_id: str, home_name: str, away_name: str) -> Dict[str, Any]:
            if self.flashscore is not None and match_id.startswith("fs_"):
                return await self.flashscore.get_match_extra(home=home_name, away=away_name)
            return {"events": []}

        self.push = FirebasePushDispatcher(event_fetcher=_fetch_push_events)
        self.push.start()
        if self._injected_client is None and self.uses_scraper:
            self._poll_task = asyncio.create_task(self._poll_changes_loop())
        if self._injected_espn_client is None and self.uses_espn:
            self._espn_poll_task = asyncio.create_task(self._poll_espn_live_loop())
        if self._injected_client is None and self._injected_espn_client is None:
            self._live_snapshot_task = asyncio.create_task(self._live_snapshot_loop())

    async def stop(self) -> None:
        for task in (self._poll_task, self._espn_poll_task, self._live_snapshot_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self.client is not None and self._injected_client is None:
            await self.client.aclose()
        if self.espn_client is not None and self._injected_espn_client is None:
            await self.espn_client.aclose()
        if self.fotmob is not None:
            await self.fotmob.close()
        if self.winwin is not None:
            await self.winwin.close()
        if self.flashscore is not None:
            await self.flashscore.close()
        if self.score24 is not None:
            await self.score24.close()
        if self.scores365 is not None:
            await self.scores365.close()
        if self.filgoal is not None:
            await self.filgoal.close()
        if self.kooora is not None:
            await self.kooora.close()

    async def _poll_espn_live_loop(self) -> None:
        """Diffs live ESPN scoreboards and broadcasts score/status updates to connected WS/SSE clients."""
        while True:
            try:
                await asyncio.sleep(self.settings.espn_live_poll_seconds)
                if self.broadcaster.client_count == 0 or self.espn is None:
                    continue
                events = await self.espn.list_events(statuses=["live", "scheduled"], limit=60)
                self.broadcaster.last_poll_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                for ev in events:
                    eid = ev["id"]
                    status = str(ev.get("status") or "")
                    sc = ev.get("score") or {}
                    h_val = sc.get("home")
                    a_val = sc.get("away")
                    clock = str(ev.get("clock") or "")
                    sig = (status, h_val if isinstance(h_val, int) else None, a_val if isinstance(a_val, int) else None, clock)
                    prev = self._last_live_snapshot.get(eid)
                    self._last_live_snapshot[eid] = sig
                    if prev is None or prev == sig:
                        continue
                    self._live_seq += 1
                    ev_type = (
                        "live.score_changed"
                        if (prev[1] != sig[1] or prev[2] != sig[2])
                        else "live.status_changed"
                    )
                    await self.broadcaster.publish_envelope(
                        {
                            "stream": "live",
                            "seq": self._live_seq,
                            "type": ev_type,
                            "ts": self.broadcaster.last_poll_utc,
                            "event_id": eid,
                            "sport": ev.get("sport"),
                            "tournament_id": ev.get("tournament_id"),
                            "source": "espn_poll",
                            "data": ev,
                        },
                        from_webhook=False,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("ESPN live poll tick failed (%s)", type(exc).__name__)

    async def _poll_changes_loop(self) -> None:
        """Fallback diff poller reading stored `/api/v1/changes` from the optional scraper."""
        while True:
            try:
                await asyncio.sleep(self.settings.poll_fallback_seconds)
                if self.broadcaster.client_count == 0 or self.client is None:
                    continue
                params: Dict[str, Any] = {"limit": 50, "include": "names"}
                if self.broadcaster.last_change_seq > 0:
                    params["after_seq"] = self.broadcaster.last_change_seq
                resp = await self.client.get(
                    "/api/v1/changes",
                    params=params,
                    headers=self.upstream_headers(),
                )
                self.broadcaster.last_poll_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                if resp.status_code != 200:
                    continue
                body = resp.json()
                items = body.get("data") or []
                for item in items:
                    seq = item.get("seq")
                    if isinstance(seq, int) and seq > self.broadcaster.last_change_seq:
                        self.broadcaster.last_change_seq = seq
                    await self.broadcaster.publish_envelope(
                        {
                            "stream": "change",
                            "seq": seq,
                            "type": "change.recorded",
                            "ts": item.get("recorded_at_utc"),
                            "event_id": item.get("event_id"),
                            "sport": item.get("sport"),
                            "tournament_id": item.get("tournament_id"),
                            "source": "poll",
                            "data": item,
                        },
                        from_webhook=False,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Fallback poll tick failed (%s)", type(exc).__name__)

    async def refresh_live_snapshot(self) -> Dict[str, Any]:
        """Fetches merged Flashscore.mobi Arabic live (ultra-fast ~300ms, exact minute!)
        + FotMob live matches (never blocks on slow 8s WinWin), updates RAM snapshot,
        and broadcasts diffs to SSE clients."""
        from app.canonical import has_arabic_chars, resolve_english_name_wikidata

        fm_task = (
            asyncio.wait_for(self.fotmob.get_live(), timeout=4.5)
            if self.fotmob is not None
            else asyncio.sleep(0, result=None)
        )
        fs_task = (
            asyncio.wait_for(self.flashscore.get_all_matches(live_only=True), timeout=5.0)
            if self.flashscore is not None
            else asyncio.sleep(0, result=None)
        )
        fm_res, fs_res = await asyncio.gather(fm_task, fs_task, return_exceptions=True)
        matches: List[Dict[str, Any]] = []
        if isinstance(fs_res, dict):
            # Flashscore Arabic/CAF/AFC live goes FIRST for exact real-time minute accuracy
            matches.extend(fs_res.get("matches") or [])
        if isinstance(fm_res, dict):
            existing_keys = {
                f"{str((m.get('home') or {}).get('name') or '').lower()}|{str((m.get('away') or {}).get('name') or '').lower()}"
                for m in matches
            }
            for m in fm_res.get("matches") or []:
                k = f"{str((m.get('home') or {}).get('name') or '').lower()}|{str((m.get('away') or {}).get('name') or '').lower()}"
                if k not in existing_keys:
                    matches.append(m)

        # Cross-verify any CAF/Arabic match claiming "live" > 115 min after kickoff with Kooora
        # so finished CAF matches immediately close to FT even if WinWin lags!
        if self.kooora is not None:
            now_utc = datetime.now(timezone.utc)
            for m in matches:
                st = m.get("status")
                if not isinstance(st, dict) or not st.get("live"):
                    continue
                if not str(m.get("id") or "").startswith("ww_"):
                    continue
                utc_s = str(st.get("utcTime") or "").strip()
                if not utc_s:
                    continue
                try:
                    kdt = datetime.fromisoformat(utc_s.replace("Z", "+00:00"))
                    if kdt.tzinfo is None:
                        kdt = kdt.replace(tzinfo=timezone.utc)
                    elapsed_min = (now_utc - kdt).total_seconds() / 60.0
                except ValueError:
                    elapsed_min = 0.0
                if elapsed_min >= 115.0:
                    h_name = str((m.get("home") or {}).get("name") or "")
                    a_name = str((m.get("away") or {}).get("name") or "")
                    if h_name and a_name:
                        try:
                            kr = await asyncio.wait_for(
                                self.kooora.get_match_extra(
                                    home=h_name,
                                    away=a_name,
                                    date_str=utc_s[:10],
                                ),
                                timeout=3.5,
                            )
                            if kr.get("found"):
                                kst = kr.get("status")
                                if kst == "finished":
                                    st["live"] = False
                                    st["finished"] = True
                                    st["started"] = True
                                    st["minute"] = None
                                    if kr.get("home_score") is not None:
                                        m["home"]["score"] = kr["home_score"]
                                    if kr.get("away_score") is not None:
                                        m["away"]["score"] = kr["away_score"]
                                elif kst in ("live", "ht"):
                                    if kr.get("minute") is not None:
                                        st["minute"] = "HT" if kst == "ht" else kr["minute"]
                                    if kr.get("home_score") is not None:
                                        m["home"]["score"] = kr["home_score"]
                                    if kr.get("away_score") is not None:
                                        m["away"]["score"] = kr["away_score"]
                        except Exception:
                            pass

        # Enrich any remaining Arabic team names in live matches via cached Wikidata lookup
        if self.espn_client is not None:
            for m in matches:
                lid = str(m.get("league_id") or "")
                for side in ("home", "away"):
                    team = m.get(side)
                    if isinstance(team, dict) and has_arabic_chars(str(team.get("name") or "")):
                        en_name = await resolve_english_name_wikidata(
                            str(team.get("name") or ""),
                            self.espn_client,
                            league_id=lid,
                        )
                        if en_name and not has_arabic_chars(en_name):
                            team["name"] = en_name
                            team["nameEn"] = en_name
                            team["shortName"] = en_name

        ts_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        payload = {"count": len(matches), "matches": matches, "ts": ts_iso}
        new_by_id: Dict[str, Tuple[Any, ...]] = {}
        delta_matches: List[Dict[str, Any]] = []
        for m in matches:
            mid = str(m.get("id") or "")
            if not mid:
                continue
            st_obj = m.get("status") or {}
            h_obj = m.get("home") or {}
            a_obj = m.get("away") or {}
            row_sig = (
                h_obj.get("score"),
                a_obj.get("score"),
                h_obj.get("redCards"),
                a_obj.get("redCards"),
                st_obj.get("minute"),
                st_obj.get("finished"),
                st_obj.get("live"),
            )
            new_by_id[mid] = row_sig
            if self._cached_live_by_id.get(mid) != row_sig:
                delta_matches.append(m)

        sig = json.dumps(list(new_by_id.items()), separators=(",", ":"))
        changed = sig != self._cached_live_sig
        had_prev = bool(self._cached_live_by_id)
        self._cached_live_payload = payload
        self._cached_live_ts = time.monotonic()
        self._cached_live_sig = sig
        self._cached_live_by_id = new_by_id

        if changed and self._live_sse_queues:
            if had_prev and delta_matches and len(delta_matches) < len(matches):
                # True Delta SSE: send ONLY the changed matches (~200-600 bytes instead of 40KB!)
                delta_payload = {
                    "type": "delta",
                    "count": len(delta_matches),
                    "matches": delta_matches,
                    "ts": ts_iso,
                }
                frame = f"event: delta\ndata: {json.dumps(delta_payload, ensure_ascii=False)}\n\n"
            else:
                frame = f"event: snapshot\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            for q in list(self._live_sse_queues):
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(frame)
                except asyncio.QueueFull:
                    pass
        if self.push is not None:
            asyncio.create_task(self.push.process_live_matches(matches))
        return payload

    async def _live_snapshot_loop(self) -> None:
        """Continuously refreshes the RAM live snapshot (every 10s while live matches
        or SSE subscribers are active, 25s when idle) so `/live` stays fresh and
        `/live/stream` pushes score/minute deltas rapidly."""
        await asyncio.sleep(10.0)
        while True:
            live_count = 0
            try:
                snap = await self.refresh_live_snapshot()
                live_count = int(snap.get("count") or 0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Live snapshot loop error (%s)", type(exc).__name__)
            interval = 10.0 if (live_count > 0 or self._live_sse_queues) else 25.0
            await asyncio.sleep(interval)


def create_app(
    settings: Optional[GatewaySettings] = None,
    http_client: Optional[httpx.AsyncClient] = None,
    espn_client: Optional[httpx.AsyncClient] = None,
) -> FastAPI:
    cfg = settings or GatewaySettings()
    state = GatewayState(cfg, http_client=http_client, espn_client=espn_client)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await state.start()
        try:
            yield
        finally:
            await state.stop()

    app = FastAPI(
        title="ScoreLive Mobile Gateway",
        description="Read-only mobile API gateway (ESPN JSON + optional SofaScore Scraper + WebSocket/SSE broadcaster).",
        version="2.0.0",
        lifespan=lifespan,
    )
    app.state.gateway = state

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.parsed_cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    async def proxy_get(
        path: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> JSONResponse:
        if state.client is None:
            raise HTTPException(status_code=503, detail="Scraper upstream not configured")
        cleaned = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            resp = await state.client.get(path, params=cleaned, headers=state.upstream_headers())
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=502,
                detail={"code": "upstream_unreachable", "message": f"Scraper unreachable: {type(exc).__name__}"},
            ) from exc
        try:
            payload = resp.json()
        except ValueError:
            payload = {"error": {"code": "upstream_invalid", "message": "Invalid JSON from scraper"}}
        return JSONResponse(status_code=resp.status_code, content=payload)

    @app.get("/push/status")
    async def push_status() -> Dict[str, Any]:
        if state.push is None:
            return {"enabled": False, "mode": "render_free_fcm", "initNote": "not_started"}
        return state.push.status()

    @app.post("/push/register")
    async def push_register(request: Request) -> JSONResponse:
        if state.push is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "push_not_started"})
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="invalid_json")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="invalid_payload")
        res = await asyncio.to_thread(state.push.register_device_sync, body)
        return JSONResponse(status_code=200 if res.get("ok") else 400, content=res)

    @app.post("/push/test")
    async def push_test(request: Request) -> JSONResponse:
        if state.push is None:
            return JSONResponse(status_code=503, content={"ok": False, "error": "push_not_started"})
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="invalid_json")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="invalid_payload")
        token = str(body.get("token") or "").strip()
        locale = str(body.get("localeCode") or "en")
        sample_team = body.get("teamName")
        res = await asyncio.to_thread(
            state.push.send_test_push_sync,
            token,
            locale,
            str(sample_team) if sample_team else None,
        )
        return JSONResponse(status_code=200 if res.get("ok") else 400, content=res)

    @app.get("/health")
    async def health() -> Dict[str, Any]:
        upstream_ok = False
        upstream_status: Optional[int] = None
        espn_ok = False
        if state.uses_espn and state.espn is not None:
            espn_ok = await state.espn.health_check()
            if espn_ok:
                upstream_ok = True
                upstream_status = 200
        if state.client is not None and (state.uses_scraper or not upstream_ok):
            try:
                r = await state.client.get("/api/v1/health", headers=state.upstream_headers())
                upstream_status = r.status_code
                if r.status_code == 200:
                    upstream_ok = True
            except httpx.RequestError:
                pass
        return {
            "status": "ok",
            "provider": cfg.data_provider,
            "espn_ok": espn_ok,
            "upstream_ok": upstream_ok,
            "upstream_status": upstream_status,
            "live_clients": state.broadcaster.client_count,
            "last_webhook_utc": state.broadcaster.last_webhook_utc,
            "last_poll_utc": state.broadcaster.last_poll_utc,
        }

    # --- Signed webhook receiver from `ssc watch` ---
    @app.post("/webhooks/sofascore")
    async def receive_webhook(
        request: Request,
        x_sofascore_signature: Optional[str] = Header(default=None, alias="X-Sofascore-Signature"),
    ) -> Dict[str, Any]:
        raw_body = await request.body()
        if not cfg.webhook_allow_unsigned:
            if not verify_sofascore_signature(
                cfg.webhook_secret,
                x_sofascore_signature,
                raw_body,
                tolerance_seconds=cfg.webhook_tolerance_seconds,
            ):
                raise HTTPException(status_code=401, detail="Invalid webhook signature")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

        if payload.get("schema") != WEBHOOK_SCHEMA or not isinstance(payload.get("events"), list):
            raise HTTPException(status_code=400, detail="Unsupported webhook schema")

        delivered = 0
        deduplicated = 0
        for env in payload["events"]:
            if not isinstance(env, dict):
                continue
            accepted = await state.broadcaster.publish_envelope(env, from_webhook=True)
            if accepted:
                delivered += 1
            else:
                deduplicated += 1

        return {"status": "ok", "delivered": delivered, "deduplicated": deduplicated}

    # --- Real-time WebSocket & SSE ---
    @app.websocket("/ws/live")
    async def ws_live(websocket: WebSocket) -> None:
        sub = await state.broadcaster.register_ws(websocket)
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("type") == "ping":
                    await websocket.send_json({"type": "pong", "ts": datetime.now(timezone.utc).isoformat()})
                    continue
                subscribe = msg.get("subscribe")
                if isinstance(subscribe, dict):
                    sports = subscribe.get("sports")
                    if isinstance(sports, list):
                        sub.sports = {str(s) for s in sports if s}
                    event_ids = subscribe.get("event_ids")
                    if isinstance(event_ids, list):
                        sub.event_ids = {int(e) for e in event_ids if isinstance(e, int)}
                    await websocket.send_json(
                        {
                            "type": "system.subscribed",
                            "sports": sorted(sub.sports),
                            "event_ids": sorted(sub.event_ids),
                        }
                    )
        except WebSocketDisconnect:
            pass
        finally:
            await state.broadcaster.unregister_ws(sub)

    @app.get("/api/mobile/v1/live/stream")
    async def sse_live(request: Request) -> StreamingResponse:
        queue = await state.broadcaster.register_sse()

        async def event_generator():
            try:
                hello = {
                    "type": "system.hello",
                    "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                }
                yield f"event: system.hello\ndata: {json.dumps(hello)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        line = await asyncio.wait_for(queue.get(), timeout=20.0)
                        yield line
                    except asyncio.TimeoutError:
                        yield ": heartbeat\n\n"
            finally:
                await state.broadcaster.unregister_sse(queue)

        return StreamingResponse(event_generator(), media_type="text/event-stream")

    # --- Read-only Mobile API endpoints ---
    @app.get("/api/mobile/v1/sports")
    async def list_sports() -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            data = state.espn.list_sports()
            return JSONResponse(content={"data": data, "page": {"limit": len(data), "next_cursor": None}})
        return await proxy_get("/api/v1/sports")

    @app.get("/api/mobile/v1/sports/{slug}")
    async def get_sport(slug: str) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            item = state.espn.get_sport(slug)
            if item is not None:
                return JSONResponse(content={"data": item})
            if not state.uses_scraper:
                raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Sport not found"})
        return await proxy_get(f"/api/v1/sports/{slug}")

    @app.get("/api/mobile/v1/events")
    async def list_events(
        sport: Optional[str] = None,
        tournament: Optional[List[int]] = Query(default=None),
        season: Optional[List[int]] = Query(default=None),
        participant: Optional[List[int]] = Query(default=None),
        status: Optional[List[str]] = Query(default=None),
        from_: Optional[str] = Query(default=None, alias="from"),
        to: Optional[str] = None,
        q: Optional[str] = None,
        sort: str = "-start_utc",
        include: Optional[List[str]] = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        cursor: Optional[str] = None,
    ) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            items = await state.espn.list_events(
                sport=sport,
                tournament_ids=tournament,
                statuses=status,
                from_utc=from_,
                q=q,
                limit=limit,
            )
            if items or not state.uses_scraper:
                return JSONResponse(content={"data": items, "page": {"limit": limit, "next_cursor": None}})
        params: Dict[str, Any] = {
            "sport": sport,
            "tournament": tournament,
            "season": season,
            "participant": participant,
            "status": status,
            "from": from_,
            "to": to,
            "q": q,
            "sort": sort,
            "include": include,
            "limit": limit,
            "cursor": cursor,
        }
        return await proxy_get("/api/v1/events", params)

    @app.get("/api/mobile/v1/events/{event_id}")
    async def get_event(event_id: int) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            ev = await state.espn.get_event(event_id)
            if ev is not None:
                return JSONResponse(content={"data": ev})
            if not state.uses_scraper:
                raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Event not found"})
        return await proxy_get(f"/api/v1/events/{event_id}")

    @app.get("/api/mobile/v1/events/{event_id}/extra")
    async def get_event_extra(event_id: int) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            extra = await state.espn.get_event_extra(event_id)
            if extra.get("venue") is not None or not state.uses_scraper:
                return JSONResponse(content={"data": extra})
        return await proxy_get(f"/api/v1/events/{event_id}/extra")

    @app.get("/api/mobile/v1/events/{event_id}/slices")
    async def list_event_slices(event_id: int) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            slices = await state.espn.list_event_slices(event_id)
            if slices or not state.uses_scraper:
                return JSONResponse(content={"data": slices})
        return await proxy_get(f"/api/v1/events/{event_id}/slices")

    @app.get("/api/mobile/v1/events/{event_id}/slices/{key}")
    async def get_event_slice(event_id: int, key: str, sub: str = "") -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            sl = await state.espn.get_event_slice(event_id, key)
            if sl is not None:
                return JSONResponse(content=sl)
            if not state.uses_scraper:
                return JSONResponse(content={"data": {}})
        return await proxy_get(f"/api/v1/events/{event_id}/slices/{key}", {"sub": sub})

    @app.get("/api/mobile/v1/events/{event_id}/odds")
    async def list_event_odds(event_id: int) -> JSONResponse:
        if state.uses_espn and not state.uses_scraper:
            return JSONResponse(content={"data": []})
        return await proxy_get(f"/api/v1/events/{event_id}/odds")

    @app.get("/api/mobile/v1/events/{event_id}/odds/{key}")
    async def get_event_odds_snapshots(
        event_id: int,
        key: str,
        sub: Optional[str] = None,
        history: bool = True,
    ) -> JSONResponse:
        if state.uses_espn and not state.uses_scraper:
            return JSONResponse(content={"data": {}})
        return await proxy_get(
            f"/api/v1/events/{event_id}/odds/{key}",
            {"sub": sub, "history": history},
        )

    @app.get("/api/mobile/v1/tournaments")
    async def list_tournaments(
        sport: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: Optional[str] = None,
    ) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            items = state.espn.list_tournaments(sport=sport, q=q, limit=limit)
            if items or not state.uses_scraper:
                return JSONResponse(content={"data": items, "page": {"limit": limit, "next_cursor": None}})
        return await proxy_get(
            "/api/v1/tournaments",
            {"sport": sport, "q": q, "limit": limit, "cursor": cursor},
        )

    @app.get("/api/mobile/v1/tournaments/{tournament_id}")
    async def get_tournament(tournament_id: int) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            item = state.espn.get_tournament(tournament_id)
            if item is not None:
                return JSONResponse(content={"data": item})
            if not state.uses_scraper:
                raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Tournament not found"})
        return await proxy_get(f"/api/v1/tournaments/{tournament_id}")

    @app.get("/api/mobile/v1/tournaments/{tournament_id}/seasons")
    async def list_tournament_seasons(
        tournament_id: int,
        include: Optional[List[str]] = Query(default=None),
    ) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            items = state.espn.list_tournament_seasons(tournament_id)
            if items or not state.uses_scraper:
                return JSONResponse(content={"data": items})
        return await proxy_get(
            f"/api/v1/tournaments/{tournament_id}/seasons",
            {"include": include},
        )

    @app.get("/api/mobile/v1/seasons/{season_id}")
    async def get_season(season_id: int) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            item = state.espn.get_season(season_id)
            if item is not None:
                return JSONResponse(content={"data": item})
            if not state.uses_scraper:
                raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Season not found"})
        return await proxy_get(f"/api/v1/seasons/{season_id}")

    @app.get("/api/mobile/v1/seasons/{season_id}/standings")
    async def get_season_standings(
        season_id: int,
        table: Optional[str] = None,
    ) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            standings = await state.espn.get_standings(season_id)
            if standings is not None:
                return JSONResponse(content={"data": standings})
            if not state.uses_scraper:
                return JSONResponse(content={"data": {"tables": []}})
        return await proxy_get(f"/api/v1/seasons/{season_id}/standings", {"table": table})

    @app.get("/api/mobile/v1/seasons/{season_id}/slices")
    async def list_season_slices(season_id: int) -> JSONResponse:
        if state.uses_espn and not state.uses_scraper:
            return JSONResponse(content={"data": []})
        return await proxy_get(f"/api/v1/seasons/{season_id}/slices")

    @app.get("/api/mobile/v1/seasons/{season_id}/slices/{key}")
    async def get_season_slice(season_id: int, key: str, sub: str = "") -> JSONResponse:
        if state.uses_espn and not state.uses_scraper:
            return JSONResponse(content={"data": {}})
        return await proxy_get(f"/api/v1/seasons/{season_id}/slices/{key}", {"sub": sub})

    @app.get("/api/mobile/v1/teams/{team_id}")
    async def get_team(
        team_id: int,
        sport: Optional[str] = None,
        league: Optional[str] = None,
    ) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            team = await state.espn.get_team(team_id, sport=sport, league=league)
            if team is not None:
                return JSONResponse(content={"data": team})
            if not state.uses_scraper:
                raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Team not found"})
        return await proxy_get(f"/api/v1/teams/{team_id}")

    @app.get("/api/mobile/v1/players/{player_id}")
    async def get_player(player_id: int, sport: Optional[str] = None) -> JSONResponse:
        if state.uses_espn and state.espn is not None:
            player = await state.espn.get_player(player_id, sport=sport)
            if player is not None:
                return JSONResponse(content={"data": player})
            if not state.uses_scraper:
                raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Player not found"})

        if state.client is None:
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Player not found"})
        team_data: Optional[Dict[str, Any]] = None
        events: List[Dict[str, Any]] = []
        try:
            t_resp = await state.client.get(f"/api/v1/teams/{player_id}", headers=state.upstream_headers())
            if t_resp.status_code == 200:
                team_data = t_resp.json().get("data")
            e_resp = await state.client.get(
                "/api/v1/events",
                params={"participant": player_id, "limit": 20, "sort": "-start_utc"},
                headers=state.upstream_headers(),
            )
            if e_resp.status_code == 200:
                events = e_resp.json().get("data") or []
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail=f"Scraper unreachable: {type(exc).__name__}") from exc

        if team_data is None and not events:
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Player not found in store"})

        return JSONResponse(
            content={
                "data": {
                    "id": player_id,
                    "participant": team_data,
                    "recent_events": events,
                }
            }
        )

    @app.get("/api/mobile/v1/search")
    async def search(
        q: str = Query(min_length=1, max_length=100),
        sport: Optional[str] = None,
        live: bool = False,
    ) -> JSONResponse:
        cache_key = f"{cfg.data_provider}|{q.strip().lower()}|{sport or ''}|{int(live)}"
        cached = state._search_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 120.0:
            return JSONResponse(content=cached[1])

        if state.uses_espn and state.espn is not None:
            results = await state.espn.search(q, sport=sport)
            if results["catalog"] or results["events"] or not state.uses_scraper:
                payload = {"data": results}
                state._search_cache[cache_key] = (time.monotonic(), payload)
                return JSONResponse(
                    content=payload,
                    headers={"Cache-Control": "public, max-age=15, stale-while-revalidate=45"},
                )

        if state.client is None:
            return JSONResponse(content={"data": {"catalog": [], "events": [], "remote": []}})

        results_scraper: Dict[str, Any] = {"catalog": [], "events": [], "remote": []}
        try:
            suggest_task = state.client.get(
                "/api/v1/catalog/suggest",
                params={"q": q, "sport": sport, "limit": 15} if sport else {"q": q, "limit": 15},
                headers=state.upstream_headers(),
            )
            events_task = state.client.get(
                "/api/v1/events",
                params={"q": q, "sport": sport, "limit": 20} if sport else {"q": q, "limit": 20},
                headers=state.upstream_headers(),
            )
            suggest_resp, events_resp = await asyncio.gather(suggest_task, events_task)
            if suggest_resp.status_code == 200:
                results_scraper["catalog"] = suggest_resp.json().get("data") or []
            if events_resp.status_code == 200:
                results_scraper["events"] = events_resp.json().get("data") or []

            if live and len(q.strip()) >= 2:
                body: Dict[str, Any] = {"q": q.strip(), "kinds": ["tournament", "team", "player"]}
                if sport:
                    body["sport"] = sport
                remote_resp = await state.client.post(
                    "/api/v1/tournaments/search",
                    json=body,
                    headers=state.upstream_headers(),
                )
                if remote_resp.status_code == 200:
                    results_scraper["remote"] = remote_resp.json().get("data") or []
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail=f"Scraper unreachable: {type(exc).__name__}") from exc

        payload = {"data": results_scraper}
        state._search_cache[cache_key] = (time.monotonic(), payload)
        return JSONResponse(content=payload)

    @app.get("/api/mobile/v1/changes")
    async def list_changes(
        sport: Optional[str] = None,
        after_seq: Optional[int] = None,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> JSONResponse:
        if state.uses_espn and not state.uses_scraper:
            return JSONResponse(content={"data": []})
        return await proxy_get(
            "/api/v1/changes",
            {"sport": sport, "after_seq": after_seq, "limit": limit, "include": "names"},
        )

    @app.get("/api/mobile/v1/odds/providers")
    async def list_odds_providers() -> JSONResponse:
        if state.uses_espn and not state.uses_scraper:
            return JSONResponse(content={"data": []})
        return await proxy_get("/api/v1/odds/providers")

    # ── Render Live FotMob Endpoints (with TTL cache + stale-on-error fallback) ──

    @app.get("/live")
    async def fotmob_live() -> JSONResponse:
        if state.fotmob is None and state.winwin is None:
            raise HTTPException(status_code=503, detail="Live providers not initialized")
        # Zero-wait RAM fast path when background 15s snapshot is fresh (<45s)
        if state._cached_live_payload is not None and (time.monotonic() - state._cached_live_ts) < 45.0:
            return JSONResponse(
                content=state._cached_live_payload,
                headers={"Cache-Control": "public, max-age=12, stale-while-revalidate=60"},
            )
        try:
            payload = await state.refresh_live_snapshot()
            return JSONResponse(
                content=payload,
                headers={"Cache-Control": "public, max-age=12, stale-while-revalidate=60"},
            )
        except Exception as exc:
            if state._cached_live_payload is not None:
                return JSONResponse(
                    content=state._cached_live_payload,
                    headers={"Cache-Control": "public, max-age=5, stale-while-revalidate=60"},
                )
            raise HTTPException(status_code=503, detail=f"Live data unavailable: {exc}") from exc

    @app.get("/live/stream")
    async def live_matches_sse(request: Request) -> StreamingResponse:
        """Real-time Server-Sent Events stream pushing live match snapshots & score/minute diffs."""
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=32)
        state._live_sse_queues.add(queue)

        async def event_gen():
            try:
                # Immediately emit current RAM snapshot (or fetch once if cold)
                snap = state._cached_live_payload
                if snap is None:
                    try:
                        snap = await state.refresh_live_snapshot()
                    except Exception:
                        snap = {"count": 0, "matches": [], "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
                yield f"event: snapshot\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        frame = await asyncio.wait_for(queue.get(), timeout=20.0)
                        yield frame
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                state._live_sse_queues.discard(queue)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/flashscore/arabic-matches")
    async def flashscore_arabic_matches(
        date: Optional[str] = Query(default=None),
        live_only: bool = Query(default=False),
    ) -> JSONResponse:
        if state.flashscore is None:
            raise HTTPException(status_code=503, detail="Flashscore provider not initialized")
        payload = await state.flashscore.get_arabic_matches(
            date_str=date,
            live_only=live_only,
        )
        return JSONResponse(
            content=payload,
            headers={"Cache-Control": "public, max-age=8, stale-while-revalidate=20"},
        )

    @app.get("/flashscore/all-matches")
    async def flashscore_all_matches(
        date: Optional[str] = Query(default=None),
        live_only: bool = Query(default=False),
    ) -> JSONResponse:
        if state.flashscore is None:
            raise HTTPException(status_code=503, detail="Flashscore provider not initialized")
        payload = await state.flashscore.get_all_matches(
            date_str=date,
            live_only=live_only,
        )
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        is_today = not date or date[:10] == today_str
        cc = (
            "public, max-age=10, stale-while-revalidate=25"
            if (is_today or live_only)
            else "public, max-age=300, stale-while-revalidate=1800"
        )
        return JSONResponse(content=payload, headers={"Cache-Control": cc})

    @app.get("/winwin/matches")
    async def winwin_matches(
        arabic_only: bool = Query(default=False),
        live_only: bool = Query(default=False),
        date: Optional[str] = Query(default=None),
    ) -> JSONResponse:
        if state.winwin is None:
            raise HTTPException(status_code=503, detail="WinWin provider not initialized")
        try:
            payload = await state.winwin.get_matches(
                date=date,
                arabic_only=arabic_only,
                live_only=live_only,
            )
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            is_today_req = not date or date == today_str
            cc = (
                "public, max-age=30, stale-while-revalidate=120"
                if is_today_req
                else "public, max-age=300, stale-while-revalidate=1800"
            )
            return JSONResponse(content=payload, headers={"Cache-Control": cc})
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"WinWin data unavailable: {exc}") from exc

    @app.get("/winwin/league/{league_id}/standings")
    async def winwin_league_standings(league_id: str) -> JSONResponse:
        if state.winwin is None:
            raise HTTPException(status_code=503, detail="WinWin provider not initialized")
        try:
            return JSONResponse(content=await state.winwin.get_standings(league_id))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"WinWin standings unavailable: {exc}") from exc

    @app.get("/winwin/league/{league_id}/matches")
    async def winwin_league_matches(league_id: str) -> JSONResponse:
        if state.winwin is None:
            raise HTTPException(status_code=503, detail="WinWin provider not initialized")
        try:
            return JSONResponse(content=await state.winwin.get_league_matches(league_id))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"WinWin league matches unavailable: {exc}") from exc

    @app.get("/winwin/league/{league_id}/extra")
    async def winwin_league_extra(league_id: str) -> JSONResponse:
        if state.winwin is None:
            raise HTTPException(status_code=503, detail="WinWin provider not initialized")
        try:
            return JSONResponse(content=await state.winwin.get_league_scorers_and_news(league_id))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"WinWin league extra unavailable: {exc}") from exc

    @app.get("/winwin/match/{match_id}")
    async def winwin_match_summary(match_id: str, status: str = Query(default="ended")) -> JSONResponse:
        if state.winwin is None:
            raise HTTPException(status_code=503, detail="WinWin provider not initialized")
        try:
            return JSONResponse(content=await state.winwin.get_match_summary(match_id, status_hint=status))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"WinWin match unavailable: {exc}") from exc

    @app.get("/winwin/team/{team_id}")
    async def winwin_team(team_id: str) -> JSONResponse:
        if state.winwin is None:
            raise HTTPException(status_code=503, detail="WinWin provider not initialized")
        try:
            return JSONResponse(content=await state.winwin.get_team(team_id))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"WinWin team unavailable: {exc}") from exc

    @app.get("/winwin/teams")
    async def winwin_arabic_teams(q: str = Query(default="")) -> JSONResponse:
        if state.winwin is None:
            raise HTTPException(status_code=503, detail="WinWin provider not initialized")
        try:
            return JSONResponse(content=await state.winwin.get_arabic_teams(query=q))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"WinWin teams unavailable: {exc}") from exc

    _media_cache: Dict[str, Tuple[bytes, str]] = {}

    @app.get("/canonical/leagues")
    async def canonical_leagues_list() -> JSONResponse:
        return JSONResponse(
            content={
                "count": len(CANONICAL_LEAGUES),
                "leagues": [
                    {
                        "canonical_id": e.canonical_id,
                        "espn_slug": e.espn_slug,
                        "winwin_id": f"ww_{e.winwin_id}" if e.winwin_id else None,
                        "name_en": e.name_en,
                        "name_ar": e.name_ar,
                        "country": e.country,
                        "is_arabic": e.is_arabic,
                        "confidence": e.confidence,
                    }
                    for e in CANONICAL_LEAGUES
                ],
            }
        )

    @app.get("/canonical/review-log")
    async def canonical_review_log() -> JSONResponse:
        return JSONResponse(content={"count": len(REVIEW_LOG), "items": REVIEW_LOG})

    @app.get("/media/logo")
    async def media_logo_resolver(
        name: str = Query(..., min_length=2),
        kind: str = Query(default="team"),
        country: Optional[str] = Query(default=None),
    ) -> Response:
        """Resolves & serves a verified PNG logo for ANY club or league missing an ESPN icon."""
        clean_name = name.strip().lower()
        clean_country = (country or "").strip().lower()
        # Never return England Premier League / Saudi Al Ittihad for unscoped generic names
        if kind == "league" and not clean_country and clean_name in (
            "premier league", "ligue 1", "ligue 2", "serie a", "serie b", "la liga", "liga", "bundesliga", "super league"
        ):
            raise HTTPException(status_code=404, detail="Ambiguous league without country")
        ck = f"logo_bytes|{kind}|{clean_country}|{clean_name}"
        if ck in _media_cache:
            data, ctype = _media_cache[ck]
            return Response(
                content=data,
                media_type=ctype,
                headers={"Cache-Control": "public, max-age=2592000"},
            )
        if state.scores365 is None:
            raise HTTPException(status_code=503, detail="Logo resolver unavailable")
        logo_url = await state.scores365.resolve_logo_url(kind=kind, name=name)
        if not logo_url:
            raise HTTPException(status_code=404, detail="Logo not found")
        if state.scores365._client is None:
            await state.scores365.start()
        assert state.scores365._client is not None
        resp = await state.scores365._client.get(logo_url)
        if resp.status_code != 200 or not resp.content:
            raise HTTPException(status_code=404, detail="Logo image fetch failed")
        ctype = resp.headers.get("content-type", "image/png")
        if len(_media_cache) > 800:
            _media_cache.pop(next(iter(_media_cache)))
        _media_cache[ck] = (resp.content, ctype)
        return Response(
            content=resp.content,
            media_type=ctype,
            headers={"Cache-Control": "public, max-age=2592000"},
        )

    @app.get("/media/image")
    async def media_image_proxy(
        url: str = Query(...),
        size: int = Query(default=256, ge=32, le=512),
        crop: str = Query(default="face"),
    ) -> Response:
        if not (url.startswith("https://") or url.startswith("http://")):
            raise HTTPException(status_code=400, detail="Invalid image URL")
        ck = f"{url}|{size}|{crop}"
        if ck in _media_cache:
            data, ctype = _media_cache[ck]
            return Response(
                content=data,
                media_type=ctype,
                headers={"Cache-Control": "public, max-age=2592000"},
            )
        if state.winwin is not None:
            await state.winwin.start()
        client = state.winwin._client if state.winwin is not None else state.espn_client
        if client is None:
            raise HTTPException(status_code=503, detail="HTTP client unavailable")
        resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code != 200:
            raise HTTPException(status_code=404, detail="Upstream image unavailable")
        raw_bytes = resp.content
        ctype = resp.headers.get("content-type", "image/webp")
        out_bytes = raw_bytes
        if crop == "face" and "svg" not in ctype.lower():
            try:
                from PIL import Image, ImageOps

                im = Image.open(io.BytesIO(raw_bytes))
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGBA")
                fitted = ImageOps.fit(
                    im,
                    (size, size),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.25),
                )
                buf = io.BytesIO()
                fitted.save(buf, format="WEBP", quality=86)
                out_bytes = buf.getvalue()
                ctype = "image/webp"
            except Exception:
                pass
        if len(_media_cache) > 500:
            _media_cache.pop(next(iter(_media_cache)))
        _media_cache[ck] = (out_bytes, ctype)
        return Response(
            content=out_bytes,
            media_type=ctype,
            headers={"Cache-Control": "public, max-age=2592000"},
        )

    @app.get("/standings/{league_id}")
    async def fotmob_standings(league_id: str) -> JSONResponse:
        canon = lookup_canonical_league(league_id)
        if (league_id.startswith("ww_") or (canon and canon.is_arabic and canon.winwin_id)) and state.winwin is not None:
            try:
                ww_payload = await state.winwin.get_standings(league_id)
                if (ww_payload.get("data") or {}).get("standings"):
                    return JSONResponse(content=ww_payload)
            except Exception as exc:
                logger.warning("WinWin standings fallback for %s (%s)", league_id, exc)
                if league_id.startswith("ww_") and canon is None:
                    raise HTTPException(status_code=503, detail=f"WinWin standings unavailable: {exc}") from exc
        if state.fotmob is None:
            raise HTTPException(status_code=503, detail="FotMob provider not initialized")
        try:
            target_id = canon.canonical_id if canon else league_id
            payload = await state.fotmob.get_standings(target_id)
            return JSONResponse(content=payload)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Standings unavailable: {exc}") from exc

    @app.get("/match/{match_id}")
    async def fotmob_match(match_id: str) -> JSONResponse:
        if match_id.startswith("ww_") and state.winwin is not None:
            try:
                return JSONResponse(content=await state.winwin.get_match_summary(match_id))
            except Exception as exc:
                raise HTTPException(status_code=503, detail=f"WinWin match unavailable: {exc}") from exc
        if state.fotmob is None:
            raise HTTPException(status_code=503, detail="FotMob provider not initialized")
        try:
            payload = await state.fotmob.get_match(match_id)
            return JSONResponse(content=payload)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Match details unavailable: {exc}") from exc

    @app.get("/team/{team_id}")
    async def fotmob_team(team_id: str) -> JSONResponse:
        if team_id.startswith("ww_") and state.winwin is not None:
            try:
                return JSONResponse(content=await state.winwin.get_team(team_id))
            except Exception as exc:
                raise HTTPException(status_code=503, detail=f"WinWin team unavailable: {exc}") from exc
        if state.fotmob is None:
            raise HTTPException(status_code=503, detail="FotMob provider not initialized")
        try:
            payload = await state.fotmob.get_team(team_id)
            return JSONResponse(content=payload)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Team details unavailable: {exc}") from exc

    @app.get("/player/{player_id}")
    async def fotmob_player(player_id: str) -> JSONResponse:
        if state.fotmob is None:
            raise HTTPException(status_code=503, detail="FotMob provider not initialized")
        try:
            payload = await state.fotmob.get_player(player_id)
            return JSONResponse(content=payload)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Player details unavailable: {exc}") from exc


    @app.get("/fallback/lineups")
    async def fallback_lineups(
        home: str = Query(..., min_length=2),
        away: str = Query(..., min_length=2),
        date: Optional[str] = Query(default=None),
    ) -> JSONResponse:
        # 1. Prefer 365Scores (exact real formation, GK/DEF/MID/FWD positions, full names & ratings!)
        if state.scores365 is not None:
            try:
                s365 = await state.scores365.get_lineups(home=home, away=away, date_str=date)
                if s365.get("found"):
                    return JSONResponse(content=s365)
            except Exception as exc:
                logger.warning("365Scores lineup fallback failed: %s", exc)
        # 2. Kooora.com (real-time CAF Champions League & Arabic confirmed lineups!)
        if state.kooora is not None:
            try:
                kr = await state.kooora.get_lineups(home=home, away=away, date_str=date)
                if kr.get("found"):
                    return JSONResponse(content=kr)
            except Exception as exc:
                logger.warning("Kooora lineup fallback failed: %s", exc)
        # 3. Fallback to Flashscore.mobi (with GK slot 1 & fixed surname order)
        if state.flashscore is not None:
            try:
                fs = await state.flashscore.get_lineups(home=home, away=away, date_str=date)
                if fs.get("found"):
                    return JSONResponse(content=fs)
            except Exception as exc:
                logger.warning("Flashscore lineup fallback failed: %s", exc)
        return JSONResponse(content={"source": "none", "found": False, "home": {"starters": [], "subs": []}, "away": {"starters": [], "subs": []}})

    @app.get("/fallback/match-extra")
    async def fallback_match_extra(
        home: str = Query(..., min_length=2),
        away: str = Query(..., min_length=2),
        date: Optional[str] = Query(default=None),
    ) -> JSONResponse:
        def _canon_stat_label(raw: str) -> str:
            low = raw.strip().lower()
            if "expected goals" in low and "on target" not in low:
                return "xg"
            if "xg on target" in low or "xgot" in low:
                return "xgot"
            if "possession" in low:
                return "possession"
            if "total shots" in low or low == "shots":
                return "shots"
            if "shots on target" in low:
                return "sot"
            if "shots off target" in low:
                return "soff"
            if "blocked shots" in low:
                return "blocked"
            if "big chances" in low:
                return "big_chances"
            if "corner" in low:
                return "corners"
            if "yellow card" in low:
                return "yellow"
            if "red card" in low:
                return "red"
            if "offside" in low:
                return "offsides"
            if "foul" in low:
                return "fouls"
            return low

        def _merge_stats(primary: List[Dict[str, Any]], secondary: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            out = list(primary)
            seen = {_canon_stat_label(str(s.get("label") or "")) for s in out}
            for s in secondary:
                k = _canon_stat_label(str(s.get("label") or ""))
                if k and k not in seen:
                    seen.add(k)
                    out.append(s)
            return out

        async def _call_kooora() -> Optional[Dict[str, Any]]:
            if state.kooora is None:
                return None
            try:
                kr = await asyncio.wait_for(state.kooora.get_match_extra(home=home, away=away, date_str=date), timeout=4.5)
                if kr.get("found") and (kr.get("stats") or kr.get("events") or kr.get("status") in ("live", "ht", "finished")):
                    return kr
            except Exception as exc:
                logger.warning("Kooora match-extra failed: %s", exc)
            return None

        async def _call_flashscore() -> Optional[Dict[str, Any]]:
            if state.flashscore is None:
                return None
            try:
                fs = await asyncio.wait_for(state.flashscore.get_match_extra(home=home, away=away, date_str=date), timeout=5.0)
                if fs.get("found"):
                    return fs
            except Exception as exc:
                logger.warning("Flashscore match-extra failed: %s", exc)
            return None

        async def _call_s365_stats() -> List[Dict[str, str]]:
            if state.scores365 is None or not hasattr(state.scores365, "get_match_stats"):
                return []
            try:
                return await asyncio.wait_for(state.scores365.get_match_stats(home=home, away=away, date_str=date), timeout=4.0)
            except Exception as exc:
                logger.warning("365Scores stats failed: %s", exc)
                return []

        # Run Flashscore (34+ Opta stats even on CAF!), Kooora (live Arabic status/events), and 365Scores stats in PARALLEL
        kooora_res, fs_res, s365_stats = await asyncio.gather(
            _call_kooora(),
            _call_flashscore(),
            _call_s365_stats(),
        )

        if fs_res is not None:
            merged_stats = list(fs_res.get("stats") or [])
            if s365_stats:
                merged_stats = _merge_stats(merged_stats, s365_stats)
            if kooora_res is not None and kooora_res.get("stats"):
                merged_stats = _merge_stats(merged_stats, kooora_res["stats"])
            fs_res["stats"] = merged_stats
            if kooora_res is not None:
                if not fs_res.get("h2h") and kooora_res.get("h2h"):
                    fs_res["h2h"] = kooora_res["h2h"]
                fs_res["live_status"] = kooora_res.get("status")
                fs_res["live_minute"] = kooora_res.get("minute")
                fs_res["live_home_score"] = kooora_res.get("home_score")
                fs_res["live_away_score"] = kooora_res.get("away_score")
            return JSONResponse(
                content=fs_res,
                headers={"Cache-Control": "public, max-age=10, stale-while-revalidate=30"},
            )

        if kooora_res is not None:
            if s365_stats:
                kooora_res["stats"] = _merge_stats(list(kooora_res.get("stats") or []), s365_stats)
            return JSONResponse(
                content=kooora_res,
                headers={"Cache-Control": "public, max-age=10, stale-while-revalidate=30"},
            )

        if s365_stats:
            return JSONResponse(
                content={
                    "source": "365scores",
                    "found": True,
                    "stats": s365_stats,
                    "events": [],
                    "home_form": [],
                    "away_form": [],
                    "h2h": [],
                },
                headers={"Cache-Control": "public, max-age=15, stale-while-revalidate=45"},
            )
        return JSONResponse(
            content={"source": "none", "found": False, "stats": [], "events": [], "home_form": [], "away_form": [], "h2h": []},
            headers={"Cache-Control": "public, max-age=15, stale-while-revalidate=30"},
        )

    @app.get("/fallback/h2h")
    async def fallback_h2h(
        home: str = Query(..., min_length=2),
        away: str = Query(..., min_length=2),
        date: Optional[str] = Query(default=None),
    ) -> JSONResponse:
        norm_key = f"{home.strip().lower()}|{away.strip().lower()}|{(date or '').strip()[:10]}"
        now_m = time.monotonic()
        cached_h2h = state._h2h_cache.get(norm_key)
        if cached_h2h is not None:
            c_ts, c_ttl, c_payload = cached_h2h
            if (now_m - c_ts) < c_ttl:
                cc = (
                    "public, max-age=1800, s-maxage=7200, stale-while-revalidate=7200"
                    if c_payload.get("found")
                    else "public, max-age=120, stale-while-revalidate=180"
                )
                return JSONResponse(content=c_payload, headers={"Cache-Control": cc})

        # Translate Arabic names to English for Flashscore/365Scores/Score24 while keeping originals for FilGoal/Kooora
        en_home = home
        en_away = away
        try:
            from app.canonical import has_arabic_chars, resolve_english_name_wikidata

            async def _maybe_en(name: str) -> str:
                if not has_arabic_chars(name) or state.espn_client is None:
                    return name
                tr = await asyncio.wait_for(
                    resolve_english_name_wikidata(name, state.espn_client),
                    timeout=1.5,
                )
                return tr or name

            en_home, en_away = await asyncio.gather(_maybe_en(home), _maybe_en(away))
        except Exception:
            en_home, en_away = home, away

        async def _run_provider(name: str, coro: Any, timeout_s: float = 4.5) -> tuple[str, List[Dict[str, Any]]]:
            try:
                res = await asyncio.wait_for(coro, timeout=timeout_s)
                if isinstance(res, dict) and res.get("found") and res.get("meetings"):
                    return (name, list(res["meetings"]))
            except asyncio.TimeoutError:
                logger.warning("H2H provider %s timed out (%.1fs) for %s vs %s", name, timeout_s, home, away)
            except Exception as exc:
                logger.warning("H2H provider %s failed: %s", name, exc)
            return (name, [])

        tasks: List[Any] = []
        if state.flashscore is not None:
            tasks.append(_run_provider("flashscore", state.flashscore.get_h2h(home=en_home, away=en_away, date_str=date), 4.5))
        if state.scores365 is not None:
            tasks.append(_run_provider("365scores", state.scores365.get_h2h(home=en_home, away=en_away, date_str=date), 4.5))
        if state.score24 is not None:
            tasks.append(_run_provider("score24", state.score24.get_h2h(home=en_home, away=en_away), 3.5))
        if state.kooora is not None:
            tasks.append(_run_provider("kooora", state.kooora.get_h2h(home=home, away=away, date_str=date), 4.0))
        if state.filgoal is not None:
            tasks.append(_run_provider("filgoal", state.filgoal.get_h2h(home=home, away=away, date_str=date), 4.8))

        results = await asyncio.gather(*tasks) if tasks else []
        by_src = {src: items for src, items in results if items}

        merged: List[Dict[str, Any]] = []
        seen_dated: set[str] = set()
        dated_scores: set[str] = set()
        seen_undated: set[str] = set()
        sources_used: List[str] = []

        # Merge dated-first providers so dated meetings win over undated duplicates (e.g. FilGoal date='')
        for src in ("flashscore", "365scores", "score24", "kooora", "filgoal"):
            items = by_src.get(src) or []
            added_any = False
            for m in items:
                d_str = str(m.get("date") or "").strip()[:10]
                hs = m.get("home_score")
                as_ = m.get("away_score")
                score_sig = f"{hs}-{as_}"
                rev_sig = f"{as_}-{hs}"
                if d_str:
                    k = f"{d_str}|{score_sig}"
                    rk = f"{d_str}|{rev_sig}"
                    if k not in seen_dated and rk not in seen_dated:
                        seen_dated.add(k)
                        dated_scores.add(score_sig)
                        dated_scores.add(rev_sig)
                        merged.append(m)
                        added_any = True
                else:
                    if score_sig not in dated_scores and score_sig not in seen_undated and rev_sig not in seen_undated:
                        seen_undated.add(score_sig)
                        merged.append(m)
                        added_any = True
            if added_any:
                sources_used.append(src)

        merged.sort(key=lambda x: str(x.get("date") or ""), reverse=True)
        payload = {
            "source": "+".join(sources_used) if sources_used else "none",
            "found": bool(merged),
            "meetings": merged,
        }
        ttl_s = 21600.0 if merged else 300.0
        if len(state._h2h_cache) > 500:
            # Drop oldest entries cheaply
            oldest_keys = sorted(state._h2h_cache.keys(), key=lambda kk: state._h2h_cache[kk][0])[:100]
            for kk in oldest_keys:
                state._h2h_cache.pop(kk, None)
        state._h2h_cache[norm_key] = (now_m, ttl_s, payload)

        cc = (
            "public, max-age=1800, s-maxage=7200, stale-while-revalidate=7200"
            if merged
            else "public, max-age=120, stale-while-revalidate=180"
        )
        return JSONResponse(content=payload, headers={"Cache-Control": cc})

    @app.get("/fallback/momentum")
    async def fallback_momentum(
        home: str = Query(..., min_length=2),
        away: str = Query(..., min_length=2),
        date: Optional[str] = Query(default=None),
        home_score: Optional[int] = Query(default=None),
        away_score: Optional[int] = Query(default=None),
    ) -> JSONResponse:
        if state.scores365 is not None:
            try:
                payload = await state.scores365.get_match_momentum(
                    home=home,
                    away=away,
                    date_str=date,
                    home_score=home_score,
                    away_score=away_score,
                )
                return JSONResponse(
                    content=payload,
                    headers={"Cache-Control": "public, max-age=15, stale-while-revalidate=45"},
                )
            except Exception as exc:
                logger.warning("365Scores momentum endpoint failed: %s", exc)
        return JSONResponse(
            content={
                "source": "none",
                "found": False,
                "has_momentum": False,
                "has_xg_flow": False,
                "momentum": [],
                "xg_flow": [],
                "markers": [],
                "home_ratings": [],
                "away_ratings": [],
            }
        )

    @app.get("/365/match-player-stats")
    @app.get("/sofascore/match-stats")
    async def match_player_stats_365(
        home: str = Query(..., min_length=2),
        away: str = Query(..., min_length=2),
        date: Optional[str] = Query(default=None),
        finished: bool = Query(default=False),
    ) -> JSONResponse:
        if state.scores365 is not None:
            try:
                payload = await state.scores365.get_match_player_stats(
                    home=home,
                    away=away,
                    date_str=date,
                    finished=finished,
                )
                if payload.get("found"):
                    cc = (
                        "public, max-age=21600, s-maxage=86400, stale-while-revalidate=86400"
                        if finished
                        else "public, max-age=35, s-maxage=90, stale-while-revalidate=90"
                    )
                else:
                    cc = "public, max-age=180, stale-while-revalidate=180"
                return JSONResponse(content=payload, headers={"Cache-Control": cc})
            except Exception as exc:
                logger.warning("365Scores match-player-stats failed: %s", exc)
        return JSONResponse(
            content={
                "found": False,
                "source": "365scores",
                "event_id": None,
                "team_stats": [],
                "home_players": [],
                "away_players": [],
                "venue": None,
                "referee": None,
                "precise_time": None,
                "shots": [],
            },
            headers={"Cache-Control": "public, max-age=120"},
        )

    @app.get("/v2/day")
    async def v2_day_bundle(
        dates: Optional[str] = Query(default=None),
    ) -> JSONResponse:
        """Single-call aggregated day bundle (ESPN all/scoreboard compact +
        Flashscore ALL men's matches + LiveScore badges + /live RAM snapshot)
        in ONE response, cached in RAM + Cloudflare Edge for sub-250ms day switching."""
        today_compact = datetime.now(timezone.utc).strftime("%Y%m%d")
        clean_dates = re.sub(r"[^0-9]", "", (dates or today_compact))[:8]
        if len(clean_dates) != 8:
            clean_dates = today_compact
        iso_date = f"{clean_dates[:4]}-{clean_dates[4:6]}-{clean_dates[6:8]}"
        is_today = clean_dates == today_compact
        cache_key = f"v2_day|{clean_dates}"
        ram_ttl = 10.0 if is_today else 300.0
        cached = state._search_cache.get(cache_key)
        if cached is not None and (time.monotonic() - cached[0]) < ram_ttl:
            cc = (
                "public, max-age=12, s-maxage=25, stale-while-revalidate=25"
                if is_today
                else "public, max-age=300, s-maxage=1800, stale-while-revalidate=1800"
            )
            return JSONResponse(content=cached[1], headers={"Cache-Control": cc})

        async def _fetch_espn_compact() -> Optional[Dict[str, Any]]:
            if state.espn_client is None:
                return None
            try:
                url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/all/scoreboard?dates={clean_dates}"
                resp = await asyncio.wait_for(
                    state.espn_client.get(
                        url,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0.0.0"},
                    ),
                    timeout=6.0,
                )
                if resp.status_code != 200:
                    return None
                raw = resp.json()

                def _compact_lg(lg: Any) -> Optional[Dict[str, Any]]:
                    if not isinstance(lg, dict):
                        return None
                    logos = lg.get("logos") if isinstance(lg.get("logos"), list) else []
                    out_lg: Dict[str, Any] = {
                        "id": lg.get("id") or "",
                        "slug": lg.get("slug") or "",
                        "name": lg.get("name") or lg.get("shortName") or lg.get("abbreviation") or "",
                        "shortName": lg.get("shortName") or lg.get("name") or "",
                    }
                    if lg.get("abbreviation"):
                        out_lg["abbreviation"] = lg["abbreviation"]
                    if lg.get("country"):
                        out_lg["country"] = lg["country"]
                    if logos:
                        out_lg["logos"] = [
                            {"href": l.get("href") or "", "rel": l.get("rel") or []}
                            for l in logos[:2]
                            if isinstance(l, dict)
                        ]
                    return out_lg if (out_lg["id"] or out_lg["slug"]) else None

                compact_leagues = [
                    x for x in (_compact_lg(lg) for lg in (raw.get("leagues") or [])) if x is not None
                ]
                compact_events = []
                for ev in raw.get("events") or []:
                    if not isinstance(ev, dict):
                        continue
                    comps = ev.get("competitions") or []
                    if not comps or not isinstance(comps[0], dict):
                        continue
                    comp = comps[0]
                    ev_lg = _compact_lg(ev.get("league") or comp.get("league"))
                    competitors = []
                    for cp in comp.get("competitors") or []:
                        if not isinstance(cp, dict):
                            continue
                        t = cp.get("team") if isinstance(cp.get("team"), dict) else {}
                        t_logos = t.get("logos") if isinstance(t.get("logos"), list) else []
                        logo = t.get("logo") or (t_logos[0].get("href") if t_logos and isinstance(t_logos[0], dict) else "")
                        t_obj: Dict[str, Any] = {
                            "id": t.get("id") or cp.get("id") or "",
                            "displayName": t.get("displayName") or t.get("name") or "",
                            "abbreviation": t.get("abbreviation") or "",
                        }
                        if t.get("shortDisplayName"):
                            t_obj["shortDisplayName"] = t["shortDisplayName"]
                        if t.get("color"):
                            t_obj["color"] = t["color"]
                        if logo:
                            t_obj["logo"] = logo
                        competitors.append(
                            {
                                "id": cp.get("id") or t.get("id") or "",
                                "homeAway": cp.get("homeAway") or "",
                                "score": cp.get("score") if cp.get("score") is not None else "",
                                "team": t_obj,
                            }
                        )
                    details = []
                    for dt in comp.get("details") or []:
                        if not isinstance(dt, dict):
                            continue
                        if dt.get("redCard") is True or dt.get("scoringPlay") is True:
                            athletes = dt.get("athletesInvolved") if isinstance(dt.get("athletesInvolved"), list) else []
                            details.append(
                                {
                                    "redCard": dt.get("redCard") is True,
                                    "scoringPlay": dt.get("scoringPlay") is True,
                                    "team": {"id": (dt.get("team") or {}).get("id") or ""},
                                    "clock": {"displayValue": (dt.get("clock") or {}).get("displayValue") or ""},
                                    "athletesInvolved": [
                                        {
                                            "displayName": a.get("displayName") or a.get("shortName") or "",
                                            "shortName": a.get("shortName") or "",
                                        }
                                        for a in athletes[:1]
                                        if isinstance(a, dict)
                                    ],
                                }
                            )
                    broadcasts = [
                        {"names": b["names"]}
                        for b in (comp.get("broadcasts") or [])
                        if isinstance(b, dict) and isinstance(b.get("names"), list) and b["names"]
                    ]
                    st = comp.get("status") if isinstance(comp.get("status"), dict) else {}
                    st_type = st.get("type") if isinstance(st.get("type"), dict) else {}
                    comp_obj: Dict[str, Any] = {
                        "id": comp.get("id") or ev.get("id") or "",
                        "uid": comp.get("uid") or ev.get("uid") or "",
                        "date": comp.get("date") or ev.get("date") or "",
                        "status": {
                            "clock": st.get("clock") if st.get("clock") is not None else 0,
                            "displayClock": st.get("displayClock") or "",
                            "period": st.get("period") if st.get("period") is not None else 0,
                            "type": {
                                "state": st_type.get("state") or "",
                                "name": st_type.get("name") or "",
                                "shortDetail": st_type.get("shortDetail") or "",
                                "completed": st_type.get("completed") is True,
                            },
                        },
                        "competitors": competitors,
                    }
                    venue = comp.get("venue") if isinstance(comp.get("venue"), dict) else None
                    if venue and venue.get("fullName"):
                        comp_obj["venue"] = {"fullName": venue["fullName"]}
                    if broadcasts:
                        comp_obj["broadcasts"] = broadcasts
                    if details:
                        comp_obj["details"] = details
                    ev_obj: Dict[str, Any] = {
                        "id": ev.get("id") or "",
                        "uid": ev.get("uid") or "",
                        "date": ev.get("date") or "",
                        "competitions": [comp_obj],
                    }
                    if ev_lg:
                        ev_obj["league"] = ev_lg
                    compact_events.append(ev_obj)
                return {
                    "dates": clean_dates,
                    "fetchedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "leagues": compact_leagues,
                    "events": compact_events,
                }
            except Exception:
                return None

        async def _fetch_fs() -> Optional[Dict[str, Any]]:
            if state.flashscore is None:
                return None
            try:
                return await asyncio.wait_for(
                    state.flashscore.get_all_matches(date_str=iso_date),
                    timeout=7.5,
                )
            except Exception:
                return None

        async def _fetch_ls() -> Optional[Dict[str, Any]]:
            if state.espn_client is None:
                return None
            try:
                url = f"https://prod-cdn-public-api.livescore.com/v1/api/app/date/soccer/{clean_dates}/1?countryCode=US&locale=en"
                resp = await asyncio.wait_for(
                    state.espn_client.get(
                        url,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0.0.0"},
                    ),
                    timeout=4.5,
                )
                if resp.status_code != 200:
                    return None
                raw = resp.json()
                matches = []
                img_prefix = "https://storage.livescore.com/images/team/high/"
                for stg in raw.get("Stages") or []:
                    if not isinstance(stg, dict):
                        continue
                    lg_name = stg.get("Snm") or ""
                    country = stg.get("Cnm") or ""
                    for ev in stg.get("Events") or []:
                        t1_list = ev.get("T1") or []
                        t2_list = ev.get("T2") or []
                        if not t1_list or not t2_list:
                            continue
                        t1, t2 = t1_list[0], t2_list[0]
                        row: Dict[str, Any] = {
                            "h": t1.get("Nm") or "",
                            "a": t2.get("Nm") or "",
                            "lg": lg_name,
                            "c": country,
                        }
                        if t1.get("Img"):
                            row["hl"] = f"{img_prefix}{t1['Img']}"
                        if t2.get("Img"):
                            row["al"] = f"{img_prefix}{t2['Img']}"
                        if t1.get("Fc"):
                            row["hc"] = t1["Fc"]
                        if t2.get("Fc"):
                            row["ac"] = t2["Fc"]
                        matches.append(row)
                return {"dates": clean_dates, "count": len(matches), "matches": matches}
            except Exception:
                return None

        espn_res, fs_res, ls_res = await asyncio.gather(
            _fetch_espn_compact(),
            _fetch_fs(),
            _fetch_ls(),
        )
        live_res = state._cached_live_payload if is_today else None
        payload = {
            "dates": clean_dates,
            "isoDate": iso_date,
            "fetchedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "espn": espn_res,
            "flashscore": fs_res,
            "livescore": ls_res,
            "live": live_res,
        }
        state._search_cache[cache_key] = (time.monotonic(), payload)
        cc = (
            "public, max-age=12, s-maxage=25, stale-while-revalidate=25"
            if is_today
            else "public, max-age=300, s-maxage=1800, stale-while-revalidate=1800"
        )
        return JSONResponse(content=payload, headers={"Cache-Control": cc})

    @app.get("/v2/match-bundle")
    async def v2_match_bundle(
        home: str = Query(..., min_length=2),
        away: str = Query(..., min_length=2),
        date: Optional[str] = Query(default=None),
        include_lineups: bool = Query(default=False),
        finished: bool = Query(default=False),
        home_score: Optional[int] = Query(default=None),
        away_score: Optional[int] = Query(default=None),
    ) -> JSONResponse:
        """Single-call aggregated match enrichment bundle (stats + events + form + H2H +
        365Scores momentum/ratings/shots + optional fallback lineups) executed in parallel
        server-side and cached at Cloudflare Edge for FotMob-grade single-RTT match opens."""
        async def _safe_extra() -> Dict[str, Any]:
            try:
                r = await asyncio.wait_for(
                    fallback_match_extra(home=home, away=away, date=date),
                    timeout=5.5,
                )
                return json.loads(bytes(r.body).decode("utf-8"))
            except Exception:
                return {"found": False, "stats": [], "events": [], "home_form": [], "away_form": [], "h2h": []}

        async def _safe_momentum() -> Dict[str, Any]:
            try:
                r = await asyncio.wait_for(
                    fallback_momentum(
                        home=home,
                        away=away,
                        date=date,
                        home_score=home_score,
                        away_score=away_score,
                    ),
                    timeout=5.0,
                )
                return json.loads(bytes(r.body).decode("utf-8"))
            except Exception:
                return {"found": False, "momentum": [], "xg_flow": [], "markers": [], "home_ratings": [], "away_ratings": []}

        async def _safe_s365_stats() -> Dict[str, Any]:
            try:
                r = await asyncio.wait_for(
                    match_player_stats_365(home=home, away=away, date=date, finished=finished),
                    timeout=5.0,
                )
                return json.loads(bytes(r.body).decode("utf-8"))
            except Exception:
                return {"found": False, "team_stats": [], "home_players": [], "away_players": [], "shots": []}

        async def _safe_lineups() -> Optional[Dict[str, Any]]:
            if not include_lineups:
                return None
            try:
                r = await asyncio.wait_for(
                    fallback_lineups(home=home, away=away, date=date),
                    timeout=5.5,
                )
                return json.loads(bytes(r.body).decode("utf-8"))
            except Exception:
                return {"found": False, "home": {"starters": [], "subs": []}, "away": {"starters": [], "subs": []}}

        extra_res, mom_res, s365_res, lineups_res = await asyncio.gather(
            _safe_extra(),
            _safe_momentum(),
            _safe_s365_stats(),
            _safe_lineups(),
        )
        cc = (
            "public, max-age=180, s-maxage=900, stale-while-revalidate=900"
            if finished
            else "public, max-age=12, s-maxage=35, stale-while-revalidate=35"
        )
        return JSONResponse(
            content={
                "extra": extra_res,
                "momentum": mom_res,
                "s365_stats": s365_res,
                "lineups": lineups_res,
                "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            },
            headers={"Cache-Control": cc},
        )

    return app


app = create_app()
