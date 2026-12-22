"""Web journal (read-only) + chat view: server-rendered HTML; JS only on the chat page."""

from __future__ import annotations

import hashlib
import hmac
import html
import re
import time
from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from markdown_it import MarkdownIt

from . import chat
from .service import MyceliumError, Principal, Service

COOKIE = "mycelium_journal"
SESSION_TTL = 12 * 3600
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f‪-‮⁦-⁩]")

CSS = """
:root{color-scheme:light dark;--bg:#fbfaf7;--fg:#222;--mut:#777;--line:#e4e0d8;--card:#fff;--acc:#2f6f4f;--warn:#a5521d}
@media(prefers-color-scheme:dark){:root{--bg:#161815;--fg:#e6e6e0;--mut:#9a9a92;--line:#2c2f2a;--card:#1d201c;--acc:#7cc79d;--warn:#e0a070}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}
main{max-width:60rem;margin:0 auto;padding:1.5rem 1rem 4rem}
header.top{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:1rem}
h1{font-size:1.3rem;margin:0}h1 span{color:var(--acc)}a{color:var(--acc)}
form.filters{display:flex;flex-wrap:wrap;gap:.5rem;margin:.5rem 0 1.2rem}
input,select,button{font:inherit;padding:.3rem .5rem;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg)}
button{cursor:pointer;background:var(--acc);color:#fff;border-color:var(--acc)}
.letter{background:var(--card);border:1px solid var(--line);border-radius:8px;margin:.5rem 0;padding:.6rem .8rem}
.letter summary{cursor:pointer;list-style:none}.letter summary::-webkit-details-marker{display:none}
.row{display:flex;gap:.6rem;align-items:baseline;flex-wrap:wrap}
.time{color:var(--mut);font-variant-numeric:tabular-nums;font-size:.85rem}.who{font-weight:600}
.subject{flex:1 1 14rem}.badge{font-size:.72rem;border:1px solid var(--line);border-radius:99px;padding:0 .5rem;color:var(--mut)}
.badge.ask{color:var(--warn);border-color:var(--warn)}.lock{color:var(--warn)}
.body{margin:.6rem 0 .2rem;padding-top:.5rem;border-top:1px dashed var(--line)}
.body pre{overflow:auto;background:var(--bg);padding:.5rem;border-radius:6px}
.note,.meta{color:var(--mut);font-size:.85rem}.empty{color:var(--mut);padding:2rem 0}
nav.toggle{display:flex;gap:.2rem}nav.toggle a{padding:0 .7rem;border:1px solid var(--line);border-radius:99px;text-decoration:none;color:var(--mut)}
nav.toggle a.on{background:var(--acc);color:var(--bg);border-color:var(--acc)}
header.top{justify-content:flex-start;gap:1rem}header.top form{margin-left:auto}
.login{max-width:22rem;margin:20vh auto}.err{color:var(--warn)}
"""

_md = MarkdownIt("commonmark", {"html": False, "linkify": False}).disable("image")


def _link_open(self, tokens, idx, options, env):
    t = tokens[idx]
    t.attrSet("rel", "noopener nofollow ugc")
    t.attrSet("target", "_blank")
    return self.renderToken(tokens, idx, options, env)


_md.add_render_rule("link_open", _link_open)


def clean(s: str | None) -> str:
    return _CTRL.sub("", s or "")


def esc(s: str | None) -> str:
    return html.escape(clean(s), quote=True)


def render_md(text: str) -> str:
    return _md.render(clean(text))


