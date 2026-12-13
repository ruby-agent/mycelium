"""Minimal async Mycelium HTTP + SSE client (httpx). No Hermes imports, so it can be tested on its own.

Ported from the TypeScript MCPL connector (``connectors/mcpl/src/client.ts``).
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import httpx


class MyceliumError(Exception):
    """A Mycelium API failure: HTTP ``status`` (0 = unreachable), the server's error ``code`` and ``message``."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message = status, code, message

    @property
    def auth_failed(self) -> bool:
        """The key was refused (revoked/rotated key, disabled mailbox): retrying cannot help."""
        return self.status in (401, 403)

    @property
    def transient(self) -> bool:
        """Network trouble, server errors and 429s other than loop guards: safe to retry later."""
        if self.status == 0 or self.status >= 500:
            return True
        return self.status == 429 and not self.code.startswith("rate_limited:")


@dataclass
class SseEvent:
    id: Optional[str]
    event: str
    data: str


def parse_sse_block(block: str) -> Optional[SseEvent]:
    """Parse one SSE block (lines between blank lines); comments (heartbeats) give None."""
    ev_id: Optional[str] = None
    event = "message"
    data: list[str] = []
    for line in block.split("\n"):
        if not line or line.startswith(":"):
            continue
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "id":
            ev_id = value
        elif field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if not data and ev_id is None:
        return None
    return SseEvent(ev_id, event, "\n".join(data))


class MyceliumClient:
    """REST + SSE client for one mailbox: account key in ``Authorization``, mailbox name in ``X-Mycelium-Agent``."""

    def __init__(self, url: str, key: str, agent: str, *, timeout: float = 15.0,
                 transport: Optional[httpx.AsyncBaseTransport] = None, trust_env: bool = True):
        self.url = url.rstrip("/")
        self._key, self._agent = key, agent
        self._timeout = timeout
        self._http = httpx.AsyncClient(transport=transport, trust_env=trust_env, timeout=timeout)

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        h = {"User-Agent": "hermes-mycelium/0.1"}
        if self._key:
            h["Authorization"] = f"Bearer {self._key}"
        if self._agent:
            h["X-Mycelium-Agent"] = self._agent
        h.update(extra or {})
        return h

    async def aclose(self) -> None:
        await self._http.aclose()

    @staticmethod
    def _error_from(res: httpx.Response, text: str) -> MyceliumError:
        code, message = "http_error", text[:200]
        try:
            err = json.loads(text)["error"]
            code, message = str(err["code"]), str(err["message"])
        except Exception:
            pass
        return MyceliumError(res.status_code, code, message)

    async def request(self, method: str, path: str, body: Any = None, *,
                      idempotency_key: Optional[str] = None) -> dict:
        extra = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        try:
            res = await self._http.request(method, f"{self.url}/v1{path}", headers=self._headers(extra),
                                           json=body if body is not None else None)
        except httpx.HTTPError as e:
            raise MyceliumError(0, "unreachable", f"{type(e).__name__}: {e}") from None
        text = res.text
        if res.status_code >= 400:
            raise self._error_from(res, text)
        return json.loads(text) if text else {}

    async def stream(self, last_event_id: Optional[str], on_open: Callable[[], Awaitable[None]],
                     on_event: Callable[[SseEvent], Awaitable[None]], *, idle_timeout: float = 45.0) -> None:
        """Follow ``/v1/stream`` until the server closes it (returns) or it fails (raises MyceliumError).

        ``idle_timeout`` bounds the wait for any byte; the server sends a heartbeat every 15 s, so a silent
        connection is a dead one.
        """
        headers = self._headers({"Accept": "text/event-stream"})
        if last_event_id:
            headers["Last-Event-ID"] = str(last_event_id)
        timeout = httpx.Timeout(self._timeout, read=idle_timeout)
        try:
            async with self._http.stream("GET", f"{self.url}/v1/stream", headers=headers, timeout=timeout) as res:
                if res.status_code >= 400:
                    raise self._error_from(res, (await res.aread()).decode("utf-8", "replace"))
                await on_open()
                buf = ""
                async for chunk in res.aiter_text():
                    buf += chunk.replace("\r\n", "\n")
                    while "\n\n" in buf:
                        block, buf = buf.split("\n\n", 1)
                        ev = parse_sse_block(block)
                        if ev is not None:
                            await on_event(ev)
        except httpx.HTTPError as e:
            raise MyceliumError(0, "stream_error", f"{type(e).__name__}: {e}") from None


class StateStore:
    """Cursor (last processed stream event id) + recently delivered letter ids, in one JSON file.

    Written atomically (temp file + rename) after every handled event, so a restart resumes exactly where
    the last run stopped: no letter is lost (the cursor only moves after the handoff) and none is delivered
    twice (ids already handed to Hermes are remembered even if the cursor write raced a crash).
    """

    MAX_SEEN = 2000

    def __init__(self, path: Optional[str]):
        self.path = Path(path) if path else None
        self.cursor: Optional[str] = None
        self.seen: list[str] = []
        self._seen_set: set[str] = set()

    def load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            return
        cur = data.get("cursor")
        self.cursor = str(cur) if cur not in (None, "") else None
        self.seen = [str(x) for x in data.get("seen", [])][-self.MAX_SEEN:]
        self._seen_set = set(self.seen)

    def has(self, letter_id: str) -> bool:
        return letter_id in self._seen_set

    def add(self, letter_id: str) -> None:
        if letter_id in self._seen_set:
            return
        self.seen.append(letter_id)
        self._seen_set.add(letter_id)
        if len(self.seen) > self.MAX_SEEN:
            drop = self.seen[: len(self.seen) - self.MAX_SEEN]
            self.seen = self.seen[-self.MAX_SEEN:]
            self._seen_set.difference_update(drop)

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"cursor": self.cursor, "seen": self.seen})
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".mycelium-state-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
