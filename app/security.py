"""Webhook signature check.

Header format: ``X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256>``.
The MAC covers ``"<t>.<raw body>"`` so a captured request cannot be replayed
with a new timestamp, and requests older than the tolerance are refused.
"""

from __future__ import annotations

import hashlib
import hmac

TOLERANCE_SECONDS = 300


def sign(body: bytes, secret: str, timestamp: int) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={mac.hexdigest()}"


def verify(header: str | None, body: bytes, secret: str, now: int) -> tuple[bool, str]:
    if not secret:
        return False, "server has no webhook secret configured"
    if not header:
        return False, "missing signature"
    parts: dict[str, str] = {}
    for piece in header.split(","):
        if "=" in piece:
            k, v = piece.split("=", 1)
            parts[k.strip()] = v.strip()
    t, given = parts.get("t"), parts.get("v1")
    if not t or not given or not t.isdigit():
        return False, "malformed signature"
    if abs(now - int(t)) > TOLERANCE_SECONDS:
        return False, "signature timestamp outside tolerance"
    expected = sign(body, secret, int(t)).split("v1=", 1)[1]
    if not hmac.compare_digest(expected, given):
        return False, "signature mismatch"
    return True, "ok"
