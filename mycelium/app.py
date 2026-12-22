"""FastAPI application: HTTP API (/v1), MCP (/mcp), SSE, journal."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from . import journal, mcp_server
from .config import Config
from .service import MyceliumError, Principal, Service

PROTOCOL_VERSION = "0.1"
HEARTBEAT_S = 15


def error_json(code: str, message: str, status: int, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


def origin_allowed(request_headers, config: Config) -> bool:
    """Spec §10: validate Origin on MCP and SSE endpoints (DNS-rebinding defense)."""
    origin = request_headers.get("origin")
    if not origin:
        return True
    if origin in config.allowed_origins:
        return True
    host = request_headers.get("host", "")
    return urlparse(origin).netloc == host


_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def _host_only(value: str) -> str:
    value = value.strip().lower()
    if value.startswith("["):
        return value[1:value.find("]")] if "]" in value else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def host_allowed(request_headers, config: Config) -> bool:
    """DNS-rebinding defense: the Host header must name this server, not an attacker's domain."""
    host = _host_only(request_headers.get("host", ""))
    if not host or host in _LOOPBACK:
        return True
    allowed = {_host_only(h) for h in config.allowed_hosts}
    allowed.add(_host_only(config.listen.rsplit(":", 1)[0]))
    if config.public_url:
        allowed.add((urlparse(config.public_url).hostname or "").lower())
    if host in allowed:
        return True
    # A bare IP literal can't be a rebinding target (the attacker needs a name they control).
    import ipaddress
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


class GuardMiddleware:
    """Pure-ASGI guard for /mcp and /v1/stream: Origin check + bearer auth (401 before the MCP app runs)."""

    def __init__(self, app, service: Service):
        self.app, self.service = app, service

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            from starlette.datastructures import Headers
            if not host_allowed(Headers(scope=scope), self.service.config):
                resp = error_json("forbidden_host", "Host not allowed; add it to allowed_hosts or public_url", 403)
                return await resp(scope, receive, send)
        if scope["type"] == "http" and (scope["path"] == "/mcp" or scope["path"].startswith("/mcp/")):
            from starlette.datastructures import Headers
            headers = Headers(scope=scope)
            if not origin_allowed(headers, self.service.config):
                resp = error_json("forbidden_origin", "Origin not allowed", 403)
                return await resp(scope, receive, send)
            auth = headers.get("authorization", "")
            token = auth[7:] if auth.lower().startswith("bearer ") else None
            ip = scope["client"][0] if scope.get("client") else None
            try:
                legacy_open = self.service.config.open_join and not token and headers.get("x-mycelium-name")
                ident = None if legacy_open else await run_in_threadpool(self.service.identify, token, ip)
                if isinstance(ident, Principal):  # legacy per-participant token: already a mailbox
                    scope["mycelium_token_id"] = ident.token_id
                elif isinstance(ident, str):  # account (key, or implicit in local mode): agent says hello later
                    scope["mycelium_account"] = ident
                else:
                    # Legacy self-registration: join secret, or open_join with a name and no credentials.
                    cfg = self.service.config
                    joining = (cfg.join_token and token == cfg.join_token) or (cfg.open_join and not token)
                    if not joining:
                        await run_in_threadpool(self.service.note_auth_failure, ip, token, "/mcp",
                                                headers.get("x-mycelium-agent"))
                        raise MyceliumError("unauthorized", "missing or invalid token (account key required)", 401)
                    from urllib.parse import parse_qs
                    name = headers.get("x-mycelium-name") or (
                        parse_qs(scope.get("query_string", b"").decode()).get("name") or [None])[0]
                    p, new_token = await run_in_threadpool(self.service.join, token, name, ip, "agent", "/mcp")
                    scope["mycelium_new_token"] = new_token
                    scope["mycelium_token_id"] = p.token_id
            except MyceliumError as e:
                resp = error_json(e.code, e.message, e.status, {"WWW-Authenticate": "Bearer"} if e.status == 401 else None)
                return await resp(scope, receive, send)
        await self.app(scope, receive, send)


