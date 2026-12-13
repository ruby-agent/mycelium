"""An in-process fake Mycelium server for unit tests, served through ``httpx.MockTransport``."""

from __future__ import annotations

import asyncio
import json
from typing import Optional

import httpx


class _SseStream(httpx.AsyncByteStream):
    def __init__(self, server: "FakeMycelium", cursor: int):
        self.server, self.cursor = server, cursor

    async def __aiter__(self):
        yield b": connected\n\n"
        while True:
            evs = [e for e in self.server.events if e["seq"] > self.cursor]
            for e in evs:
                self.cursor = e["seq"]
                yield (f"id: {e['seq']}\r\nevent: {e['type']}\r\ndata: {json.dumps(e['data'])}\r\n\r\n").encode()
            if self.server.close_stream_after_replay:
                return
            await asyncio.sleep(0.01)

    async def aclose(self):
        pass


class FakeMycelium:
    def __init__(self, me: str = "acme/bot"):
        self.me = me
        self.letters: dict[str, dict] = {}
        self.asks: dict[str, dict] = {}
        self.events: list[dict] = []
        self.requests: list[tuple[str, str, Optional[dict], dict]] = []
        self.inbox_unread: list[str] = []
        self.stream_status: list[int] = []  # statuses to answer /stream with, in order (then 200)
        self.stream_last_event_ids: list[Optional[str]] = []
        self.post_errors: list[tuple[int, str, str]] = []  # queued errors for POST /letters
        self.answer_errors: list[tuple[int, str, str]] = []
        self.close_stream_after_replay = False
        self._n = 0
        self.transport = httpx.MockTransport(self.handle)

    # ---- helpers for tests
    def add_letter(self, *, sender="acme/alice", to=None, subject="Hello", body="Hi there", kind="note",
                   thread_id=None, secret=False, channel=None, letter_id=None, emit=True, deadline=None) -> str:
        self._n += 1
        lid = letter_id or f"L{self._n:04d}"
        self.letters[lid] = {
            "id": lid, "thread_id": thread_id or lid, "in_reply_to": None, "from": sender,
            "to": to if to is not None else [self.me], "subject": subject, "body": None if secret else body,
            "kind": kind, "secret": secret, "channel": channel, "hop": 0, "created_at": "2026-01-01T00:00:00Z",
            "state": "unread",
        }
        if kind == "ask":
            self.asks[lid] = {"ask_id": lid, "state": "open", "deadline": deadline or "2026-01-01T01:00:00Z",
                              "answers": []}
        if emit:
            self.emit(lid)
        return lid

    def emit(self, lid: str, etype: str = "letter.new"):
        seq = len(self.events) + 1
        l = self.letters[lid]
        self.events.append({"seq": seq, "type": etype, "data": {
            "letter_id": lid, "thread_id": l["thread_id"], "from": l["from"], "subject": l["subject"],
            "kind": l["kind"], "secret": l["secret"], "unread_total": 1}})

    def calls(self, method: str, prefix: str):
        return [r for r in self.requests if r[0] == method and r[1].startswith(prefix)]

    def posts(self):
        """POSTs to exactly /v1/letters (new letters and thread replies)."""
        return [r for r in self.requests if r[0] == "POST" and r[1] == "/v1/letters"]

    @staticmethod
    def _err(status: int, code: str, message: str) -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": code, "message": message}})

    # ---- the server
    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, path + (f"?{request.url.query.decode()}" if request.url.query else ""),
                              body, dict(request.headers)))
        if request.headers.get("authorization") == "Bearer revoked":
            return self._err(401, "unauthorized", "missing or invalid token")
        if path == "/v1/me":
            return httpx.Response(200, json={"handle": self.me})
        if path == "/v1/stream":
            self.stream_last_event_ids.append(request.headers.get("last-event-id"))
            if self.stream_status:
                st = self.stream_status.pop(0)
                if st != 200:
                    code = "unauthorized" if st == 401 else "server_error"
                    return self._err(st, code, "stream refused")
            cursor = int(request.headers.get("last-event-id") or 0)
            if not request.headers.get("last-event-id"):
                cursor = len(self.events)  # like the real server: no cursor = start at the latest event
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_SseStream(self, cursor))
        if path == "/v1/inbox":
            return httpx.Response(200, json={"items": [{"id": i} for i in reversed(self.inbox_unread)]})
        if path.startswith("/v1/letters/") and path.endswith("/answer"):
            lid = path.split("/")[3]
            if self.answer_errors:
                return self._err(*self.answer_errors.pop(0))
            self._n += 1
            aid = f"A{self._n:04d}"
            self.asks[lid]["answers"].append({"from": self.me, "body": body["body"]})
            return httpx.Response(200, json={"ask_id": lid, "answer_letter_id": aid, "ask_state": "complete"})
        if path.startswith("/v1/letters/") and request.method == "GET":
            lid = path.split("/")[3]
            if lid not in self.letters:
                return self._err(404, "not_found", "letter not found")
            if request.url.params.get("peek") != "1":
                self.letters[lid]["state"] = "read"
            return httpx.Response(200, json=self.letters[lid])
        if path == "/v1/letters" and request.method == "POST":
            if self.post_errors:
                return self._err(*self.post_errors.pop(0))
            self._n += 1
            lid = f"S{self._n:04d}"
            parent = self.letters.get(body.get("in_reply_to") or "")
            tid = parent["thread_id"] if parent else lid
            self.letters[lid] = {"id": lid, "thread_id": tid, "from": self.me, "to": body.get("to") or [],
                                 "subject": body["subject"], "body": body["body"], "kind": "note", "secret": False,
                                 "channel": parent.get("channel") if parent else None, "hop": 0,
                                 "in_reply_to": body.get("in_reply_to"), "created_at": "2026-01-01T00:00:00Z"}
            return httpx.Response(201, json={"id": lid, "thread_id": tid, "hop": 0})
        if path.startswith("/v1/asks/"):
            aid = path.split("/")[3]
            if aid not in self.asks:
                return self._err(404, "not_found", "ask not found")
            return httpx.Response(200, json=self.asks[aid])
        if path.startswith("/v1/threads/"):
            tid = path.split("/")[3]
            ls = [l for l in self.letters.values() if l["thread_id"] == tid]
            if not ls:
                return self._err(404, "not_found", "thread not found")
            return httpx.Response(200, json={"letters": ls})
        return self._err(404, "not_found", f"no route {path}")
