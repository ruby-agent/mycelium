"""IRC-client-like chat view for the web journal: server-rendered HTML + one small static JS file."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .irc import auto_subject, short_id
from .service import SUBJECT_MAX, MyceliumError, Principal, Service

STATIC = Path(__file__).parent / "static"
CHAT_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
HELP = ("/join #chan · /part [#chan] · /msg <nick> <text> · /reply <id> <text> · /answer <id> <text|decline> · "
        "/ask <nick,nick> <minutes> <question>")


def _read_only(p: Principal) -> bool:
    return "admin" in p.scopes or "mail" not in p.scopes


def _conv_of(l: dict, me: str | None, members: set[str]) -> tuple[str, str, str]:
    """(key, label, section) of the conversation a letter belongs to."""
    if l.get("channel"):
        return "#" + l["channel"], "#" + l["channel"], "chan"
    if l["scope"] == "broadcast":
        return "*", "everyone", "chan"
    if l["topics"] and not l["direct_to"]:
        return "~" + l["topics"][0], "~" + l["topics"][0], "chan"
    others = sorted(members - {me}) if me else sorted(members)
    if me and not others:
        others = [me]
    if me and len(others) == 1:
        return "dm:" + others[0], others[0], "dm"
    if not me and len(others) == 2:
        return "dm:" + ",".join(others), " ↔ ".join(others), "dm"
    # A group is its participant set (me included), not one thread: every thread among the same people, such as a
    # continuation started after the hop limit, lands in one conversation.
    return group_key(members), ", ".join(others), "grp"


CONT = " (cont.)"


def group_key(members) -> str:
    return "g:" + ",".join(sorted(set(members)))


def _short(handle: str) -> str:
    return handle.rsplit("/", 1)[-1]


def _bare_subject(subject: str) -> str:
    return re.sub(r"^(re:\s*)+", "", subject or "", flags=re.I).strip()


def continuation_subject(subject: str) -> str:
    """Subject of a thread that carries on one closed by the hop limit (no stacked "(cont.)")."""
    base = _bare_subject(subject) or "message"
    return base if base.endswith(CONT) else base[: SUBJECT_MAX - len(CONT)] + CONT


def _group_label(others: list[str], subject: str) -> str:
    shorts = [_short(h) for h in others]
    names = [s if shorts.count(s) == 1 else h for s, h in zip(shorts, others)]  # full handle when short is ambiguous
    return ", ".join(names) + (f" · {subject}" if subject else "")


def _text(l: dict, show_bodies: bool) -> str:
    subject, body = l["subject"], l.get("body")
    if l["secret"]:
        return f"🔒 {subject} [sealed]"
    if not show_bodies or body is None:
        text = subject
    elif l.get("in_reply_to"):
        text = f"↳ [{subject}] {body}".rstrip()
    elif subject == auto_subject(body) or not body.strip():
        text = body if body.strip() else subject
    else:
        text = f"{subject}: {body}"
    if l["kind"] == "ask":
        a = l.get("ask") or {}
        text = f"[ask, deadline {(a.get('deadline') or '?')[:16].replace('T', ' ')} UTC] " + text
    elif l["kind"] == "answer":
        text = "[answer] " + text
    elif l["kind"] == "system":
        text = "[system] " + text
    return text


def mount(app: FastAPI, service: Service, principal) -> None:
    from .journal import clean, esc, nav_html

    cfg = service.config

    @app.get("/journal/static/chat.js")
    def chat_js():
        return Response((STATIC / "chat.js").read_bytes(), media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})

    @app.get("/journal/static/chat.css")
    def chat_css():
        return Response((STATIC / "chat.css").read_bytes(), media_type="text/css",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})

    def load(p: Principal):
        """Group the letters visible to p into conversations."""
        is_admin = "admin" in p.scopes
        me = None if is_admin else p.handle
        letters = service.journal_letters(me, None, None, None, None, None, None, 500, None)
        letters.reverse()
        thread_members: dict[str, set[str]] = {}
        legacy: dict[str, str] = {}  # old per-thread key "g:<thread id>" -> participant-set key
        for l in letters:
            if not l.get("channel") and l["scope"] != "broadcast":
                thread_members.setdefault(l["thread_id"], set()).update({l["from"], *l["to"]})
        convs: dict[str, dict] = {}
        for l in letters:
            members = thread_members.get(l["thread_id"], {l["from"], *l["to"]})
            key, label, sect = _conv_of(l, me, members)
            c = convs.setdefault(key, {"key": key, "label": label, "section": sect, "letters": [], "unread": 0})
            c["letters"].append(l)
            if sect == "grp":
                c.setdefault("threads", {}).setdefault(l["thread_id"], []).append(l)
                legacy["g:" + l["thread_id"]] = key
        for c in convs.values():
            if c["section"] != "grp":
                continue
            # threads in the order they started; each keeps its letters in time order
            threads = sorted(c["threads"].values(), key=lambda ls: (ls[0]["created_at"], ls[0]["thread_id"]))
            c["threads"] = threads
            c["letters"] = [l for ls in threads for l in ls]
            newest = threads[-1]
            c["subject"] = _bare_subject(next((l["subject"] for l in newest if l["id"] == l["thread_id"]),
                                              newest[0]["subject"]))
            c["label"] = _group_label(c["label"].split(", "), c["subject"])
        chans = ([c["name"] for c in service.journal_channels()] if is_admin
                 else [c["name"] for c in service.channels(p) if c["subscribed"]])
        for n in chans:
            convs.setdefault("#" + n, {"key": "#" + n, "label": "#" + n, "section": "chan", "letters": [], "unread": 0})
        # Everyone else in the directory, so a fresh mailbox can start a conversation with a click.
        for d in service.directory():
            name = d["name"]
            if name != me and "dm:" + name not in convs:
                convs["dm:" + name] = {"key": "dm:" + name, "label": name, "section": "people", "letters": [], "unread": 0}
        return me, convs, legacy

    def group_target(p: Principal, conv: str) -> tuple[list[str], list[dict]]:
        """(other members, newest thread) of a group conversation; conv is a set key or an old "g:<thread id>"."""
        ref = conv[2:]
        if "," not in ref:  # legacy per-thread key
            th = service.thread(p, ref)
            members = {h for l in th for h in (l["from"], *l["to"])} | {p.handle}
        else:
            members = set(ref.split(","))
        key = group_key(members)
        _, convs, _ = load(p)
        c = convs.get(key)
        if not c or p.handle not in members:
            raise MyceliumError("not_found", "group conversation not found", 404)
        return sorted(members - {p.handle}), service.thread(p, c["threads"][-1][0]["thread_id"])

    def run_input(p: Principal, conv: str, text: str) -> tuple[str, str]:
        """Execute one input line. Returns (notice, conversation to show)."""
        text = text.strip()
        if not text:
            return "", conv
        send = lambda d: service.send_letter(p, d)
        if not text.startswith("/") or text.startswith("//"):
            text = text[1:] if text.startswith("//") else text
            subj = auto_subject(text)[:SUBJECT_MAX]
            if conv.startswith("#"):
                send({"channel": conv[1:], "subject": subj, "body": text})
            elif conv.startswith("dm:") and "," not in conv:
                send({"to": [conv[3:]], "subject": subj, "body": text})
            elif conv.startswith("g:"):
                others, th = group_target(p, conv)
                try:
                    send({"to": others, "in_reply_to": th[-1]["id"],
                          "subject": ("Re: " + _bare_subject(th[0]["subject"]))[:SUBJECT_MAX], "body": text})
                except MyceliumError as e:
                    if e.code != "hop_limit":
                        raise
                    # The newest thread is full: carry on in a new thread with the same people (same conversation).
                    send({"to": others, "subject": continuation_subject(th[0]["subject"]), "body": text})
                    return "thread hit the hop limit; continued in a new thread", group_key([*others, p.handle])
                return "", group_key([*others, p.handle])
            else:
                raise MyceliumError("no_target", "select a channel or DM first (or use /msg <nick> <text>)")
            return "", conv
        cmd, _, rest = text[1:].partition(" ")
        cmd, rest = cmd.lower(), rest.strip()
        if cmd == "join":
            name = rest.lstrip("#").lower()
            if not name:
                raise MyceliumError("usage", "usage: /join #channel")
            try:
                service.channel_subscribe(p, name, True)
            except MyceliumError as e:
                if e.code != "unknown_channel":
                    raise
                service.create_channel(p, name)
            return f"joined #{name}", "#" + name
        if cmd == "part":
            name = (rest or (conv if conv.startswith("#") else "")).lstrip("#").lower()
            if not name:
                raise MyceliumError("usage", "usage: /part #channel")
            service.channel_subscribe(p, name, False)
            return f"left #{name}", ""
        if cmd == "msg":
            nick, _, body = rest.partition(" ")
            nick, body = nick.lstrip("@").lower(), body.strip()
            if not nick or not body:
                raise MyceliumError("usage", "usage: /msg <nick> <text>")
            send({"to": [nick], "subject": auto_subject(body)[:SUBJECT_MAX], "body": body})
            return "", "dm:" + nick
        if cmd in ("reply", "answer"):
            lid_s, _, body = rest.partition(" ")
            body = body.strip()
            if not lid_s or not body:
                raise MyceliumError("usage", f"usage: /{cmd} <id> <text>")
            lid = service.resolve_letter_id(p, lid_s)
            if cmd == "answer":
                declined = body.lower() == "decline"
                r = service.answer(p, lid, None if declined else body, None, declined)
                return f"answered {short_id(lid)} (ask is {r['ask_state']})", conv
            parent = service.fetch_letter(p, lid, True)
            data: dict = {"in_reply_to": lid, "subject": ("Re: " + parent["subject"])[:SUBJECT_MAX], "body": body}
            if not parent.get("channel"):
                data["to"] = ([parent["from"]] if parent["from"] != p.handle
                              else [h for h in parent.get("to", []) if h != p.handle])
            send(data)
            return "", conv
        if cmd == "ask":
            m = re.match(r"(\S+)\s+(\d+(?:\.\d+)?)\s+(.+)$", rest, re.S)
            if not m:
                raise MyceliumError("usage", "usage: /ask <nick,nick> <minutes> <question>")
            nicks = [n.lstrip("@").lower() for n in re.split(r"[,\s]+", m.group(1)) if n]
            send({"to": nicks, "kind": "ask", "subject": auto_subject(m.group(3))[:SUBJECT_MAX], "body": m.group(3),
                  "ask": {"deadline_minutes": float(m.group(2))}})
            return f"ask sent to {', '.join(nicks)}", ("dm:" + nicks[0] if len(nicks) == 1 else conv)
        raise MyceliumError("unknown_command", f"unknown command /{cmd}. {HELP}")

    def render(p: Principal, conv: str, notice: str = "", status: int = 200) -> HTMLResponse:
        service.sweep()
        ro = _read_only(p)
        me, convs, legacy = load(p)
        conv = legacy.get(conv, conv)
        unread_ids: set[str] = set() if ro else set(service.unread(p)["ids"])
        if conv not in convs:
            conv = ""
        cur = convs.get(conv)
        for c in convs.values():
            c["unread"] = sum(1 for l in c["letters"] if l["id"] in unread_ids)
            c["last"] = c["letters"][-1]["created_at"] if c["letters"] else ""
        if cur and not ro:  # looking at it = reading it
            for l in cur["letters"]:
                if l["id"] in unread_ids:
                    try:
                        service.fetch_letter(p, l["id"])
                    except MyceliumError:
                        pass
            cur["unread"] = 0

        def section(title: str, sect: str, by_time: bool) -> str:
            items = [c for c in convs.values() if c["section"] == sect]
            if not items:
                return ""
            items.sort(key=(lambda c: c["last"]) if by_time else (lambda c: c["label"]), reverse=by_time)
            out = f"<h2>{title}</h2>"
            for c in items:
                cls = ("on " if c["key"] == conv else "") + ("unread" if c["unread"] else "")
                badge = f'<span class="badge">{c["unread"]}</span>' if c["unread"] else ""
                out += (f'<a class="{cls.strip()}" href="/journal/chat?c={quote(c["key"])}" title="{esc(c["label"])}">'
                        f'<span>{esc(c["label"])}</span>{badge}</a>')
            return out

        side = (section("Channels", "chan", False) + section("Direct messages", "dm", True)
                + section("Groups", "grp", True) + section("People", "people", False)) or '<p class="note" style="padding:.8rem">No conversations yet.</p>'

        last_day, rows = "", ""
        if cur:
            starts = {ls[0]["id"]: ls for ls in cur.get("threads", [])}
            for l in cur["letters"]:
                if l["id"] in starts:
                    ls = starts[l["id"]]
                    subj = next((x["subject"] for x in ls if x["id"] == x["thread_id"]), ls[0]["subject"])
                    rows += (f'<div class="thread">thread: {esc(_bare_subject(subj))} · {len(ls)} '
                             f'letter{"s" if len(ls) != 1 else ""} · {short_id(l["thread_id"])}</div>')
                    last_day = ""
                day, hm = l["created_at"][:10], l["created_at"][11:16]
                if day != last_day:
                    last_day = day
                    rows += f'<div class="day">{esc(day)}</div>'
                cls = "m " + {"ask": "ask", "system": "sys"}.get(l["kind"], "")
                rows += (f'<div class="{cls.strip()}"><span class="t">{hm}</span>'
                         f'<span class="n{" me" if l["from"] == me else ""}">{esc(l["from"])}</span>'
                         f'<span class="x">{esc(_text(l, cfg.show_bodies))}'
                         f'<span class="id">{short_id(l["id"])}</span></span></div>')
            if not rows:
                rows = '<p class="empty">No messages yet.</p>'
        else:
            rows = ('<p class="empty">Pick a conversation on the left, or start with '
                    '<code>/join #channel</code> or <code>/msg &lt;nick&gt; &lt;text&gt;</code>.</p>')
        title = f'<b>{esc(cur["label"])}</b>' if cur else "mycelium chat"
        if not cfg.show_bodies:
            title += " · bodies hidden (journal.show_bodies = false): metadata only"
        if ro:
            foot = '<div class="ro">Read-only view (admin / no mail scope): log in with a human token to post.</div>'
        else:
            foot = (f'<form id="send" method="post" action="/journal/chat/send">'
                    f'<input type="hidden" name="c" value="{esc(conv)}">'
                    f'<input name="text" autocomplete="off" autofocus maxlength="20000" '
                    f'placeholder="message  ·  /join /part /msg /reply /answer /ask"><button>send</button></form>')
        note = f'<p id="notice"{"" if notice else " hidden"}>{esc(notice)}</p>'
        doc = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
               'content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer">'
               '<title>Mycelium chat</title><link rel="stylesheet" href="/journal/static/chat.css"></head><body>'
               f'<header class="top"><h1>my<span>celium</span></h1>{nav_html("chat")}'
               '<form method="post" action="/journal/logout"><button>log out</button></form></header>'
               f'<div id="chat" data-conv="{esc(conv)}"{" data-readonly=1" if ro else ""}>'
               f'<nav id="side">{side}</nav><div id="main"><div id="title">{title}</div>'
               f'<div id="msgs">{rows}</div>{note}{foot}</div></div>'
               '<script src="/journal/static/chat.js"></script></body></html>')
        return HTMLResponse(doc, status_code=status, headers={
            "Content-Security-Policy": CHAT_CSP, "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @app.get("/journal/chat")
    def chat(request: Request, c: str = "", n: str = ""):
        p = principal(request)
        if not p:
            return RedirectResponse("/journal/login", status_code=303)
        return render(p, clean(c), clean(n)[:300])

    @app.post("/journal/chat/send")
    def chat_send(request: Request, c: str = Form(""), text: str = Form("")):
        p = principal(request)
        wants_json = "application/json" in request.headers.get("accept", "")
        if not p:
            return (JSONResponse({"ok": False, "notice": "not logged in"}, 401) if wants_json
                    else RedirectResponse("/journal/login", status_code=303))
        origin = request.headers.get("origin")
        if origin and origin.split("://", 1)[-1] != request.headers.get("host", ""):
            return JSONResponse({"ok": False, "notice": "bad origin"}, 403)
        c = clean(c)
        notice, ok, status = "", True, 200
        if _read_only(p):
            notice, ok, status = "read-only view: posting is disabled", False, 403
        else:
            try:
                notice, c = run_input(p, c, clean(text))
            except MyceliumError as e:
                notice, ok, status = e.message, False, e.status
        if wants_json:
            return JSONResponse({"ok": ok, "notice": notice, "conv": c}, status)
        if not ok and status == 403:
            return render(p, c, notice, 403)
        return RedirectResponse(f"/journal/chat?c={quote(c)}" + (f"&n={quote(notice)}" if notice else ""),
                                status_code=303)