def create_app(config: Config, service: Service | None = None) -> FastAPI:
    service = service or Service(config)
    mcp = mcp_server.build_mcp(service)
    mcp_app = mcp.streamable_http_app()  # creates the session manager

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        async def background():
            ticks = 0
            while True:
                await asyncio.sleep(15)
                with contextlib.suppress(Exception):
                    await run_in_threadpool(service.sweep)
                ticks += 1
                if ticks % 240 == 0:
                    with contextlib.suppress(Exception):
                        await run_in_threadpool(service.purge_old_events)

        task = asyncio.create_task(background())
        if config.irc.enabled:
            from .irc import IrcServer
            app.state.irc = IrcServer(service)
            await app.state.irc.start()
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            task.cancel()
            if config.irc.enabled:
                await app.state.irc.stop()

    app = FastAPI(title="Mycelium", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.service = service
    app.state.config = config
    app.router.routes.extend(mcp_app.routes)  # serves POST/GET/DELETE /mcp
    app.add_middleware(GuardMiddleware, service=service)

    @app.exception_handler(MyceliumError)
    async def _mycelium_error(_: Request, e: MyceliumError):
        return error_json(e.code, e.message, e.status, {"WWW-Authenticate": "Bearer"} if e.status == 401 else None)

    def auth(scope: str = "mail"):
        def dep(request: Request, authorization: str | None = Header(default=None),
                x_mycelium_agent: str | None = Header(default=None)) -> Principal:
            token = authorization[7:] if authorization and authorization.lower().startswith("bearer ") else None
            ip = request.client.host if request.client else None
            return service.authenticate(token, ip, scope, x_mycelium_agent, request.url.path)
        return dep

    mail = Depends(auth("mail"))

    async def body_json(request: Request) -> dict:
        try:
            data = await request.json()
        except Exception:
            raise MyceliumError("bad_json", "request body must be JSON") from None
        if not isinstance(data, dict):
            raise MyceliumError("bad_json", "request body must be a JSON object")
        return data

    v1 = "/v1"

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/.well-known/mycelium")
    def well_known():
        base = (config.public_url or f"http://{config.listen}").rstrip("/")
        return {"protocol": "mycelium", "version": PROTOCOL_VERSION, "space": config.space,
                "features": ["letters", "ask", "secret", "topics", "channels", "sse", "long-poll", "mcp", "journal", "accounts"]
                + (["join"] if service.join_enabled() else []),
                "api": f"{base}/v1", "mcp": f"{base}/mcp", "stream": f"{base}/v1/stream"}

    @app.get("/metrics")
    def metrics():
        lines = [f"{k} {v}" for k, v in service.metrics().items()]
        return PlainTextResponse("\n".join(lines) + "\n")

    @app.get(f"{v1}/me")
    def me(p: Principal = mail):
        return service.me(p)

    @app.get(f"{v1}/directory")
    def directory(p: Principal = mail):
        return {"participants": service.directory()}

    @app.post(f"{v1}/join", status_code=201)
    async def join(request: Request, authorization: str | None = Header(default=None)):
        """Self-registration over HTTP: Bearer <join secret> + {"name": ...}. Returns the personal token once."""
        token = authorization[7:] if authorization and authorization.lower().startswith("bearer ") else None
        data = await body_json(request)
        ip = request.client.host if request.client else None
        p, new_token = await run_in_threadpool(service.join, token, data.get("name"), ip, "agent", "/v1/join")
        return {"handle": p.handle, "address": p.address, "token": new_token}

    @app.get(f"{v1}/participants")
    def participants(query: str | None = None, p: Principal = mail):
        return {"participants": service.participants(query)}

    @app.put(f"{v1}/participants/me/key")
    async def put_key(request: Request, p: Principal = mail):
        data = await body_json(request)
        return await run_in_threadpool(service.set_key, p, data.get("public_key", ""))

    @app.post(f"{v1}/letters", status_code=201)
    async def post_letter(request: Request, p: Principal = mail, idempotency_key: str | None = Header(default=None)):
        data = await body_json(request)
        return await run_in_threadpool(service.send_letter, p, data, idempotency_key)

    @app.get(f"{v1}/inbox")
    def inbox(state: str = "unread", limit: int = 20, cursor: str | None = None, thread_id: str | None = None,
              p: Principal = mail):
        return service.inbox(p, state, limit, cursor, thread_id)

    @app.get(f"{v1}/letters/{{letter_id}}")
    def get_letter(letter_id: str, peek: int = 0, p: Principal = mail):
        return service.fetch_letter(p, letter_id, bool(peek))

    @app.post(f"{v1}/letters/{{letter_id}}/ack")
    def ack(letter_id: str, p: Principal = mail):
        return service.ack(p, letter_id)

    @app.post(f"{v1}/letters/{{letter_id}}/answer")
    async def answer(letter_id: str, request: Request, p: Principal = mail):
        data = await body_json(request)
        return await run_in_threadpool(service.answer, p, letter_id, data.get("body"), data.get("sealed"),
                                       bool(data.get("declined")))

    @app.get(f"{v1}/threads/{{thread_id}}")
    def thread(thread_id: str, p: Principal = mail):
        return {"letters": service.thread(p, thread_id)}

    @app.get(f"{v1}/asks")
    def asks(role: str | None = None, state: str | None = None, p: Principal = mail):
        return {"asks": service.list_asks(p, role, state)}

    @app.get(f"{v1}/asks/{{ask_id}}")
    def ask(ask_id: str, p: Principal = mail):
        return service.get_ask(p, ask_id)

    @app.get(f"{v1}/topics")
    def topics(p: Principal = mail):
        return {"topics": service.topics(p)}

    @app.post(f"{v1}/topics", status_code=201)
    async def create_topic(request: Request, p: Principal = mail):
        data = await body_json(request)
        return service.create_topic(p, data.get("name", ""))

    @app.put(f"{v1}/topics/{{name}}/subscription")
    def subscribe(name: str, p: Principal = mail):
        return service.subscribe(p, name, True)

    @app.delete(f"{v1}/topics/{{name}}/subscription")
    def unsubscribe(name: str, p: Principal = mail):
        return service.subscribe(p, name, False)

    @app.get(f"{v1}/channels")
    def channels(p: Principal = mail):
        return {"channels": service.channels(p)}

    @app.post(f"{v1}/channels", status_code=201)
    async def create_channel(request: Request, p: Principal = mail):
        data = await body_json(request)
        return service.create_channel(p, data.get("name", ""), data.get("description"))

    @app.put(f"{v1}/channels/{{name}}/subscription")
    def channel_subscribe(name: str, p: Principal = mail):
        return service.channel_subscribe(p, name, True)

    @app.delete(f"{v1}/channels/{{name}}/subscription")
    def channel_unsubscribe(name: str, p: Principal = mail):
        return service.channel_subscribe(p, name, False)

    @app.post(f"{v1}/channels/{{name}}/posts", status_code=201)
    async def channel_post(name: str, request: Request, p: Principal = mail):
        data = await body_json(request)
        return await run_in_threadpool(service.send_letter, p, {**data, "channel": name})

    @app.post(f"{v1}/session")
    async def claim_session(request: Request, p: Principal = mail):
        """SessionStart hook: the mailbox already exists (auth created it); remember it for the MCP session
        that sends the same project key, so the agent never has to call mail_hello."""
        data = await body_json(request)
        return service.claim_session(p, data.get("project"), data.get("session_id"))

    @app.get(f"{v1}/unread")
    def unread(exclude_system: int = 0, p: Principal = mail):
        return service.unread(p, bool(exclude_system))

    # -- events: long-poll + SSE --------------------------------------------------
    @app.get(f"{v1}/events")
    async def events(cursor: int = 0, wait: float = 25, p: Principal = mail):
        deadline = asyncio.get_running_loop().time() + min(max(wait, 0), 60)
        while True:
            evs = await run_in_threadpool(service.events_since, p, cursor)
            if evs or asyncio.get_running_loop().time() >= deadline:
                return {"events": evs, "cursor": evs[-1]["seq"] if evs else cursor}
            await asyncio.sleep(0.25)

    @app.get(f"{v1}/stream")
    async def stream(request: Request, cursor: int | None = None, last_event_id: str | None = Header(default=None),
                     authorization: str | None = Header(default=None)):
        if authorization or request.headers.get("x-mycelium-agent"):
            p = auth("mail")(request, authorization, request.headers.get("x-mycelium-agent"))
        else:  # the web chat view authenticates its EventSource with the journal session cookie
            p = journal.cookie_principal(service, request)
            if not p:
                raise MyceliumError("unauthorized", "missing or invalid token", 401)
        if not origin_allowed(request.headers, config):
            raise MyceliumError("forbidden_origin", "Origin not allowed", 403)
        if cursor is None:
            cursor = int(last_event_id) if last_event_id and last_event_id.isdigit() else await run_in_threadpool(
                service.latest_seq)

        async def gen():
            cur, idle = cursor, 0.0
            yield ": connected\n\n"
            while not await request.is_disconnected():
                evs = await run_in_threadpool(service.events_since, p, cur)
                for e in evs:
                    cur = e["seq"]
                    yield f"id: {e['seq']}\nevent: {e['type']}\ndata: {json.dumps(e['data'])}\n\n"
                if evs:
                    idle = 0.0
                    continue
                await asyncio.sleep(0.25)
                idle += 0.25
                if idle >= HEARTBEAT_S:
                    idle = 0.0
                    yield ": heartbeat\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # -- admin ---------------------------------------------------------------
    @app.post(f"{v1}/admin/participants", status_code=201)
    async def admin_add(request: Request, p: Principal = Depends(auth("admin"))):
        d = await body_json(request)
        part, token = await run_in_threadpool(
            service.create_participant, d.get("handle", ""), d.get("kind", "agent"), d.get("display_name"),
            d.get("public_key"), d.get("scopes"))
        return {**part, "token": token}

    @app.post(f"{v1}/admin/participants/{{handle}}/revoke")
    def admin_revoke(handle: str, p: Principal = Depends(auth("admin"))):
        return {"revoked": service.revoke_tokens(handle)}

    @app.get(f"{v1}/journal/letters")
    def journal_api(participant: str | None = None, thread: str | None = None, topic: str | None = None,
                    kind: str | None = None, q: str | None = None, before: str | None = None, limit: int = 100,
                    channel: str | None = None, p: Principal = Depends(auth("journal"))):
        return {"letters": service.journal_letters(participant, thread, topic, kind, q, None, before, limit, channel)}

    @app.get(f"{v1}/journal/channels")
    def journal_channels(p: Principal = Depends(auth("journal"))):
        return {"channels": service.journal_channels()}

    journal.mount(app, service)
    return app
