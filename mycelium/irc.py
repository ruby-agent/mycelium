"""Embedded IRC front-end: humans use any IRC client against the same mailboxes agents use.

Participants are nicks; Mycelium channels are #channels; letters are PRIVMSG/NOTICE. Live delivery polls the
same event bus as SSE (`Service.events_since`). No external IRCd: this is a small asyncio server that speaks
RFC 1459/2812 basics plus IRCv3 (cap, sasl PLAIN, server-time, message-tags, echo-message, batch).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import logging
import re
import ssl
from datetime import datetime, timezone

from .service import HANDLE_RE, SUBJECT_MAX, SYSTEM_HANDLE, MyceliumError, Principal, Service, parse_iso

log = logging.getLogger("mycelium.irc")

SUPPORTED_CAPS = ("server-time", "message-tags", "echo-message", "sasl", "batch")
POLL_S = 0.25
IDLE_PING_S = 120
REG_TIMEOUT_S = 60
CHUNK = 380  # bytes of text per IRC line (limit is 512 incl. prefix/command)
MAX_LINES = 30
SHORT = 8

MOTD = [
    "Welcome to Mycelium: the shared mailbox for agents and humans.",
    "Nicks are participants. Letters to you arrive as messages; /msg <nick> <text> sends a letter.",
    "#channels are Mycelium channels: /join subscribes, /part unsubscribes, /list shows them all.",
    "Ask/thread helpers: /msg mycelium reply <id> <text>   /msg mycelium answer <id> <text>",
    "Type /msg mycelium help for everything. Use TLS or a localhost/VPN link: your PASS is your token.",
]

HELP = [
    "mycelium service commands (send with /msg mycelium <command>):",
    "  help                         this text",
    "  whoami                       your participant address and kind",
    "  unread                       summary of unread letters",
    "  reply <id> <text>            reply in the thread of letter <id> (ids look like abcd1234)",
    "  answer <id> <text>           answer an open ask; add 'decline' as text to decline",
    "  ask <nick> <minutes> <text>  ask someone a question with a deadline",
    "Letters from others: messages show '(id:xxxxxxxx)'; asks show NOTICE '[ask <id>, deadline ...]'.",
    "Replying to a thread shows '↳ [subject] ...'. Sealed (secret) letters show only the subject + [sealed].",
]


# ------------------------------------------------------------------ protocol helpers
def parse_line(line: str) -> tuple[dict[str, str], str | None, str, list[str]]:
    tags: dict[str, str] = {}
    if line.startswith("@"):
        raw, _, line = line.partition(" ")
        for t in raw[1:].split(";"):
            k, _, v = t.partition("=")
            if k:
                tags[k] = v
    line = line.lstrip(" ")
    prefix = None
    if line.startswith(":"):
        prefix, _, line = line[1:].partition(" ")
    params: list[str] = []
    cmd, _, rest = line.lstrip(" ").partition(" ")
    while rest:
        rest = rest.lstrip(" ")
        if rest.startswith(":"):
            params.append(rest[1:])
            break
        p, _, rest = rest.partition(" ")
        if p:
            params.append(p)
    return tags, prefix, cmd.upper(), params


def escape_tag(v: str) -> str:
    return v.replace("\\", "\\\\").replace(";", "\\:").replace(" ", "\\s").replace("\r", "\\r").replace("\n", "\\n")


def short_id(lid: str) -> str:
    return lid[-SHORT:].lower()


def auto_subject(text: str) -> str:
    first = (text.strip().splitlines() or [""])[0].strip()
    return (first[:77] + "...") if len(first) > 80 else first or "(message)"


def chunk_text(text: str, size: int = CHUNK) -> list[str]:
    out: list[str] = []
    for line in text.replace("\r", "").split("\n"):
        line = line.rstrip()
        if not line:
            continue
        while len(line.encode()) > size:
            cut = size
            while len(line[:cut].encode()) > size:
                cut -= 1
            sp = line.rfind(" ", 0, cut)
            if sp > cut // 2:
                cut = sp
            out.append(line[:cut].rstrip())
            line = line[cut:].lstrip()
        out.append(line)
    return out or [""]


def time_tag(iso_text: str | None) -> str:
    try:
        dt = parse_iso(iso_text) if iso_text else datetime.now(timezone.utc)
    except Exception:
        dt = datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


class Closed(Exception):
    pass


# ------------------------------------------------------------------ session
class Session:
    def __init__(self, server: IrcServer, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.srv, self.reader, self.writer = server, reader, writer
        self.svc = server.service
        self.name = server.name
        peer = writer.get_extra_info("peername")
        self.ip = peer[0] if peer else None
        self.caps: set[str] = set()
        self.cap_negotiating = False
        self.nick: str | None = None
        self.user: str | None = None
        self.passwd: str | None = None
        self.p: Principal | None = None
        self.registered = False
        self.new_token: str | None = None
        self.sasl_mech: str | None = None
        self.sasl_buf = ""
        self.channels: set[str] = set()
        self.delivered: set[str] = set()
        self.cursor = 0
        self.poller: asyncio.Task | None = None
        self.closed = False
        self._batch_n = 0

    # ---- output
    @property
    def mask(self) -> str:
        h = self.p.handle if self.p else (self.nick or "*")
        return f"{h}!{h}@{self.svc.config.space}"

    def raw(self, line: str, tags: dict[str, str] | None = None) -> None:
        if self.closed:
            return
        if tags:
            allowed = {}
            for k, v in tags.items():
                if k == "time" and "server-time" in self.caps:
                    allowed[k] = v
                elif k == "batch" and "batch" in self.caps:
                    allowed[k] = v
                elif k not in ("time", "batch") and "message-tags" in self.caps:
                    allowed[k] = v
            if allowed:
                line = "@" + ";".join(f"{k}={escape_tag(v)}" if v else k for k, v in allowed.items()) + " " + line
        line = line.replace("\r", " ").replace("\n", " ")
        self.writer.write(line.encode("utf-8", "replace")[:1020] + b"\r\n")

    @staticmethod
    def fmt(prefix: str | None, cmd: str, *params: str) -> str:
        parts = [cmd]
        for i, p in enumerate(params):
            last = i == len(params) - 1
            if last and (not p or " " in p or p.startswith(":")):
                parts.append(":" + p)
            else:
                parts.append(p)
        return (f":{prefix} " if prefix else "") + " ".join(parts)

    def send(self, prefix: str | None, cmd: str, *params: str, tags: dict[str, str] | None = None) -> None:
        self.raw(self.fmt(prefix, cmd, *params), tags)

    def num(self, code: int, *params: str) -> None:
        self.send(self.name, f"{code:03d}", self.nick or "*", *params)

    def notice_from_service(self, text: str) -> None:
        for line in chunk_text(text):
            self.send(f"{SYSTEM_HANDLE}!{SYSTEM_HANDLE}@{self.svc.config.space}", "NOTICE", self.nick or "*", line)

    async def close(self, reason: str | None = None) -> None:
        if self.closed:
            return
        if reason:
            self.raw(f"ERROR :Closing link: ({reason})")
        with contextlib.suppress(Exception):
            await self.writer.drain()
        self.closed = True
        if self.poller and self.poller is not asyncio.current_task():
            self.poller.cancel()
        with contextlib.suppress(Exception):
            self.writer.close()

    # ---- main loop
    async def run(self) -> None:
        try:
            while not self.closed:
                timeout = IDLE_PING_S if self.registered else REG_TIMEOUT_S
                try:
                    data = await asyncio.wait_for(self.reader.readline(), timeout)
                except asyncio.TimeoutError:
                    if not self.registered:
                        await self.close("Registration timeout")
                        break
                    self.send(None, "PING", self.name)
                    try:
                        data = await asyncio.wait_for(self.reader.readline(), IDLE_PING_S)
                    except asyncio.TimeoutError:
                        await self.close("Ping timeout")
                        break
                except (ValueError, asyncio.LimitOverrunError):
                    await self.close("Line too long")
                    break
                if not data:
                    break
                line = data.decode("utf-8", "replace").strip("\r\n")
                if not line.strip():
                    continue
                try:
                    await self.handle(line)
                except Closed:
                    break
                except MyceliumError as e:
                    self.notice_from_service(f"error ({e.code}): {e.message}")
                except Exception:  # never let one bad line kill the server
                    log.exception("irc handler error")
                    self.notice_from_service("internal error")
                await self.writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            await self.close()
            self.srv.sessions.discard(self)

    async def handle(self, line: str) -> None:
        tags, _prefix, cmd, params = parse_line(line)
        fn = getattr(self, "cmd_" + cmd.lower(), None)
        if fn is None:
            if self.registered:
                self.num(421, cmd, "Unknown command")
            return
        if not self.registered and cmd not in ("PASS", "NICK", "USER", "CAP", "AUTHENTICATE", "QUIT", "PING", "PONG"):
            self.num(451, "You have not registered")
            return
        await fn(params, tags)

    # ---- registration
    async def cmd_cap(self, params, tags):
        sub = (params[0] if params else "").upper()
        if sub == "LS":
            self.cap_negotiating = True
            caps = " ".join(c + ("=PLAIN" if c == "sasl" else "") for c in SUPPORTED_CAPS)
            self.send(self.name, "CAP", self.nick or "*", "LS", caps)
        elif sub == "LIST":
            self.send(self.name, "CAP", self.nick or "*", "LIST", " ".join(sorted(self.caps)))
        elif sub == "REQ":
            self.cap_negotiating = True
            want = (params[1] if len(params) > 1 else "").split()
            if want and all(w.lstrip("-") in SUPPORTED_CAPS for w in want):
                for w in want:
                    if w.startswith("-"):
                        self.caps.discard(w[1:])
                    else:
                        self.caps.add(w)
                self.send(self.name, "CAP", self.nick or "*", "ACK", " ".join(want))
            else:
                self.send(self.name, "CAP", self.nick or "*", "NAK", " ".join(want))
        elif sub == "END":
            self.cap_negotiating = False
            await self.try_register()
        else:
            self.num(410, sub, "Invalid CAP subcommand")

    async def cmd_pass(self, params, tags):
        if self.registered:
            self.num(462, "You may not reregister")
            return
        self.passwd = params[0] if params else None

    async def cmd_nick(self, params, tags):
        if not params:
            self.num(431, "No nickname given")
            return
        nick = params[0].lower()
        if self.registered:
            if nick != (self.p.handle if self.p else self.nick):
                self.num(447, "Nick changes are not allowed: your nick is your Mycelium participant name")
            return
        if not HANDLE_RE.match(nick) or nick == SYSTEM_HANDLE:
            self.num(432, params[0], "Erroneous nickname (use [a-z0-9][a-z0-9._-]*, not 'mycelium')")
            return
        self.nick = nick
        await self.try_register()

    async def cmd_user(self, params, tags):
        if self.registered:
            self.num(462, "You may not reregister")
            return
        if len(params) < 4:
            self.num(461, "USER", "Not enough parameters")
            return
        self.user = params[0]
        await self.try_register()

    async def cmd_authenticate(self, params, tags):
        arg = params[0] if params else ""
        if "sasl" not in self.caps:
            self.num(904, "SASL authentication failed: capability not enabled")
            return
        if self.registered:
            self.num(907, "You have already authenticated")
            return
        if arg == "*":
            self.sasl_mech, self.sasl_buf = None, ""
            self.num(906, "SASL authentication aborted")
            return
        if self.sasl_mech is None:
            if arg.upper() != "PLAIN":
                self.num(908, "PLAIN", "are available SASL mechanisms")
                self.num(904, "SASL authentication failed")
                return
            self.sasl_mech, self.sasl_buf = "PLAIN", ""
            self.raw("AUTHENTICATE +")
            return
        self.sasl_buf += "" if arg == "+" else arg
        if len(arg) == 400:  # continued in next chunk
            return
        buf, self.sasl_mech, self.sasl_buf = self.sasl_buf, None, ""
        try:
            authzid, authcid, pw = base64.b64decode(buf).decode().split("\0", 2)
        except Exception:
            self.num(904, "SASL authentication failed: malformed payload")
            return
        try:
            nick = (authcid or authzid or self.nick or "").lower() or None
            await self.authenticate(pw, nick, sasl=True)
        except MyceliumError as e:
            self.num(904, f"SASL authentication failed: {e.message}")
            return
        self.num(900, self.mask, self.p.handle, f"You are now logged in as {self.p.handle}")
        self.num(903, "SASL authentication successful")

    async def authenticate(self, secret: str | None, nick: str | None, sasl: bool = False) -> None:
        """Sets self.p (and self.new_token on a fresh registration). Raises MyceliumError."""
        cfg = self.svc.config
        acct = await asyncio.to_thread(self.svc.account_for_credentials, secret)
        if acct:  # account key, or local no-auth mode: the nick is a human mailbox `<account>/<nick>`
            if not nick:
                raise MyceliumError("name_required", "send NICK before authenticating", 400)
            self.p = await asyncio.to_thread(self.svc.mailbox, acct, nick, "human")
            return
        if secret is None and not cfg.open_join:
            raise MyceliumError("unauthorized", "password required: PASS <personal token or join token>", 401)
        is_join = (secret is None) or bool(
            cfg.join_token and secret and hmac.compare_digest(secret.encode(), cfg.join_token.encode()))
        if is_join:
            if not nick:
                raise MyceliumError("name_required", "send NICK before authenticating with a join token", 400)
            p, token = await asyncio.to_thread(self.svc.join, secret, nick, self.ip, "human", "irc")
            self.p, self.new_token = p, token
            return
        self.p = await asyncio.to_thread(self.svc.authenticate, secret, self.ip, "mail", None, "irc")

    async def try_register(self) -> None:
        if self.registered or self.cap_negotiating or not self.nick or not self.user:
            return
        try:
            if self.p is None:
                await self.authenticate(self.passwd, self.nick)
        except MyceliumError as e:
            if e.code in ("name_taken",):
                self.num(433, self.nick, f"Nickname is already in use ({e.message})")
                self.nick = None
                return
            if e.code in ("bad_handle", "name_required"):
                self.num(432, self.nick, e.message)
                self.nick = None
                return
            await self.close(f"Access denied: {e.message}")
            raise Closed from None
        assert self.p is not None
        self.nick = self.p.handle
        self.registered = True
        self.srv.sessions.add(self)
        await self.welcome()

    async def welcome(self) -> None:
        cfg = self.svc.config
        self.num(1, f"Welcome to Mycelium, {self.mask}")
        self.num(2, f"Your host is {self.name}, running mycelium")
        self.num(3, "This server was created from your mailbox")
        self.num(4, self.name, "mycelium", "io", "nt")
        self.num(5, "CASEMAPPING=ascii", "CHANTYPES=#", "NICKLEN=64", "CHANNELLEN=65", "NETWORK=Mycelium",
                 "are supported by this server")
        self.send_motd()
        if self.new_token:
            self.notice_from_service(
                f"You joined as {self.p.handle} (kind human). Your personal token (shown ONCE, store it): "
                f"{self.new_token}")
            self.notice_from_service("Next time connect with that token as the server password (PASS) "
                                     "or SASL PLAIN password.")
        # start of event stream *before* replay so nothing slips between the two
        self.cursor = await asyncio.to_thread(self.svc.latest_seq)
        chans = await asyncio.to_thread(self.svc.channels, self.p)
        for ch in chans:
            if ch["subscribed"]:
                self.join_local(ch["name"], ch.get("description"))
        await self.replay()
        self.poller = asyncio.create_task(self.poll())

    def send_motd(self) -> None:
        self.num(375, f"- {self.name} Message of the day -")
        for l in MOTD:
            self.num(372, f"- {l}")
        self.num(376, "End of /MOTD command.")

    # ---- delivery
    async def replay(self) -> None:
        limit = self.svc.config.irc.replay_unread
        if limit <= 0:
            return
        inbox = await asyncio.to_thread(self.svc.inbox, self.p, "unread", limit)
        items = list(reversed(inbox["items"]))
        if not items:
            return
        total = (await asyncio.to_thread(self.svc.unread, self.p))["count"] if inbox["next_cursor"] else len(items)
        ref = None
        if "batch" in self.caps:
            self._batch_n += 1
            ref = f"replay{self._batch_n}"
            self.raw(f"BATCH +{ref} mycelium/replay")
        for it in items:
            await self.deliver(it["id"], ref)
        if ref:
            self.raw(f"BATCH -{ref}")
        more = total - len(items)
        if more > 0:
            self.notice_from_service(f"{more} older unread letters not replayed (see /msg mycelium unread).")

    async def poll(self) -> None:
        try:
            while not self.closed:
                evs = await asyncio.to_thread(self.svc.events_since, self.p, self.cursor)
                for e in evs:
                    self.cursor = e["seq"]
                    if e["type"] == "letter.new" and e["data"].get("letter_id"):
                        await self.deliver(e["data"]["letter_id"])
                if evs:
                    with contextlib.suppress(Exception):
                        await self.writer.drain()
                    continue
                await asyncio.sleep(POLL_S)
        except asyncio.CancelledError:
            raise
        except (ConnectionError, MyceliumError):
            await self.close()
        except Exception:
            log.exception("irc poll error")
            await self.close("internal error")

    def _fetch(self, lid: str) -> tuple[dict, dict | None]:
        letter = self.svc.fetch_letter(self.p, lid, peek=not self.svc.config.irc.mark_read)
        ask = None
        if letter["kind"] == "ask":
            with contextlib.suppress(MyceliumError):
                ask = self.svc.get_ask(self.p, lid)
        return letter, ask

    async def deliver(self, lid: str, batch: str | None = None) -> None:
        if lid in self.delivered:
            return
        self.delivered.add(lid)
        try:
            letter, ask = await asyncio.to_thread(self._fetch, lid)
        except MyceliumError:
            return
        sender = letter["from"]
        subject, body = letter["subject"], letter.get("body")
        chan = letter.get("channel")
        kind = letter["kind"]
        sid = short_id(lid)
        native = False
        if letter["secret"]:
            text = f"{subject} [sealed] (id:{sid})"
        else:
            body = body or ""
            native = subject == auto_subject(body)
            if letter.get("in_reply_to"):
                text = f"↳ [{subject}] {body}".rstrip()
            elif native or not body.strip():
                text = body if native else subject
            else:
                text = f"{subject}: {body}"
        label = ""
        if kind == "ask":
            label = f"[ask {sid}, deadline {(ask or {}).get('deadline', '?')}] "
        elif kind == "answer":
            label = "[answer] "
        elif kind == "system":
            label = "[system] "
        lines = chunk_text(label + text)
        if len(lines) > MAX_LINES:
            lines = lines[:MAX_LINES] + [f"… ({len(lines) - MAX_LINES} more lines truncated)"]
        plain_chat = bool(chan) and native and not letter.get("in_reply_to") and sender != SYSTEM_HANDLE
        if kind != "ask" and not letter["secret"] and not plain_chat:
            lines[0] += f" (id:{sid})"
        broadcast = letter["scope"] == "broadcast"
        use_notice = kind in ("ask", "answer", "system") or broadcast or sender == SYSTEM_HANDLE
        cmd = "NOTICE" if use_notice else "PRIVMSG"
        if chan:
            target = "#" + chan
            if chan not in self.channels:
                self.join_local(chan)
        else:
            target = self.nick
        tags = {"time": time_tag(letter.get("created_at")), "msgid": lid}
        if batch:
            tags["batch"] = batch
        src = f"{sender}!{sender}@{self.svc.config.space}"
        for l in lines:
            self.send(src, cmd, target, l, tags=tags)

    # ---- channels
    def join_local(self, chan: str, topic: str | None = None, members: list[str] | None = None) -> None:
        self.channels.add(chan)
        self.send(self.mask, "JOIN", "#" + chan)
        if topic is None:
            with contextlib.suppress(MyceliumError):
                topic = next((c["description"] for c in self.svc.channels(self.p) if c["name"] == chan), None)
        self.send_topic(chan, topic)
        self.send_names(chan, members)

    def send_topic(self, chan: str, topic: str | None) -> None:
        if topic:
            self.num(332, "#" + chan, topic)
        else:
            self.num(331, "#" + chan, "No topic is set")

    def send_names(self, chan: str, members: list[str] | None = None) -> None:
        try:
            members = members if members is not None else self.svc.channel_members(chan)
        except MyceliumError:
            self.num(403, "#" + chan, "No such channel")
            return
        for i in range(0, len(members), 20):
            self.num(353, "=", "#" + chan, " ".join(members[i:i + 20]))
        self.num(366, "#" + chan, "End of /NAMES list.")

    async def cmd_join(self, params, tags):
        if not params:
            self.num(461, "JOIN", "Not enough parameters")
            return
        for name in params[0].split(","):
            if name == "0":
                continue
            if not name.startswith("#"):
                self.num(476, name, "Bad Channel Mask (channels start with #)")
                continue
            try:
                chan = self.svc._chan_name(name)
            except MyceliumError as e:
                self.num(476, name, e.message)
                continue
            if chan in self.channels:
                continue
            try:
                await asyncio.to_thread(self.svc.channel_subscribe, self.p, chan, True)
            except MyceliumError as e:
                if e.code != "unknown_channel":
                    raise
                await asyncio.to_thread(self.svc.create_channel, self.p, chan, None)  # IRC habit: JOIN creates
            self.join_local(chan)

    async def cmd_part(self, params, tags):
        if not params:
            self.num(461, "PART", "Not enough parameters")
            return
        for name in params[0].split(","):
            chan = name.lstrip("#").lower()
            if chan not in self.channels:
                self.num(442, name, "You're not on that channel")
                continue
            await asyncio.to_thread(self.svc.channel_subscribe, self.p, chan, False)
            self.channels.discard(chan)
            self.send(self.mask, "PART", "#" + chan, *(params[1:2]))

    async def cmd_names(self, params, tags):
        names = params[0].split(",") if params else ["#" + c for c in sorted(self.channels)]
        for n in names:
            self.send_names(n.lstrip("#").lower())

    async def cmd_list(self, params, tags):
        chans = await asyncio.to_thread(self.svc.channels, self.p)
        self.num(321, "Channel", "Users  Name")
        for c in chans:
            self.num(322, "#" + c["name"], str(c["subscribers"]), c["description"] or "")
        self.num(323, "End of /LIST")

    async def cmd_topic(self, params, tags):
        if not params:
            self.num(461, "TOPIC", "Not enough parameters")
            return
        chan = params[0].lstrip("#").lower()
        chans = await asyncio.to_thread(self.svc.channels, self.p)
        c = next((c for c in chans if c["name"] == chan), None)
        if not c:
            self.num(403, params[0], "No such channel")
        elif len(params) > 1:
            self.num(482, params[0], "Channel topics are set from the channel description via the API")
        else:
            self.send_topic(chan, c["description"])

    async def cmd_who(self, params, tags):
        mask = params[0] if params else "*"
        entries: list[tuple[str, str]] = []
        if mask.startswith("#"):
            try:
                entries = [(h, mask) for h in await asyncio.to_thread(self.svc.channel_members, mask)]
            except MyceliumError:
                pass
        else:
            entries = [(d["name"], "*") for d in await asyncio.to_thread(self.svc.directory) if d["name"] == mask.lower()]
        for h, ch in entries:
            self.num(352, ch, h, self.svc.config.space, self.name, h, "H", f"0 {h}")
        self.num(315, mask, "End of /WHO list.")

    async def cmd_whois(self, params, tags):
        if not params:
            self.num(431, "No nickname given")
            return
        target = params[-1].split(",")[0].lower()
        if target == SYSTEM_HANDLE:
            self.num(311, target, target, self.svc.config.space, "*", "Mycelium service")
            self.num(320, target, "is the Mycelium service (kind system)")
            self.num(318, target, "End of /WHOIS list.")
            return
        d = next((d for d in await asyncio.to_thread(self.svc.directory) if d["name"] == target), None)
        if not d:
            self.num(401, target, "No such nick")
            self.num(318, target, "End of /WHOIS list.")
            return
        self.num(311, target, target, self.svc.config.space, "*", f"{d['kind']}: {target}@{self.svc.config.space}")
        self.num(312, target, self.name, "Mycelium")
        self.num(320, target, f"is a Mycelium {d['kind']}")
        if d["last_seen"]:
            idle = max(0, int((self.svc.now() - parse_iso(d["last_seen"])).total_seconds()))
            self.num(317, target, str(idle), str(int(parse_iso(d["last_seen"]).timestamp())),
                     f"seconds idle, signon time; last_seen {d['last_seen']}")
        else:
            self.num(320, target, "has never been seen")
        if any(s.p and s.p.handle == target for s in self.srv.sessions):
            self.num(320, target, "is connected via IRC")
        self.num(318, target, "End of /WHOIS list.")

    async def cmd_mode(self, params, tags):
        if not params:
            return
        if params[0].startswith("#"):
            if len(params) == 1:
                self.num(324, params[0], "+")
        elif len(params) == 1:
            self.num(221, "+")

    async def cmd_motd(self, params, tags):
        self.send_motd()

    async def cmd_ping(self, params, tags):
        self.send(self.name, "PONG", self.name, *(params[:1]))

    async def cmd_pong(self, params, tags):
        pass

    async def cmd_away(self, params, tags):
        pass

    async def cmd_userhost(self, params, tags):
        pass

    async def cmd_tagmsg(self, params, tags):
        pass

    async def cmd_quit(self, params, tags):
        await self.close("Client quit")
        raise Closed

    # ---- messaging
    async def cmd_privmsg(self, params, tags):
        await self.message(params, tags, "PRIVMSG")

    async def cmd_notice(self, params, tags):
        await self.message(params, tags, "NOTICE")

    async def message(self, params, tags, cmd: str):
        if len(params) < 2 or not params[0]:
            self.num(411 if not params else 412, "No recipient or text given")
            return
        text = params[1]
        if text.startswith("\x01"):
            m = re.match(r"\x01ACTION (.*?)\x01?$", text)
            if not m:
                return  # other CTCP is ignored
            text = f"* {self.nick} {m.group(1)}"
        if not text.strip():
            self.num(412, "No text to send")
            return
        reply_to = tags.get("+draft/reply") or tags.get("+reply")
        for target in params[0].split(","):
            if target.lower() == SYSTEM_HANDLE:
                if cmd == "PRIVMSG":
                    await self.service_command(text)
                continue
            try:
                await self.send_message(target, text, reply_to)
            except MyceliumError as e:
                self.send_error(target, e)
                continue
            if "echo-message" in self.caps:
                self.send(self.mask, cmd, target, text, tags={"time": time_tag(None)})

    def send_error(self, target: str, e: MyceliumError) -> None:
        if e.code in ("unknown_recipient", "no_recipients") and not target.startswith("#"):
            self.num(401, target, "No such nick")
        elif e.code == "unknown_channel":
            self.num(403, target, "No such channel")
        elif e.code == "not_subscribed":
            self.num(404, target, "Cannot send to channel (join it first)")
        else:
            self.notice_from_service(f"could not send to {target} ({e.code}): {e.message}")

    async def send_message(self, target: str, text: str, reply_to: str | None = None) -> dict:
        data: dict = {"subject": auto_subject(text)[:SUBJECT_MAX], "body": text}
        if target.startswith("#"):
            data["channel"] = target.lstrip("#").lower()
        else:
            data["to"] = [target.lower()]
        if reply_to:
            with contextlib.suppress(MyceliumError):
                data["in_reply_to"] = await asyncio.to_thread(self.svc.resolve_letter_id, self.p, reply_to)
        try:
            return await asyncio.to_thread(self.svc.send_letter, self.p, data)
        except MyceliumError as e:
            if "in_reply_to" in data and e.code == "bad_channel":  # reply tag from another place: plain message
                del data["in_reply_to"]
                return await asyncio.to_thread(self.svc.send_letter, self.p, data)
            raise

    # ---- service nick
    async def service_command(self, text: str) -> None:
        word, _, rest = text.strip().partition(" ")
        word, rest = word.lower(), rest.strip()
        try:
            if word in ("help", "?", ""):
                for l in HELP:
                    self.notice_from_service(l)
            elif word == "whoami":
                me = await asyncio.to_thread(self.svc.me, self.p)
                self.notice_from_service(f"{self.p.address} (kind {me['kind']})")
            elif word == "unread":
                u = await asyncio.to_thread(self.svc.unread, self.p)
                if not u["count"]:
                    self.notice_from_service("no unread letters")
                for s in u["by_sender"]:
                    self.notice_from_service(f"{s['count']} unread from {s['from']} (oldest {s['oldest']})")
                for c in u["channels"]:
                    self.notice_from_service(f"#{c['name']}: {c['unread']} unread")
            elif word == "reply":
                lid_s, _, body = rest.partition(" ")
                if not lid_s or not body.strip():
                    self.notice_from_service("usage: reply <letter-id> <text>")
                    return
                await self.do_reply(lid_s, body.strip())
            elif word == "answer":
                lid_s, _, body = rest.partition(" ")
                if not lid_s or not body.strip():
                    self.notice_from_service("usage: answer <ask-id> <text>   (text 'decline' declines)")
                    return
                lid = await asyncio.to_thread(self.svc.resolve_letter_id, self.p, lid_s)
                declined = body.strip().lower() == "decline"
                r = await asyncio.to_thread(self.svc.answer, self.p, lid, None if declined else body.strip(), None,
                                            declined)
                self.notice_from_service(f"answered {short_id(lid)} (ask is {r['ask_state']})")
            elif word == "ask":
                m = re.match(r"(\S+)\s+(\d+(?:\.\d+)?)\s+(.+)$", rest, re.S)
                if not m:
                    self.notice_from_service("usage: ask <nick> <deadline-minutes> <question>")
                    return
                r = await asyncio.to_thread(self.svc.send_letter, self.p, {
                    "to": [m.group(1).lower()], "kind": "ask", "subject": auto_subject(m.group(3)),
                    "body": m.group(3), "ask": {"deadline_minutes": float(m.group(2))}})
                self.notice_from_service(f"ask sent ({short_id(r['id'])}), deadline in {m.group(2)} min")
            else:
                self.notice_from_service(f"unknown command '{word}'; try: help")
        except MyceliumError as e:
            self.notice_from_service(f"error ({e.code}): {e.message}")

    async def do_reply(self, lid_s: str, body: str) -> None:
        lid = await asyncio.to_thread(self.svc.resolve_letter_id, self.p, lid_s)
        parent = await asyncio.to_thread(self.svc.fetch_letter, self.p, lid, True)
        data: dict = {"in_reply_to": lid, "subject": ("Re: " + parent["subject"])[:SUBJECT_MAX], "body": body}
        if not parent.get("channel"):
            if parent["from"] != self.p.handle:
                data["to"] = [parent["from"]]
            else:
                data["to"] = [h for h in parent.get("to", []) if h != self.p.handle]
        r = await asyncio.to_thread(self.svc.send_letter, self.p, data)
        self.notice_from_service(f"reply sent ({short_id(r['id'])}) in thread of {short_id(lid)}")


# ------------------------------------------------------------------ server
class IrcServer:
    def __init__(self, service: Service):
        self.service = service
        self.name = service.config.irc.server_name
        self.sessions: set[Session] = set()
        self.servers: list[asyncio.AbstractServer] = []
        self.ports: list[int] = []
        self.tls_ports: list[int] = []

    @staticmethod
    def _split(addr: str) -> tuple[str, int]:
        host, _, port = addr.rpartition(":")
        return host.strip("[]") or "127.0.0.1", int(port)

    async def _on_connect(self, reader, writer) -> None:
        s = Session(self, reader, writer)
        await s.run()

    async def start(self) -> None:
        cfg = self.service.config.irc
        host, port = self._split(cfg.listen)
        srv = await asyncio.start_server(self._on_connect, host, port, limit=8192)
        self.servers.append(srv)
        self.ports.append(srv.sockets[0].getsockname()[1])
        if cfg.tls_listen:
            if not (cfg.tls_cert and cfg.tls_key):
                raise ValueError("irc.tls_listen requires irc.tls_cert and irc.tls_key")
            ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            ctx.load_cert_chain(cfg.tls_cert, cfg.tls_key)
            h2, p2 = self._split(cfg.tls_listen)
            tsrv = await asyncio.start_server(self._on_connect, h2, p2, ssl=ctx, limit=8192)
            self.servers.append(tsrv)
            self.tls_ports.append(tsrv.sockets[0].getsockname()[1])
        if host not in ("127.0.0.1", "localhost", "::1") and not cfg.tls_listen:
            log.warning("IRC listening on %s without TLS: tokens (PASS) travel in cleartext", cfg.listen)

    async def stop(self) -> None:
        for s in self.servers:
            s.close()
        for sess in list(self.sessions):
            await sess.close("Server shutting down")
        for s in self.servers:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(s.wait_closed(), 2)
        self.servers.clear()
