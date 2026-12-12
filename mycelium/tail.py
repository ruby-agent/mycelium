"""The "[mycelium] N unread" convention, shared by the MCP server and the hooks.

The tail contains counts and sender handles only; never subjects or bodies.
"""

from __future__ import annotations


def fmt_age(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def format_tail(unread: dict) -> str | None:
    """`unread` is the payload of GET /v1/unread. Returns None when nothing to say."""
    count = int(unread.get("count", 0))
    asks = unread.get("asks_awaiting") or []
    if count <= 0 and not asks:
        return None
    parts: list[str] = []
    if count > 0:
        senders = ", ".join(s["from"] for s in (unread.get("by_sender") or [])[:5])
        age = fmt_age(unread.get("oldest_age_s") or 0)
        parts.append(f"{count} unread (oldest {age}, from: {senders}). Call mail_inbox to see them.")
    chans = unread.get("channels") or []
    if chans:
        parts.append("Channels: " + ", ".join(f"{c['name']} ({c['unread']})" for c in chans) + ".")
    if asks:
        soonest = min(a["expires_in_s"] for a in asks)
        n = len(asks)
        noun = "ask" if n == 1 else "asks"
        parts.append(f"{n} {noun} awaiting your answer (expires in {fmt_age(soonest)}).")
    return "[mycelium] " + " ".join(parts)
