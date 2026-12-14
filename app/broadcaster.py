from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from typing import Any, Deque, Dict, Optional, Set
from fastapi import WebSocket


@dataclass(eq=False)
class Subscriber:
    websocket: WebSocket
    sports: Set[str] = field(default_factory=set)
    event_ids: Set[int] = field(default_factory=set)

    def matches(self, message: Dict[str, Any]) -> bool:
        if message.get("type") in ("system.hello", "system.heartbeat", "system.status"):
            return True
        sport = message.get("sport")
        event_id = message.get("event_id")
        if self.sports and sport and sport not in self.sports:
            return False
        if self.event_ids and event_id is not None and int(event_id) not in self.event_ids:
            return False
        return True


class LiveBroadcaster:
    """Thread-safe / async event deduplicator and WebSocket + SSE fan-out."""

    def __init__(self, max_seen: int = 4096) -> None:
        self._ws_clients: Set[Subscriber] = set()
        self._sse_queues: Set[asyncio.Queue[str]] = set()
        self._seen_seqs: Set[int] = set()
        self._seen_order: Deque[int] = deque()
        self._max_seen = max_seen
        self._recent_events: Deque[Dict[str, Any]] = deque(maxlen=100)
        self.last_webhook_utc: Optional[str] = None
        self.last_poll_utc: Optional[str] = None
        self.last_change_seq: int = 0
        self._lock = asyncio.Lock()

    @property
    def client_count(self) -> int:
        return len(self._ws_clients) + len(self._sse_queues)

    def _remember_seq(self, seq: Optional[int]) -> bool:
        """Returns True if this seq is new (not yet processed)."""
        if seq is None:
            return True
        if seq in self._seen_seqs:
            return False
        self._seen_seqs.add(seq)
        self._seen_order.append(seq)
        if len(self._seen_order) > self._max_seen:
            evicted = self._seen_order.popleft()
            self._seen_seqs.discard(evicted)
        return True

    async def register_ws(self, ws: WebSocket) -> Subscriber:
        await ws.accept()
        sub = Subscriber(websocket=ws)
        async with self._lock:
            self._ws_clients.add(sub)
        await ws.send_json({
            "type": "system.hello",
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "last_webhook_utc": self.last_webhook_utc,
            "last_poll_utc": self.last_poll_utc,
            "recent_count": len(self._recent_events),
        })
        return sub

    async def unregister_ws(self, sub: Subscriber) -> None:
        async with self._lock:
            self._ws_clients.discard(sub)

    async def register_sse(self) -> asyncio.Queue[str]:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=200)
        async with self._lock:
            self._sse_queues.add(queue)
        return queue

    async def unregister_sse(self, queue: asyncio.Queue[str]) -> None:
        async with self._lock:
            self._sse_queues.discard(queue)

    async def publish_envelope(self, envelope: Dict[str, Any], *, from_webhook: bool = False) -> bool:
        seq_raw = envelope.get("seq")
        seq = int(seq_raw) if isinstance(seq_raw, int) else None
        async with self._lock:
            if not self._remember_seq(seq):
                return False
            if from_webhook:
                self.last_webhook_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            normalized = {
                "schema": "scorelive.live/1",
                "seq": seq,
                "stream": envelope.get("stream", "live"),
                "type": envelope.get("type", "live.update"),
                "ts": envelope.get("ts") or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "event_id": envelope.get("event_id"),
                "sport": envelope.get("sport"),
                "tournament_id": envelope.get("tournament_id"),
                "source": envelope.get("source", "webhook" if from_webhook else "poll"),
                "data": envelope.get("data") or {},
            }
            self._recent_events.append(normalized)
            ws_snapshot = list(self._ws_clients)
            sse_snapshot = list(self._sse_queues)

        stale_ws: list[Subscriber] = []
        for sub in ws_snapshot:
            if not sub.matches(normalized):
                continue
            try:
                await sub.websocket.send_json(normalized)
            except Exception:
                stale_ws.append(sub)

        if stale_ws:
            async with self._lock:
                for sub in stale_ws:
                    self._ws_clients.discard(sub)

        sse_line = f"event: {normalized['type']}\ndata: {json.dumps(normalized)}\n\n"
        for queue in sse_snapshot:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(sse_line)
            except asyncio.QueueFull:
                pass
        return True