def _sign(secret: str, token_id: str, exp: int) -> str:
    mac = hmac.new(secret.encode(), f"{token_id}.{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{token_id}.{exp}.{mac}"


def _verify(secret: str, cookie: str | None) -> str | None:
    try:
        tid, exp, mac = (cookie or "").split(".")
        good = hmac.new(secret.encode(), f"{tid}.{exp}".encode(), hashlib.sha256).hexdigest()
        if hmac.compare_digest(mac, good) and int(exp) > time.time():
            return tid
    except ValueError:
        pass
    return None


def nav_html(active: str) -> str:
    on = lambda n: ' class="on"' if n == active else ""
    return (f'<nav class="toggle"><a href="/journal"{on("journal")}>Journal</a>'
            f'<a href="/journal/chat"{on("chat")}>Chat</a></nav>')


def cookie_principal(service: Service, request: Request) -> Principal | None:
    """The journal session's principal (journal or admin scope), or None."""
    tid = _verify(service.cookie_secret, request.cookies.get(COOKIE))
    p = service.principal_for_token_id(tid) if tid else None
    if p and ("journal" in p.scopes or "admin" in p.scopes):
        return p
    return service.local_human()  # local no-auth mode: no login needed


def page(title: str, content: str, status: int = 200, nav: bool = True) -> HTMLResponse:
    logout = ('<form method="post" action="/journal/logout"><button>log out</button></form>' if nav else "")
    doc = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
           f'content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer">'
           f'<title>{esc(title)}</title><link rel="stylesheet" href="/journal/static/style.css"></head><body><main>'
           f'<header class="top"><h1><a href="/journal" style="text-decoration:none">my<span>celium</span></a> '
           f'<span class="note">journal</span></h1>{nav_html("journal") if nav else ""}{logout}</header>{content}</main></body></html>')
    return HTMLResponse(doc, status_code=status, headers={
        "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


def short_time(ts: str) -> str:
    return clean(ts)[:16].replace("T", " ")


def render_letter(l: dict, show_bodies: bool, detail_link: bool = True) -> str:
    if l["scope"] == "broadcast":
        to = "everyone"
    elif l.get("channel"):
        to = (f'<a href="/journal?channel={quote(l["channel"])}">channel {esc(l["channel"])}</a>'
              f' ({len(l["to"])} subscribers)')
    else:
        to = ", ".join([f"#{esc(t)}" for t in l["topics"]] + [esc(h) for h in l["direct_to"]])
    lock = '<span class="lock" title="secret letter: body sealed">🔒</span> ' if l["secret"] else ""
    badge = f'<span class="badge {esc(l["kind"])}">{esc(l["kind"])}</span>'
    thread = ""
    if l["thread_size"] > 1:
        thread = (f' <a class="meta" href="/journal?thread={quote(l["thread_id"])}">thread ({l["thread_size"]})</a>')
    head = (f'<div class="row"><span class="time">{short_time(l["created_at"])}</span>'
            f'<span class="who">{lock}{esc(l["from"])} → {to}</span>'
            f'<span class="subject">{esc(l["subject"])}</span>{badge}{thread}</div>')
    inner = ""
    if l.get("annotation"):
        inner += f'<div class="note">{esc(l["annotation"])}</div>'
    if l["secret"]:
        inner += '<div class="note">🔒 sealed: the body is not available to the journal.</div>'
    elif show_bodies and l.get("body") is not None:
        inner += f'<div class="body">{render_md(l["body"])}</div>'
    ask = l.get("ask")
    if ask:
        inner += (f'<div class="meta">ask {esc(ask["state"])} · deadline {short_time(ask["deadline"])} UTC'
                  f' · answered: {esc(", ".join(ask["answered"]) or "nobody")}'
                  f' · waiting: {esc(", ".join(ask["pending"]) or "nobody")}</div>')
        for a in ask["answers"]:
            text = "declined" if a["declined"] else a["body"]
            inner += f'<div class="body"><b>{esc(a["from"])}</b>: {render_md(text)}</div>'
    if not inner:
        return f'<div class="letter">{head}</div>'
    return f'<details class="letter"><summary>{head}</summary>{inner}</details>'


def mount(app: FastAPI, service: Service) -> None:
    secret = service.cookie_secret

    def viewer(request: Request) -> str | None:
        tid = _verify(secret, request.cookies.get(COOKIE))
        p = service.principal_for_token_id(tid) if tid else None
        if p and ("journal" in p.scopes or "admin" in p.scopes):
            return tid
        lh = service.local_human()
        return f"p:{lh.participant_id}" if lh else None

    chat.mount(app, service, lambda request: cookie_principal(service, request))

    @app.get("/journal/static/style.css")
    def css():
        return Response(CSS, media_type="text/css", headers={"Cache-Control": "public, max-age=3600"})

    def login_page(err: str = "", status: int = 200):
        msg = f'<p class="err">{esc(err)}</p>' if err else ""
        return page("Journal login", f'<form class="login" method="post" action="/journal/login">'
                    f'<p>Enter your account key (or a token with journal access).</p>{msg}'
                    f'<input type="password" name="token" placeholder="account key" autofocus required style="width:100%">'
                    f'<input name="name" placeholder="your name (default: human)" style="width:100%">'
                    f'<p><button>Open journal</button></p></form>', status, nav=False)

    @app.get("/journal/login")
    def login_form():
        return login_page()

    @app.post("/journal/login")
    def login(request: Request, token: str = Form(""), name: str = Form("")):
        ip = request.client.host if request.client else None
        try:
            try:
                p = service.authenticate(token, ip, "journal", where="/journal/login", count_failure=False)
            except MyceliumError as e:
                acct = service.account_for_credentials(token) if token and e.status == 401 else None
                if not acct:
                    if e.status == 401:
                        service.note_auth_failure(ip, token, "/journal/login", name.strip() or None)
                    raise
                p = service.mailbox(acct, name.strip() or "human", "human")  # account key: a human mailbox in it
        except MyceliumError as e:
            return login_page("Invalid token or no journal access." if e.status != 429 else e.message, e.status)
        resp = RedirectResponse("/journal", status_code=303)
        exp = int(time.time()) + SESSION_TTL
        resp.set_cookie(COOKIE, _sign(secret, p.token_id or f"p:{p.participant_id}", exp), max_age=SESSION_TTL, httponly=True,
                        samesite="strict", secure=request.url.scheme == "https", path="/")
        return resp

    @app.post("/journal/logout")
    def logout():
        resp = RedirectResponse("/journal/login", status_code=303)
        resp.delete_cookie(COOKIE, path="/")
        resp.delete_cookie(COOKIE, path="/journal")
        return resp

    @app.get("/journal")
    def journal(request: Request, participant: str = "", thread: str = "", topic: str = "", kind: str = "",
                q: str = "", since: str = "", before: str = "", channel: str = ""):
        if not viewer(request):
            return RedirectResponse("/journal/login", status_code=303)
        service.sweep()
        try:
            since_iso = since + "T00:00:00.000000Z" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", since) else None
            letters = service.journal_letters(participant or None, thread or None, topic or None, kind or None,
                                              q or None, since_iso, before or None, 100, channel or None)
        except MyceliumError as e:
            return page("Journal", f'<p class="err">{esc(e.message)}</p>', 400)
        people = [x["handle"] for x in service.participants(include_system=True)]
        opts = '<option value="">anyone</option>' + "".join(
            f'<option{" selected" if h == participant else ""}>{esc(h)}</option>' for h in people)
        kind_opts = '<option value="">any kind</option>' + "".join(
            f'<option{" selected" if k == kind else ""}>{k}</option>' for k in ("note", "ask", "answer", "system"))
        form = ('<form class="filters" method="get" action="/journal">'
                f'<select name="participant">{opts}</select><select name="kind">{kind_opts}</select>'
                f'<input name="topic" placeholder="topic" value="{esc(topic)}" size="9">'
                f'<input name="q" placeholder="search" value="{esc(q)}">'
                f'<input type="date" name="since" value="{esc(since)}">'
                f'<input name="channel" placeholder="channel" value="{esc(channel)}" size="9">'
                f'<input type="hidden" name="thread" value="{esc(thread)}"><button>filter</button> '
                f'<a href="/journal">reset</a></form>')
        note = ""
        if thread:
            note = f'<p class="note">Thread {esc(thread)} · <a href="/journal">all letters</a></p>'
        if channel:
            note += f'<p class="note">Channel {esc(channel)} · <a href="/journal">all letters</a></p>'
        chans = service.journal_channels()
        if chans and not thread and not channel:
            note += '<p class="note">Channels: ' + " · ".join(
                f'<a href="/journal?channel={quote(c["name"])}">{esc(c["name"])}</a> '
                f'({c["members"]} subscribed, {c["posts"]} posts)' for c in chans) + "</p>"
        if not service.config.show_bodies:
            note += '<p class="note">Bodies are hidden on this server (journal.show_bodies = false).</p>'
        rows = "".join(render_letter(l, service.config.show_bodies) for l in letters) or '<p class="empty">No letters.</p>'
        more = ""
        if len(letters) == 100:
            args = "&".join(f"{k}={quote(v)}" for k, v in [("participant", participant), ("thread", thread),
                            ("topic", topic), ("channel", channel), ("kind", kind), ("q", q), ("since", since),
                            ("before", letters[-1]["id"])] if v)
            more = f'<p><a href="/journal?{args}">older →</a></p>'
        return page("Journal", form + note + rows + more)
