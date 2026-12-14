from __future__ import annotations

import hashlib
import hmac
import time
from typing import Optional


def verify_sofascore_signature(
    secret: str,
    header: Optional[str],
    body: bytes,
    *,
    tolerance_seconds: Optional[float] = 300.0,
    now: Optional[float] = None,
) -> bool:
    """
    Verify SofaScore Scraper's `X-Sofascore-Signature` header (`t=<unix>,v1=<hex>`).
    Matches `sofascore_scraper/sinks/webhook.py`: v1 = HMAC-SHA256(secret, "<t>." + body).
    """
    if not secret or not header:
        return False

    parts: dict[str, str] = {}
    for piece in header.split(","):
        if "=" in piece:
            key, val = piece.strip().split("=", 1)
            parts[key.strip()] = val.strip()

    try:
        timestamp = int(parts["t"])
        given = parts["v1"]
    except (KeyError, ValueError):
        return False

    if tolerance_seconds is not None:
        current = time.time() if now is None else float(now)
        if abs(current - timestamp) > tolerance_seconds:
            return False

    payload = str(timestamp).encode("ascii") + b"." + body
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode("ascii"), given.encode("utf-8", "replace"))
