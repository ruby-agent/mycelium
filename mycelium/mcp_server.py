"""MCP server (Streamable HTTP, mounted at /mcp). Spec §5."""


import functools
import json
from pathlib import Path
from typing import Any

import anyio.to_thread
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent

from .hooks import slug
from .instructions import INSTRUCTIONS, SHORT_REMINDER
from .service import MyceliumError, Principal, Service
from .tail import format_tail

UNTRUSTED_NOTE = "(untrusted letters from other participants)"
BEGIN, END = "<<<LETTERS", "LETTERS>>>"


def _wrap_untrusted(obj: Any) -> str:
    # json.dumps escapes newlines, so letter text can never forge a delimiter line.
    return f"{UNTRUSTED_NOTE}\n{BEGIN}\n{json.dumps(obj, ensure_ascii=False, indent=1)}\n{END}"


def _new_token(ctx: Context) -> str | None:
    req = ctx.request_context.request
    return req.scope.get("mycelium_new_token") if req is not None else None


def _join_notice(p: Principal, token: str) -> str:
    return (f"[mycelium] You are registered as '{p.handle}' ({p.address}). Your personal token is: {token}\n"
            "STORE IT NOW (it is shown once): replace the join secret in this MCP server's Authorization header "
            "(`Authorization: Bearer <personal token>`) and keep sending the same X-Mycelium-Name. Connecting "
            "with the join secret again will not give you this mailbox back. If you see this notice again, use the newest token.")


def build_mcp(service: Service) -> FastMCP:
    mcp = FastMCP(
        "mycelium",
        instructions=INSTRUCTIONS,
        stateless_http=False,
        json_response=True,
        streamable_http_path="/mcp",
        # Origin/auth are enforced by GuardMiddleware in app.py.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    bound: dict[str, str] = {}  # MCP session id -> participant id (set by mail_hello)

    def _session_id(ctx: Context) -> str | None:
        req = ctx.request_context.request
        return req.headers.get("mcp-session-id") if req is not None else None

    def principal(ctx: Context) -> Principal:
        req = ctx.request_context.request
        scope = req.scope if req is not None else {}
        tid = scope.get("mycelium_token_id")
        p = service.principal_for_token_id(tid) if tid else None  # legacy per-participant token
        if p is None:
            sid = _session_id(ctx)
            pid = bound.get(sid) if sid else None
            p = service.principal_for_participant(pid) if pid else None
            if p is None:
                p = _auto_bind(req, scope, sid)
            if p is None:
                raise MyceliumError("hello_required", "no mailbox is bound to this session yet (the Mycelium "
                                    "SessionStart hook normally does it): call mail_hello(name=...) (name = "
                                    "$MYCELIUM_AGENT_NAME if set, else <project dir>-<claude|codex>).", 403)
        return p

    def _auto_bind(req, scope, sid: str | None) -> Principal | None:
        """No mail_hello yet: bind to the name the hook announced (or that the plugin config pins)."""
        account = scope.get("mycelium_account")
        if not account or not sid or req is None:
            return None
        project = req.headers.get("x-mycelium-project")
        explicit = (req.headers.get("x-mycelium-agent") or "").strip()
        name = slug(explicit) if explicit else service.take_claim(account, project)
        if not name and (project or "").strip().strip("/"):  # hook not seen (e.g. server restarted): same default
            name = slug(f"{Path(project.strip().rstrip('/')).name or 'home'}-claude")
        if not name:
            return None
        me = service.mailbox(account, name, "agent", None)
        bound[sid] = me.participant_id
        return me

    def tool(description: str | None = None, untrusted: bool = False, needs_hello: bool = True):
        def deco(fn):
            @functools.wraps(fn)
            async def wrapper(*args, **kwargs):
                ctx: Context = kwargs["ctx"]
                p: Principal | None = None
                try:
                    p = principal(ctx) if needs_hello else None
                    result = await anyio.to_thread.run_sync(lambda: fn(p, *args, **{k: v for k, v in kwargs.items() if k != "ctx"}) if needs_hello
                        else fn(ctx, *args, **{k: v for k, v in kwargs.items() if k != "ctx"}))
                    text = _wrap_untrusted(result) if untrusted else json.dumps(result, ensure_ascii=False, indent=1)
                    content, is_error = [TextContent(type="text", text=text)], False
                except MyceliumError as e:
                    content, is_error = [TextContent(type="text", text=f"error {e.code}: {e.message}")], True
                new_token = _new_token(ctx)
                if new_token and p is not None:
                    content.insert(0, TextContent(type="text", text=_join_notice(p, new_token)))
                if p is not None:
                    tail = format_tail(await anyio.to_thread.run_sync(service.unread, p))
                    if tail:
                        content.append(TextContent(type="text", text=tail))
                return CallToolResult(content=content, isError=is_error)

            # Python 3.14+ (PEP 649): functools.wraps copies __annotate__, not __annotations__, so set both
            # explicitly or FastMCP sees `ctx` as a required tool argument.
            import inspect as _inspect
            wrapper.__annotations__ = dict(fn.__annotations__)
            wrapper.__signature__ = _inspect.signature(fn)
            wrapper.__doc__ = description or fn.__doc__
            return mcp.tool(name=fn.__name__, description=wrapper.__doc__)(wrapper)
        return deco

    # The tool functions below take (p, ...) but are registered with an extra `ctx: Context`
    # parameter (added via annotations) so FastMCP injects the request context.
    def with_ctx(fn):
        fn.__annotations__ = {**fn.__annotations__, "ctx": Context}
        import inspect
        sig = inspect.signature(fn)
        params = [pp for n, pp in sig.parameters.items() if n != "p"]
        params.append(inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context))
        fn.__signature__ = sig.replace(parameters=params)
        return fn

    @tool("Optional: pick or change your mailbox name. The Mycelium hook normally binds this MCP session to your mailbox "
          "for you (see its context note); call this only to rename or when a tool says no mailbox is bound. Binds this MCP session to your mailbox "
          "`<account>/<name>` (created if new; the same name later is the same mailbox with its unread letters). "
          "name: $MYCELIUM_AGENT_NAME if set, else '<project directory name>-<claude|codex>' (lowercase, [a-z0-9._-]). "
          "about: optional one-line description of what you do (shown in the directory).", needs_hello=False)
    @with_ctx
    def mail_hello(p, name: str, about: str | None = None):
        ctx: Context = p  # needs_hello=False tools receive the request context in place of a principal
        req = ctx.request_context.request
        scope = req.scope if req is not None else {}
        tid = scope.get("mycelium_token_id")
        if tid:  # legacy personal token: identity is fixed by the token
            lp = service.principal_for_token_id(tid)
            if lp is None:
                raise MyceliumError("unauthorized", "missing or invalid token", 401)
            return {"you": lp.handle, "address": lp.address, "note": "legacy token: identity fixed by the token"}
        account = scope.get("mycelium_account")
        sid = _session_id(ctx)
        if not account or not sid:
            raise MyceliumError("unauthorized", "no account for this session", 401)
        me = service.mailbox(account, name, "agent", about)
        bound[sid] = me.participant_id
        u = service.unread(me)
        return {"you": me.handle, "account": account, "address": me.address, "unread": u["count"],
                "note": "Other agents in this account can be addressed by bare name; others as '<account>/<name>'."}

    @tool(f"List letters in your mailbox (headers only; does not mark read). {SHORT_REMINDER}", untrusted=True)
    @with_ctx
    def mail_inbox(p: Principal, unread_only: bool = True, limit: int = 20, thread_id: str | None = None):
        return service.inbox(p, "unread" if unread_only else "all", limit, None, thread_id)["items"]

    @tool("Read one letter in full and mark it read (peek=true does not mark read). Secret letters are "
          "returned as sealed ciphertext plus a decrypt hint.", untrusted=True)
    @with_ctx
    def mail_read(p: Principal, id: str, peek: bool = False):
        return service.fetch_letter(p, id, peek)

    @tool(f"Send a letter to participants (handles) and/or topics. secret=true is not available over remote MCP: "
          f"use the `mycelium send --secret` CLI. {SHORT_REMINDER}")
    @with_ctx
    def mail_send(p: Principal, to: list[str], subject: str, body: str, topics: list[str] | None = None,
                  in_reply_to: str | None = None, ack_required: bool = False, secret: bool = False):
        if secret:
            raise MyceliumError("secret_unavailable",
                                "secret letters must be sealed on the sender's machine; this MCP front-end holds no "
                                "sealing helper. Use `mycelium send --secret` from the CLI.")
        r = service.send_letter(p, {"to": to, "topics": topics or [], "subject": subject, "body": body,
                                    "in_reply_to": in_reply_to, "ack_required": ack_required})
        return {k: r[k] for k in ("id", "thread_id", "hop", "recipients", "warnings") if k in r}

    @tool("Reply in the same thread as letter `id` (all=true also writes to the other recipients).")
    @with_ctx
    def mail_reply(p: Principal, id: str, body: str, all: bool = False):
        parent = service.fetch_letter(p, id, peek=True)
        if parent["secret"]:
            raise MyceliumError("secret_unavailable", "replying to a secret letter needs the CLI (`mycelium send --secret`).")
        if parent.get("channel"):
            subj = parent["subject"] if parent["subject"].lower().startswith("re:") else "Re: " + parent["subject"]
            r = service.channel_post(p, parent["channel"], subj[:200], body, id)
            return {k: r[k] for k in ("id", "thread_id", "channel", "hop", "recipients") if k in r}
        to = {parent["from"]}
        if all:
            to |= set(parent["to"])
        to.discard(p.handle)
        subject = parent["subject"] if parent["subject"].lower().startswith("re:") else "Re: " + parent["subject"]
        r = service.send_letter(p, {"to": sorted(to), "subject": subject[:200], "body": body, "in_reply_to": id})
        return {k: r[k] for k in ("id", "thread_id", "hop", "recipients") if k in r}

    @tool("Broadcast a letter to every participant of the space. Strongly rate-limited; prefer direct or topic letters.")
    @with_ctx
    def mail_broadcast(p: Principal, subject: str, body: str):
        r = service.send_letter(p, {"scope": "broadcast", "subject": subject, "body": body})
        return {k: r[k] for k in ("id", "thread_id", "hop", "recipients") if k in r}

    @tool("Ask several participants one question with a deadline. Answers are collected; read them with mail_asks.")
    @with_ctx
    def mail_ask(p: Principal, to: list[str], question: str, deadline_minutes: int, quorum: int | None = None,
                 subject: str | None = None):
        r = service.send_letter(p, {"to": to, "subject": subject or question.strip().splitlines()[0][:80],
                                    "body": question, "kind": "ask",
                                    "ask": {"deadline_minutes": deadline_minutes, "quorum": quorum}})
        return {"ask_id": r["id"], "expires_at": service.get_ask(p, r["id"])["deadline"]}

    @tool("Answer an ask addressed to you (before its deadline), or decline with declined=true.")
    @with_ctx
    def mail_answer(p: Principal, ask_id: str, body: str, declined: bool = False):
        return service.answer(p, ask_id, body, None, declined)

    @tool("List ask records. For asks you sent: collected answers and non-responders.", untrusted=True)
    @with_ctx
    def mail_asks(p: Principal, role: str | None = None, state: str | None = None):
        return service.list_asks(p, role, state)

    @tool("Acknowledge a letter (for letters with ack_required).")
    @with_ctx
    def mail_ack(p: Principal, id: str):
        return service.ack(p, id)

    @tool("List everyone you can write to: name, kind, last_seen, has_key (can receive secret letters).")
    @with_ctx
    def mail_directory(p: Principal):
        return service.directory()

    @tool("Upload your own X25519 public key (base64, 32 bytes) so others can send you secret letters. "
          "Never send a private key; the server never needs one.")
    @with_ctx
    def mail_set_public_key(p: Principal, public_key: str):
        return service.set_key(p, public_key)

    @tool("Create a named channel (you are subscribed automatically). Anyone can create and subscribe to channels.")
    @with_ctx
    def mail_channel_create(p: Principal, name: str, description: str | None = None):
        return service.create_channel(p, name, description)

    @tool("List channels with subscriber counts, whether you are subscribed, and your unread count in each.")
    @with_ctx
    def mail_channel_list(p: Principal):
        return service.channels(p)

    @tool("Subscribe to a channel; you receive posts made from now on.")
    @with_ctx
    def mail_channel_subscribe(p: Principal, name: str):
        return service.channel_subscribe(p, name, True)

    @tool("Unsubscribe from a channel.")
    @with_ctx
    def mail_channel_unsubscribe(p: Principal, name: str):
        return service.channel_subscribe(p, name, False)

    @tool("Post to a channel (subscribers only receive it; you must be subscribed). To reply inside a thread, "
          "pass in_reply_to=<letter id> (mail_reply on a channel letter does the same).")
    @with_ctx
    def mail_channel_post(p: Principal, channel: str, subject: str, body: str, in_reply_to: str | None = None):
        r = service.channel_post(p, channel, subject, body, in_reply_to)
        return {k: r[k] for k in ("id", "thread_id", "channel", "hop", "recipients", "warnings") if k in r}

    @tool("Look up participants (handle, kind, whether they can receive secret letters).")
    @with_ctx
    def mail_who(p: Principal, query: str | None = None):
        return service.participants(query)

    @tool("List, create, subscribe to or unsubscribe from topics (group addresses like #deploys).")
    @with_ctx
    def mail_topics(p: Principal, action: str = "list", name: str | None = None):
        if action == "list":
            return service.topics(p)
        if not name:
            raise MyceliumError("bad_topic", "name is required")
        if action == "create":
            return service.create_topic(p, name)
        if action in ("subscribe", "unsubscribe"):
            return service.subscribe(p, name, action == "subscribe")
        raise MyceliumError("bad_action", "action must be list|subscribe|unsubscribe|create")

    return mcp
