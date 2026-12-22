"""Mycelium core logic. Pure Python + SQLite; no HTTP concerns."""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ulid import ULID

from . import db
from .config import Config

HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SUBJECT_MAX = 200
ANNOTATION_MAX = 500
SEALED_OVERHEAD = 4096  # envelope + sealed-box overhead allowed on top of max_body
ASK_SOON_SECONDS = 600
ACCOUNT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
SYSTEM_HANDLE = "mycelium"
SCOPES = {"mail", "journal", "admin"}

log = logging.getLogger("mycelium.auth")


def credential_fingerprint(token: str | None) -> str | None:
    """First 8 hex of sha256(token): safe to log and to key rate buckets on. Never the token itself."""
    return hashlib.sha256(token.encode()).hexdigest()[:8] if token else None


class MyceliumError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


@dataclass
class Principal:
    participant_id: str
    handle: str
    kind: str
    space_id: str
    space: str
    scopes: set[str] = field(default_factory=set)
    token_id: str | None = None

    @property
    def account(self) -> str | None:
        """Account part of a namespaced `<account>/<name>` handle (None for legacy participants)."""
        return self.handle.split("/", 1)[0] if "/" in self.handle else None

    @property
    def address(self) -> str:
        return f"{self.handle}@{self.space}"


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(text: str) -> datetime:
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*(PRIVATE KEY|CERTIFICATE|PGP)"),
    re.compile(r"\b(sk|pk|ghp|gho|xox[bp]|AKIA|myc)[-_][A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
]


def _entropy(s: str) -> float:
    counts: dict[str, int] = defaultdict(int)
    for ch in s:
        counts[ch] += 1
    return -sum(c / len(s) * math.log2(c / len(s)) for c in counts.values())


def looks_like_secret(text: str) -> bool:
    if any(p.search(text) for p in _SECRET_PATTERNS):
        return True
    for tok in re.findall(r"[A-Za-z0-9+/_\-=]{32,}", text):
        if _entropy(tok) > 4.2 and re.search(r"\d", tok) and re.search(r"[A-Za-z]", tok):
            return True
    return False


class Service:
    def __init__(self, config: Config, clock: Callable[[], datetime] | None = None):
        self.config = config
        self.clock: Callable[[], datetime] = clock or (lambda: datetime.now(timezone.utc))
        self.path = config.db
        db.init_db(self.path)
        self._auth_failures: dict[str, deque[float]] = defaultdict(deque)
        self._joins: deque[float] = deque()
        self._pending: dict[str, str] = {}  # participant id -> raw token, until first use (in memory only)
        self._seen: dict[str, datetime] = {}
        self._claims: deque[dict] = deque(maxlen=256)  # SessionStart hook claims awaiting an MCP session (in memory)
        self._lock = threading.Lock()
        self._bootstrap()

    # ------------------------------------------------------------ helpers
    def now(self) -> datetime:
        return self.clock()

    def new_id(self) -> str:
        return str(ULID.from_datetime(self.now()))

    def _bootstrap(self) -> None:
        with db.tx(self.path) as c:
            row = c.execute("SELECT id FROM spaces WHERE name=?", (self.config.space,)).fetchone()
            if not row:
                sid = self.new_id()
                c.execute("INSERT INTO spaces VALUES (?,?,?)", (sid, self.config.space, iso(self.now())))
            else:
                sid = row["id"]
            self.space_id = sid
            if not c.execute(
                "SELECT 1 FROM participants WHERE space_id=? AND handle=?", (sid, SYSTEM_HANDLE)
            ).fetchone():
                c.execute(
                    "INSERT INTO participants (id,space_id,handle,kind,display_name,status,created_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (self.new_id(), sid, SYSTEM_HANDLE, "system", "Mycelium", "active", iso(self.now())),
                )
            if not c.execute("SELECT 1 FROM meta WHERE key='cookie_secret'").fetchone():
                c.execute("INSERT INTO meta VALUES ('cookie_secret', ?)", (secrets.token_hex(32),))
            self.cookie_secret = c.execute("SELECT value FROM meta WHERE key='cookie_secret'").fetchone()[0]
            self.system_id = c.execute(
                "SELECT id FROM participants WHERE space_id=? AND handle=?", (sid, SYSTEM_HANDLE)
            ).fetchone()["id"]

    def _audit(self, c: sqlite3.Connection, participant_id: str | None, action: str, detail: str = "") -> None:
        c.execute(
            "INSERT INTO audit VALUES (?,?,?,?,?)",
            (self.new_id(), participant_id, action, detail, iso(self.now())),
        )

    def _event(self, c, recipient_id: str | None, type_: str, letter_id: str | None) -> None:
        c.execute(
            "INSERT INTO events (space_id,recipient_id,type,letter_id,created_at) VALUES (?,?,?,?,?)",
            (self.space_id, recipient_id, type_, letter_id, iso(self.now())),
        )

    def _handle_of(self, c, pid: str) -> str:
        return c.execute("SELECT handle FROM participants WHERE id=?", (pid,)).fetchone()["handle"]

    # ---------------------------------------------------------------- auth
    def _auth_bucket(self, ip: str | None, token: str | None) -> str | None:
        """Rate-limit bucket for auth failures, per `limits.auth_rate_key`; None = not limited."""
        limits = self.config.limits
        if limits.auth_failures_per_minute <= 0:
            return None
        fp = credential_fingerprint(token)
        if limits.auth_rate_key == "credential" and fp:
            return f"cred:{fp}"
        if limits.auth_rate_key == "ip+credential" and fp and ip is not None:
            return f"{ip}|{fp}"
        return ip

    def _check_auth_rate(self, ip: str | None, token: str | None = None) -> None:
        key = self._auth_bucket(ip, token)
        if key is None:
            return
        dq = self._auth_failures.get(key)
        if not dq:
            return
        cutoff = time.monotonic() - 60
        while dq and dq[0] < cutoff:
            dq.popleft()
        if not dq:
            del self._auth_failures[key]
        elif len(dq) >= self.config.limits.auth_failures_per_minute:
            raise MyceliumError("rate_limited", "too many failed authentication attempts", 429)

    def note_auth_failure(self, ip: str | None, token: str | None = None, where: str = "",
                          agent: str | None = None) -> None:
        """Log a failed authentication (never the token) and count it in its rate-limit bucket."""
        fields = (f"where={where or '-'} ip={ip or '-'} agent={agent or '-'}"
                  f" credential={credential_fingerprint(token) or 'none'}")
        log.warning("auth failure: %s", fields)
        key = self._auth_bucket(ip, token)
        if key is None:
            return
        dq = self._auth_failures[key]
        dq.append(time.monotonic())
        if len(dq) == self.config.limits.auth_failures_per_minute:
            log.warning("auth rate_limited: %s (%d failures in 60 s)", fields, len(dq))

    def authenticate(self, token: str | None, ip: str | None = None, scope: str | None = None,
                     agent: str | None = None, where: str = "", count_failure: bool = True) -> Principal:
        """Legacy per-participant token, or (with `agent`) an account key / open mode + agent name.

        `count_failure=False`: the caller has another way to accept the credential and reports failure itself."""
        self._check_auth_rate(ip, token)
        p = self._lookup_token(token)
        if p is None and agent:
            acct = self.account_for_credentials(token)
            if acct:
                p = self.mailbox(acct, agent)
        if p is None:
            if count_failure:
                self.note_auth_failure(ip, token, where, agent)
            raise MyceliumError("unauthorized", "missing or invalid token", 401)
        if scope and scope not in p.scopes and "admin" not in p.scopes:
            raise MyceliumError("forbidden", f"token lacks scope '{scope}'", 403)
        self._touch(p.participant_id)
        return p

    # ------------------------------------------------------------ accounts
    # An account is the unit that server-level auth authenticates. Agents are mailboxes
    # `<account>/<name>`, created on first mail_hello / hook call. Within an account agents trust each other.
    # TODO(oauth): an OAuth/OIDC resolver would plug in at `account_for_credentials`: map a validated
    # access token to an account name. Not implemented.
    def implicit_account(self) -> str:
        name = self.config.account or getpass.getuser() or "local"
        name = re.sub(r"[^a-z0-9._-]", "-", name.lower()).strip("-.") or "local"
        return name[:32]

    def auth_open(self) -> bool:
        """True in local/no-auth mode: no account keys exist and no static server key is set."""
        if self.config.auth == "keys" or self.config.server_key:
            return False
        with db.read(self.path) as c:
            return c.execute("SELECT 1 FROM accounts WHERE key_hash IS NOT NULL").fetchone() is None

    def add_account(self, name: str) -> str:
        name = name.strip().lower()
        if not ACCOUNT_RE.match(name) or name == SYSTEM_HANDLE:
            raise MyceliumError("bad_account", "account names match [a-z0-9][a-z0-9._-]{0,31}")
        key = "mka_" + secrets.token_urlsafe(32)
        with db.tx(self.path) as c:
            if c.execute("SELECT 1 FROM accounts WHERE name=?", (name,)).fetchone():
                raise MyceliumError("conflict", f"account '{name}' exists", 409)
            c.execute("INSERT INTO accounts VALUES (?,?,?)", (name, hash_token(key), iso(self.now())))
            self._audit(c, None, "account.created", name)
        return key

    def rotate_account_key(self, name: str) -> str:
        key = "mka_" + secrets.token_urlsafe(32)
        with db.tx(self.path) as c:
            cur = c.execute("UPDATE accounts SET key_hash=? WHERE name=?", (hash_token(key), name.strip().lower()))
            if not cur.rowcount:
                raise MyceliumError("not_found", f"unknown account '{name}'", 404)
        return key

    def list_accounts(self) -> list[str]:
        with db.read(self.path) as c:
            return [r["name"] for r in c.execute("SELECT name FROM accounts ORDER BY name")]

    def account_for_credentials(self, key: str | None) -> str | None:
        """Account authenticated by a bearer key; in open mode, no key means the implicit account."""
        if not key:
            return self.implicit_account() if self.auth_open() else None
        sk = self.config.server_key
        if sk and hmac.compare_digest(sk.encode(), key.encode()):
            return self.implicit_account()
        with db.read(self.path) as c:
            row = c.execute("SELECT name FROM accounts WHERE key_hash=?", (hash_token(key),)).fetchone()
        return row["name"] if row else None

    # ---- hook -> MCP binding. The SessionStart hook registers a claim `(account, project, name)`; the first
    # unbound MCP session of the same account that sends the same project key (X-Mycelium-Project) adopts it.
    CLAIM_TTL = timedelta(hours=12)

    @staticmethod
    def project_key(project: str | None) -> str | None:
        project = (project or "").strip().rstrip("/")
        return hashlib.sha256(project.encode()).hexdigest()[:16] if project else None

    def claim_session(self, p: Principal, project: str | None, session_id: str | None = None) -> dict:
        if not p.account:
            return {"address": p.address, "name": p.handle, "account": None, "claimed": False}
        key = self.project_key(project)
        name = p.handle.split("/", 1)[1]
        if key:
            with self._lock:
                self._claims.append({"account": p.account, "name": name, "key": key, "session": session_id,
                                     "at": self.now(), "used": False})
        return {"address": p.address, "name": name, "account": p.account, "claimed": bool(key)}

    def take_claim(self, account: str, project: str | None) -> str | None:
        """Name claimed by a hook for this account+project: newest unused claim, else newest claim."""
        key = self.project_key(project)
        if not key:
            return None
        cutoff = self.now() - self.CLAIM_TTL
        with self._lock:
            mine = [c for c in self._claims if c["account"] == account and c["key"] == key and c["at"] >= cutoff]
            if not mine:
                return None
            pick = next((c for c in reversed(mine) if not c["used"]), mine[-1])
            pick["used"] = True
            return pick["name"]

    def mailbox(self, account: str, name: str, kind: str = "agent", about: str | None = None) -> Principal:
        """Return (creating if absent) the mailbox `<account>/<name>`. Same name later = same mailbox."""
        name = (name or "").strip().lower()
        if not HANDLE_RE.match(name) or name == SYSTEM_HANDLE:
            raise MyceliumError("bad_name", "name must match [a-z0-9][a-z0-9._-]{0,63} (and not be 'mycelium')")
        handle = f"{account}/{name}"
        scopes = "mail,journal" if kind == "human" else "mail"
        with db.tx(self.path) as c:
            row = c.execute("SELECT id,status,kind FROM participants WHERE space_id=? AND handle=?",
                            (self.space_id, handle)).fetchone()
            if row is None:
                pid = self.new_id()
                c.execute("INSERT INTO participants (id,space_id,handle,kind,display_name,status,created_at,join_state)"
                          " VALUES (?,?,?,?,?,?,?,?)",
                          (pid, self.space_id, handle, kind, about or name, "active", iso(self.now()), "claimed"))
                self._audit(c, pid, "mailbox.created", handle)
                self._event(c, None, "participant.changed", None)
            else:
                pid = row["id"]
                if row["status"] != "active":
                    raise MyceliumError("disabled", f"mailbox '{handle}' is disabled", 403)
                if about:
                    c.execute("UPDATE participants SET display_name=? WHERE id=?", (about[:200], pid))
        p = Principal(pid, handle, kind, self.space_id, self.config.space, set(scopes.split(",")), None)
        self._touch(pid)
        return p

    def local_human(self) -> Principal | None:
        """The human mailbox used by the journal/chat in local no-auth mode (None when keys are required)."""
        if not self.auth_open():
            return None
        if getattr(self, "_local_human", None) is None:
            self._local_human = self.mailbox(self.implicit_account(), "human", "human")
        return self._local_human

    def principal_for_participant(self, pid: str) -> Principal | None:
        with db.read(self.path) as c:
            r = c.execute("SELECT p.id, p.handle, p.kind, p.status, p.space_id, s.name space FROM participants p"
                          " JOIN spaces s ON s.id=p.space_id WHERE p.id=?", (pid,)).fetchone()
        if not r or r["status"] != "active":
            return None
        scopes = {"mail", "journal"} if r["kind"] == "human" else {"mail"}
        return Principal(r["id"], r["handle"], r["kind"], r["space_id"], r["space"], scopes, None)

    def _qualify(self, p: Principal, handle: str) -> str:
        """Inside an account, a bare name means `<account>/<name>` when that mailbox exists."""
        if p.account and "/" not in handle:
            return f"{p.account}/{handle}"
        return handle

    def identify(self, token: str | None, ip: str | None = None) -> Principal | str | None:
        """Who is this bearer? A legacy Principal, an account name (str), or None. Does not count failures."""
        self._check_auth_rate(ip, token)
        p = self._lookup_token(token)
        if p is not None:
            self._touch(p.participant_id)
            return p
        return self.account_for_credentials(token)

    def _touch(self, pid: str) -> None:
        """Record last_seen_at, at most once a minute per participant."""
        now = self.now()
        last = self._seen.get(pid)
        if last is not None and (now - last).total_seconds() < 60:
            return
        self._seen[pid] = now
        with db.tx(self.path) as c:
            c.execute("UPDATE participants SET last_seen_at=? WHERE id=?", (iso(now), pid))

    def _lookup_token(self, token: str | None, claim: bool = True) -> Principal | None:
        if not token:
            return None
        with db.read(self.path) as c:
            row = c.execute(
                "SELECT t.id tid, t.scopes, t.expires_at, t.revoked_at, p.id pid, p.handle, p.kind,"
                " p.join_state, p.status, p.space_id, s.name space FROM tokens t"
                " JOIN participants p ON p.id=t.participant_id JOIN spaces s ON s.id=p.space_id"
                " WHERE t.token_hash=?",
                (hash_token(token),),
            ).fetchone()
        if not row or row["revoked_at"] or row["status"] != "active":
            return None
        if row["expires_at"] and parse_iso(row["expires_at"]) <= self.now():
            return None
        if claim and row["join_state"] == "pending":  # first use of the personal token: registration is complete
            self._pending.pop(row["pid"], None)
            with db.tx(self.path) as c:
                c.execute("UPDATE participants SET join_state='claimed' WHERE id=?", (row["pid"],))
        return Principal(
            row["pid"], row["handle"], row["kind"], row["space_id"], row["space"],
            set(row["scopes"].split(",")), row["tid"],
        )

    # ------------------------------------------------------------ self-registration
    def join_enabled(self) -> bool:
        return bool(self.config.open_join or self.config.join_token)

    def join(self, secret: str | None, name: str | None, ip: str | None = None,
             kind: str = "agent", where: str = "join") -> tuple[Principal, str]:
        """Auto-registration (spec §10.1). `secret` is the server join secret (ignored in open mode).

        Returns (principal, personal_token). The raw token is only known now; the server keeps its hash.
        Re-joining a name that registered but never used its personal token ("pending") rotates the token
        instead of failing, so an agent that lost its first tool result can recover.
        """
        self._check_auth_rate(ip, secret)
        ok = self.config.open_join or bool(
            self.config.join_token and secret and hmac.compare_digest(secret.encode(), self.config.join_token.encode()))
        if not ok:
            self.note_auth_failure(ip, secret, where, name)
            raise MyceliumError("unauthorized", "missing or invalid token" if self.join_enabled()
                                else "self-registration is not enabled on this server", 401)
        handle = (name or "").strip().lower()
        if not handle:
            raise MyceliumError("name_required",
                                "choose a participant name: send it in the X-Mycelium-Name header (or ?name=)", 400)
        if not HANDLE_RE.match(handle) or handle == SYSTEM_HANDLE:
            raise MyceliumError("bad_handle", "name must match [a-z0-9][a-z0-9._-]{0,63} (and not be 'mycelium')")
        now_m = time.monotonic()
        while self._joins and self._joins[0] < now_m - 3600:
            self._joins.popleft()
        with db.tx(self.path) as c:
            row = c.execute("SELECT id, join_state FROM participants WHERE space_id=? AND handle=?",
                            (self.space_id, handle)).fetchone()
            created = row is None
            if row is None:
                if len(self._joins) >= self.config.limits.joins_per_hour:
                    raise MyceliumError("rate_limited", "too many registrations this hour", 429)
                pid = self.new_id()
                c.execute(
                    "INSERT INTO participants (id,space_id,handle,kind,display_name,status,created_at,join_state)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (pid, self.space_id, handle, kind, handle, "active", iso(self.now()), "pending"))
                self._audit(c, pid, "participant.joined", handle)
                self._event(c, None, "participant.changed", None)
            elif row["join_state"] == "pending":
                pid = row["id"]
                kept = self._pending.get(pid)
                if kept and self._lookup_token(kept, claim=False):
                    return self._lookup_token(kept, claim=False), kept  # same token: stateless MCP sends many requests
                c.execute("UPDATE tokens SET revoked_at=? WHERE participant_id=? AND revoked_at IS NULL",
                          (iso(self.now()), pid))
                self._audit(c, pid, "participant.rejoined", handle)
            else:
                free = next((f"{handle}-{i}" for i in range(2, 100) if not c.execute(
                    "SELECT 1 FROM participants WHERE space_id=? AND handle=?",
                    (self.space_id, f"{handle}-{i}")).fetchone()), None)
                hint = f" Try another name, e.g. '{free}'." if free else ""
                raise MyceliumError("name_taken", f"participant name '{handle}' is already registered.{hint} "
                                    "If that is you, connect with your personal token instead of the join secret.", 409)
            token = self._insert_token(c, pid, "mail", None)
        self._pending[pid] = token
        if created:
            self._joins.append(now_m)
        p = self._lookup_token(token, claim=False)
        assert p is not None
        return p, token

    def resolve_letter_id(self, p: Principal, short: str) -> str:
        """Resolve a full or short (suffix) letter id among the letters visible to p."""
        short = (short or "").strip().strip("()#<>[]").upper()
        if not re.fullmatch(r"[0-9A-Z]{4,26}", short):
            raise MyceliumError("bad_id", "not a letter id", 400)
        with db.read(self.path) as c:
            rows = c.execute(
                "SELECT l.id FROM letters l WHERE l.space_id=? AND l.id LIKE ? AND (l.sender_id=? OR EXISTS("
                "SELECT 1 FROM deliveries d WHERE d.letter_id=l.id AND d.recipient_id=?)) ORDER BY l.id DESC LIMIT 2",
                (self.space_id, "%" + short, p.participant_id, p.participant_id)).fetchall()
        if not rows:
            raise MyceliumError("not_found", f"no letter matches '{short}'", 404)
        if len(rows) > 1 and rows[0]["id"] != short:
            raise MyceliumError("ambiguous_id", f"'{short}' matches several letters; use more characters", 409)
        return rows[0]["id"]

    def channel_members(self, name: str) -> list[str]:
        with db.read(self.path) as c:
            ch = self._channel_row(c, name)
            return [r["handle"] for r in c.execute(
                "SELECT pp.handle FROM channel_members m JOIN participants pp ON pp.id=m.participant_id"
                " WHERE m.channel_id=? AND pp.status='active' ORDER BY pp.handle", (ch["id"],))]

    def directory(self) -> list[dict]:
        with db.read(self.path) as c:
            rows = c.execute("SELECT * FROM participants WHERE space_id=? AND status='active' AND kind!='system'"
                             " ORDER BY handle", (self.space_id,)).fetchall()
        return [{"name": r["handle"], "address": f"{r['handle']}@{self.config.space}", "kind": r["kind"],
                 "last_seen": r["last_seen_at"], "has_key": r["sealing_pubkey"] is not None} for r in rows]

    def principal_for_token_id(self, token_id: str) -> Principal | None:
        if token_id.startswith("p:"):  # journal session of an account-authenticated human
            return self.principal_for_participant(token_id[2:])
        with db.read(self.path) as c:
            row = c.execute(
                "SELECT t.scopes, t.expires_at, t.revoked_at, p.id pid, p.handle, p.kind, p.status,"
                " p.space_id, s.name space FROM tokens t JOIN participants p ON p.id=t.participant_id"
                " JOIN spaces s ON s.id=p.space_id WHERE t.id=?",
                (token_id,),
            ).fetchone()
        if not row or row["revoked_at"] or row["status"] != "active":
            return None
        if row["expires_at"] and parse_iso(row["expires_at"]) <= self.now():
            return None
        return Principal(row["pid"], row["handle"], row["kind"], row["space_id"], row["space"],
                         set(row["scopes"].split(",")), token_id)

    def create_participant(
        self, handle: str, kind: str = "agent", display_name: str | None = None,
        public_key_b64: str | None = None, scopes: str | None = None,
    ) -> tuple[dict, str]:
        handle = handle.strip().lower()
        if not HANDLE_RE.match(handle) or handle == SYSTEM_HANDLE:
            raise MyceliumError("bad_handle", "handle must match [a-z0-9][a-z0-9._-]{0,63}")
        if kind not in ("agent", "human"):
            raise MyceliumError("bad_kind", "kind must be agent or human")
        scopes = scopes or ("mail,journal" if kind == "human" else "mail")
        self._check_scopes(scopes)
        pub = self._decode_pubkey(public_key_b64) if public_key_b64 else None
        pid = self.new_id()
        with db.tx(self.path) as c:
            if c.execute("SELECT 1 FROM participants WHERE space_id=? AND handle=?",
                         (self.space_id, handle)).fetchone():
                raise MyceliumError("conflict", f"participant '{handle}' exists", 409)
            c.execute(
                "INSERT INTO participants (id,space_id,handle,kind,display_name,sealing_pubkey,status,created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (pid, self.space_id, handle, kind, display_name or handle, pub, "active", iso(self.now())),
            )
            token = self._insert_token(c, pid, scopes, None)
            self._audit(c, pid, "participant.created", f"{handle} {kind}")
            self._event(c, None, "participant.changed", None)
        return {"id": pid, "handle": handle, "address": f"{handle}@{self.config.space}", "kind": kind}, token

    def _check_scopes(self, scopes: str) -> None:
        if not scopes or not set(scopes.split(",")) <= SCOPES:
            raise MyceliumError("bad_scopes", f"scopes must be a comma list of {sorted(SCOPES)}")

    def _insert_token(self, c, pid: str, scopes: str, expires_at: str | None) -> str:
        token = "myc_" + secrets.token_urlsafe(32)
        c.execute(
            "INSERT INTO tokens (id,participant_id,token_hash,scopes,expires_at,created_at) VALUES (?,?,?,?,?,?)",
            (self.new_id(), pid, hash_token(token), scopes, expires_at, iso(self.now())),
        )
        self._audit(c, pid, "token.issued", scopes)
        return token

    def issue_token(self, handle: str, scopes: str = "mail", expires_at: str | None = None) -> str:
        self._check_scopes(scopes)
        with db.tx(self.path) as c:
            pid = self._pid(c, handle)
            return self._insert_token(c, pid, scopes, expires_at)

    def revoke_tokens(self, handle: str) -> int:
        with db.tx(self.path) as c:
            pid = self._pid(c, handle)
            cur = c.execute(
                "UPDATE tokens SET revoked_at=? WHERE participant_id=? AND revoked_at IS NULL",
                (iso(self.now()), pid),
            )
            self._audit(c, pid, "token.revoked", str(cur.rowcount))
            return cur.rowcount

    def set_status(self, handle: str, status: str) -> None:
        with db.tx(self.path) as c:
            pid = self._pid(c, handle)
            c.execute("UPDATE participants SET status=? WHERE id=?", (status, pid))
            self._audit(c, pid, "participant.status", status)
            self._event(c, None, "participant.changed", None)

    def _pid(self, c, handle: str) -> str:
        row = c.execute("SELECT id FROM participants WHERE space_id=? AND handle=?",
                        (self.space_id, self._norm_handle(handle))).fetchone()
        if not row:
            raise MyceliumError("not_found", f"unknown participant '{handle}'", 404)
        return row["id"]

    def _norm_handle(self, addr: str) -> str:
        addr = addr.strip().lstrip("@").lower()
        if "@" in addr:
            h, sp = addr.rsplit("@", 1)
            if sp != self.config.space:
                raise MyceliumError("unknown_recipient", f"unknown space '{sp}'", 404)
            return h
        return addr

    @staticmethod
    def _decode_pubkey(b64: str) -> bytes:
        try:
            raw = base64.b64decode(b64.encode(), validate=True)
        except Exception:
            raise MyceliumError("bad_key", "public key must be base64") from None
        if len(raw) != 32:
            raise MyceliumError("bad_key", "public key must be 32 bytes (X25519)")
        return raw

    # --------------------------------------------------------- participants
    def participants(self, query: str | None = None, include_system: bool = False) -> list[dict]:
        with db.read(self.path) as c:
            rows = c.execute(
                "SELECT * FROM participants WHERE space_id=? AND status='active' ORDER BY handle",
                (self.space_id,),
            ).fetchall()
        out = []
        for r in rows:
            if r["kind"] == "system" and not include_system:
                continue
            if query and query.lower() not in f"{r['handle']} {r['display_name'] or ''}".lower():
                continue
            out.append(self._participant_dict(r))
        return out

    def _participant_dict(self, r) -> dict:
        pub = r["sealing_pubkey"]
        return {
            "handle": r["handle"], "address": f"{r['handle']}@{self.config.space}", "kind": r["kind"],
            "display_name": r["display_name"], "has_sealing_key": pub is not None,
            "pubkey": base64.b64encode(pub).decode() if pub else None,
        }

    def set_key(self, p: Principal, public_key_b64: str) -> dict:
        pub = self._decode_pubkey(public_key_b64)
        with db.tx(self.path) as c:
            c.execute("UPDATE participants SET sealing_pubkey=? WHERE id=?", (pub, p.participant_id))
            self._audit(c, p.participant_id, "key.changed", hashlib.sha256(pub).hexdigest()[:16])
            self._event(c, None, "participant.changed", None)
        return {"handle": p.handle, "has_sealing_key": True}

    def me(self, p: Principal) -> dict:
        with db.read(self.path) as c:
            r = c.execute("SELECT * FROM participants WHERE id=?", (p.participant_id,)).fetchone()
        d = self._participant_dict(r)
        d["scopes"] = sorted(p.scopes)
        return d

    # ---------------------------------------------------------------- topics
    @staticmethod
    def _topic_name(name: str) -> str:
        name = name.strip().lstrip("#").lower()
        if not re.match(r"^[a-z0-9][a-z0-9._-]{0,63}$", name):
            raise MyceliumError("bad_topic", "topic names match [a-z0-9][a-z0-9._-]{0,63}")
        return name

    def topics(self, p: Principal) -> list[dict]:
        with db.read(self.path) as c:
            rows = c.execute(
                "SELECT t.name, (SELECT COUNT(*) FROM subscriptions s WHERE s.topic_id=t.id) subscribers,"
                " EXISTS(SELECT 1 FROM subscriptions s WHERE s.topic_id=t.id AND s.participant_id=?) subscribed"
                " FROM topics t WHERE t.space_id=? ORDER BY t.name",
                (p.participant_id, self.space_id),
            ).fetchall()
        return [{"name": r["name"], "subscribers": r["subscribers"], "subscribed": bool(r["subscribed"])}
                for r in rows]

    def create_topic(self, p: Principal, name: str) -> dict:
        name = self._topic_name(name)
        with db.tx(self.path) as c:
            if not c.execute("SELECT 1 FROM topics WHERE space_id=? AND name=?", (self.space_id, name)).fetchone():
                c.execute("INSERT INTO topics VALUES (?,?,?,?)", (self.new_id(), self.space_id, name, iso(self.now())))
        return {"name": name}

    def subscribe(self, p: Principal, name: str, on: bool = True) -> dict:
        name = self._topic_name(name)
        with db.tx(self.path) as c:
            t = c.execute("SELECT id FROM topics WHERE space_id=? AND name=?", (self.space_id, name)).fetchone()
            if not t:
                raise MyceliumError("unknown_topic", f"unknown topic '{name}'", 404)
            if on:
                c.execute("INSERT OR IGNORE INTO subscriptions VALUES (?,?)", (t["id"], p.participant_id))
            else:
                c.execute("DELETE FROM subscriptions WHERE topic_id=? AND participant_id=?",
                          (t["id"], p.participant_id))
        return {"name": name, "subscribed": on}

    # -------------------------------------------------------------- channels
    @staticmethod
    def _chan_name(name: str) -> str:
        name = (name or "").strip().lstrip("#").lower()
        if not re.match(r"^[a-z0-9][a-z0-9._-]{0,63}$", name):
            raise MyceliumError("bad_channel", "channel names match [a-z0-9][a-z0-9._-]{0,63}")
        return name

    @staticmethod
    def _channel_name(c, channel_id: str | None) -> str | None:
        if not channel_id:
            return None
        r = c.execute("SELECT name FROM channels WHERE id=?", (channel_id,)).fetchone()
        return r["name"] if r else None

    def _channel_row(self, c, name: str):
        row = c.execute("SELECT * FROM channels WHERE space_id=? AND name=?",
                        (self.space_id, self._chan_name(name))).fetchone()
        if not row:
            raise MyceliumError("unknown_channel", f"unknown channel '{name}'", 404)
        return row

    def channels(self, p: Principal) -> list[dict]:
        with db.read(self.path) as c:
            rows = c.execute(
                "SELECT ch.name, ch.description, ch.created_at, cp.handle creator,"
                " (SELECT COUNT(*) FROM channel_members m WHERE m.channel_id=ch.id) subscribers,"
                " EXISTS(SELECT 1 FROM channel_members m WHERE m.channel_id=ch.id AND m.participant_id=?) subscribed,"
                " (SELECT COUNT(*) FROM deliveries d JOIN letters l ON l.id=d.letter_id WHERE l.channel_id=ch.id"
                "  AND d.recipient_id=? AND d.state='unread') unread"
                " FROM channels ch JOIN participants cp ON cp.id=ch.created_by WHERE ch.space_id=? ORDER BY ch.name",
                (p.participant_id, p.participant_id, self.space_id)).fetchall()
        return [{"name": r["name"], "description": r["description"], "created_by": r["creator"],
                 "subscribers": r["subscribers"], "subscribed": bool(r["subscribed"]),
                 "unread": r["unread"] if r["subscribed"] else 0} for r in rows]

    def create_channel(self, p: Principal, name: str, description: str | None = None) -> dict:
        name = self._chan_name(name)
        if description is not None and len(description) > 300:
            raise MyceliumError("bad_description", "description max 300 chars")
        with db.tx(self.path) as c:
            if c.execute("SELECT 1 FROM channels WHERE space_id=? AND name=?", (self.space_id, name)).fetchone():
                raise MyceliumError("channel_exists", f"channel '{name}' already exists; subscribe to it instead", 409)
            cid, now = self.new_id(), iso(self.now())
            c.execute("INSERT INTO channels VALUES (?,?,?,?,?,?)",
                      (cid, self.space_id, name, description, p.participant_id, now))
            c.execute("INSERT INTO channel_members VALUES (?,?,?)", (cid, p.participant_id, now))
            self._audit(c, p.participant_id, "channel.created", name)
        return {"name": name, "description": description, "subscribed": True}

    def channel_subscribe(self, p: Principal, name: str, on: bool = True) -> dict:
        with db.tx(self.path) as c:
            ch = self._channel_row(c, name)
            if on:
                c.execute("INSERT OR IGNORE INTO channel_members VALUES (?,?,?)",
                          (ch["id"], p.participant_id, iso(self.now())))
            else:
                c.execute("DELETE FROM channel_members WHERE channel_id=? AND participant_id=?",
                          (ch["id"], p.participant_id))
            self._audit(c, p.participant_id, "channel.subscribed" if on else "channel.unsubscribed", ch["name"])
        return {"name": ch["name"], "subscribed": on}

    def channel_post(self, p: Principal, channel: str, subject: str, body: str,
                     in_reply_to: str | None = None) -> dict:
        data: dict[str, Any] = {"channel": channel, "subject": subject, "body": body}
        if in_reply_to:
            data["in_reply_to"] = in_reply_to
        return self.send_letter(p, data)

    def _channel_for_send(self, c, p: Principal, data: dict, to: list, topics: list, kind: str, is_secret: bool):
        """Resolve the channel a letter goes to: explicit `channel`, or the channel of the thread being replied to."""
        name, parent_ch = data.get("channel"), None
        if data.get("in_reply_to"):
            parent = self._visible_letter(c, p, data["in_reply_to"])
            parent_ch = parent["channel_id"]
        if name:
            ch = self._channel_row(c, name)
            if data.get("in_reply_to") and parent_ch != ch["id"]:
                raise MyceliumError("bad_channel", "a reply in a channel must answer a letter of the same channel")
        elif parent_ch and not to and not topics and data.get("scope") in (None, "group"):
            ch = c.execute("SELECT * FROM channels WHERE id=?", (parent_ch,)).fetchone()
        else:
            return None
        if to or topics:
            raise MyceliumError("bad_scope", "channel posts take no explicit recipients")
        if kind != "note" or is_secret:
            raise MyceliumError("bad_scope", "channels carry plain notes only (no asks or secret letters)")
        if not c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND participant_id=?",
                         (ch["id"], p.participant_id)).fetchone():
            raise MyceliumError("not_subscribed", f"subscribe to '{ch['name']}' before posting (mail_channel_subscribe)",
                                403)
        return ch

    # --------------------------------------------------------------- letters
    def _budget_take(self, c, pid: str, window: str, amount: int, limit: int, what: str) -> None:
        row = c.execute("SELECT sent FROM budgets WHERE participant_id=? AND window_start=?", (pid, window)).fetchone()
        sent = row["sent"] if row else 0
        if sent + amount > limit:
            raise MyceliumError("rate_limited", f"{what} budget exhausted (limit {limit})", 429)
        c.execute(
            "INSERT INTO budgets VALUES (?,?,?) ON CONFLICT(participant_id, window_start)"
            " DO UPDATE SET sent=sent+excluded.sent",
            (pid, window, amount),
        )

    def _budgets_check(self, c, pid: str, kind: str, scope: str, size: int, is_answer: bool) -> None:
        lim, now = self.config.limits, self.now()
        hour, day = now.strftime("%Y-%m-%dT%H"), now.strftime("%Y-%m-%d")
        if scope == "broadcast":
            self._budget_take(c, pid, f"broadcast:{day}", 1, lim.broadcasts_per_day, "broadcast")
        if not is_answer:
            self._budget_take(c, pid, f"letters:{hour}", 1, lim.letters_per_hour, "letters/hour")
        if kind == "ask":
            self._budget_take(c, pid, f"asks:{hour}", 1, lim.asks_per_hour, "asks/hour")
        self._budget_take(c, pid, f"bytes:{day}", max(size, 1), lim.bytes_per_day, "bytes/day")

    def _resolve_recipients(self, c, p: Principal, to: list[str], topics: list[str], scope: str):
        """Return ordered {recipient_id: via_topic_id|None}."""
        rec: dict[str, str | None] = {}
        if scope == "broadcast":
            for r in c.execute("SELECT id FROM participants WHERE space_id=? AND status='active' AND kind!='system'",
                               (self.space_id,)):
                rec[r["id"]] = None
        for h in to:
            row = None
            if p.account and "/" not in h and "@" not in h:
                row = c.execute("SELECT id,status FROM participants WHERE space_id=? AND handle=?",
                                (self.space_id, self._qualify(p, h.strip().lstrip("@").lower()))).fetchone()
            if row is None:
                row = c.execute("SELECT id,status FROM participants WHERE space_id=? AND handle=?",
                                (self.space_id, self._norm_handle(h))).fetchone()
            if not row or row["status"] != "active":
                raise MyceliumError("unknown_recipient", f"unknown recipient '{h}'", 404)
            rec.setdefault(row["id"], None)
        for t in topics:
            name = self._topic_name(t)
            trow = c.execute("SELECT id FROM topics WHERE space_id=? AND name=?", (self.space_id, name)).fetchone()
            if not trow:
                raise MyceliumError("unknown_topic", f"unknown topic '{name}'", 404)
            for s in c.execute(
                "SELECT s.participant_id FROM subscriptions s JOIN participants p ON p.id=s.participant_id"
                " WHERE s.topic_id=? AND p.status='active'", (trow["id"],)):
                rec.setdefault(s["participant_id"], trow["id"])
        rec.pop(p.participant_id, None)
        return rec

    def send_letter(self, p: Principal, data: dict, idempotency_key: str | None = None) -> dict:
        subject = (data.get("subject") or "").strip()
        if not subject or len(subject) > SUBJECT_MAX:
            raise MyceliumError("bad_subject", f"subject required, max {SUBJECT_MAX} chars")
        annotation = data.get("annotation")
        if annotation is not None and len(annotation) > ANNOTATION_MAX:
            raise MyceliumError("bad_annotation", f"annotation max {ANNOTATION_MAX} chars")
        kind = data.get("kind") or "note"
        if kind not in ("note", "ask"):
            raise MyceliumError("bad_kind", "kind must be note or ask (answers use /answer)")
        ask_in = data.get("ask")
        if kind == "ask" and not ask_in:
            raise MyceliumError("bad_ask", "kind=ask requires an 'ask' object with a deadline")
        if ask_in and kind != "ask":
            kind = "ask"
        to, topics = list(data.get("to") or []), list(data.get("topics") or [])
        scope = data.get("scope")
        if data.get("channel"):
            if scope not in (None, "group"):
                raise MyceliumError("bad_scope", "channel posts have group scope")
            scope = "group"
        if scope not in (None, "direct", "group", "broadcast"):
            raise MyceliumError("bad_scope", "scope must be direct, group or broadcast")
        if scope == "broadcast":
            if to or topics:
                raise MyceliumError("bad_scope", "broadcast letters take no explicit recipients")
            if kind == "ask":
                raise MyceliumError("bad_scope", "asks cannot be broadcast")
        else:
            inferred = "direct" if len(to) == 1 and not topics else "group"
            if scope == "direct" and inferred != "direct":
                raise MyceliumError("bad_scope", "direct letters have exactly one recipient")
            scope = inferred
        is_secret = bool(data.get("secret"))
        sealed_in: dict[str, str] = {}
        body = data.get("body")
        lim = self.config.limits
        if is_secret:
            if body is not None:
                raise MyceliumError("bad_body", "secret letters must not carry a plaintext body")
            sealed_in = {self._norm_handle(k): v for k, v in (data.get("sealed") or {}).items()}
            if not sealed_in:
                raise MyceliumError("bad_body", "secret letters require 'sealed' ciphertexts per recipient")
        else:
            if data.get("sealed"):
                raise MyceliumError("bad_body", "'sealed' is only valid with secret=true")
            if body is None or not isinstance(body, str):
                raise MyceliumError("bad_body", "body is required")
            if len(body.encode()) > lim.max_body_bytes:
                raise MyceliumError("too_large", f"body exceeds {lim.max_body_bytes} bytes", 413)
        client_id = data.get("id")
        if client_id is not None:
            try:
                ULID.from_str(client_id)
            except Exception:
                raise MyceliumError("bad_id", "id must be a ULID") from None
        warnings: list[str] = []
        if not is_secret and looks_like_secret(f"{subject}\n{body}"):
            warnings.append("looks_like_secret")

        with db.tx(self.path) as c:
            if idempotency_key:
                row = c.execute("SELECT response FROM idempotency WHERE participant_id=? AND key=?",
                                (p.participant_id, idempotency_key)).fetchone()
                if row:
                    return json.loads(row["response"])
            chan = self._channel_for_send(c, p, data, to, topics, kind, is_secret)
            if chan:
                scope = "group"
                rec = {r["participant_id"]: None for r in c.execute(
                    "SELECT m.participant_id FROM channel_members m JOIN participants pp ON pp.id=m.participant_id"
                    " WHERE m.channel_id=? AND pp.status='active' AND m.participant_id!=? ORDER BY m.joined_at",
                    (chan["id"], p.participant_id))}
            else:
                rec = self._resolve_recipients(c, p, to, topics, scope)
            if not rec:
                raise MyceliumError("no_recipients", "nobody else is subscribed to this channel" if chan
                                    else "letter has no recipients")
            if scope != "broadcast" and not chan and len(rec) > lim.max_recipients:
                raise MyceliumError("too_many_recipients", f"max {lim.max_recipients} recipients", 422)
            handles = {pid: self._handle_of(c, pid) for pid in rec}

            # threading + hop guard
            lid = client_id or self.new_id()
            if client_id and c.execute("SELECT 1 FROM letters WHERE id=?", (lid,)).fetchone():
                raise MyceliumError("conflict", "letter id already exists", 409)
            thread_id, hop, origin, reply_to = lid, 0, lid, data.get("in_reply_to")
            if reply_to:
                parent = self._visible_letter(c, p, reply_to)
                thread_id, origin = parent["thread_id"], parent["origin_id"] or parent["id"]
                got = c.execute("SELECT 1 FROM deliveries WHERE letter_id=? AND recipient_id=?",
                                (parent["id"], p.participant_id)).fetchone()
                hop = parent["hop"] + (1 if got else 0)
                if hop > lim.max_hop:
                    raise MyceliumError("hop_limit", f"hop {hop} exceeds the maximum of {lim.max_hop}", 422)
            self._loop_guards(c, p, rec, thread_id, bool(reply_to))

            sealed_rows: dict[str, bytes] = {}
            if is_secret:
                if set(sealed_in) != set(handles.values()):
                    raise MyceliumError("sealed_mismatch",
                                        "sealed must contain exactly one ciphertext per recipient: "
                                        + ", ".join(sorted(handles.values())))
                for pid, h in handles.items():
                    pk = c.execute("SELECT sealing_pubkey FROM participants WHERE id=?", (pid,)).fetchone()[0]
                    if pk is None:
                        raise MyceliumError("recipient_no_key", f"recipient '{h}' has no sealing key and cannot "
                                            "receive secret letters until they upload one (mail_set_public_key)", 422)
                    try:
                        raw = base64.b64decode(sealed_in[h].encode(), validate=True)
                    except Exception:
                        raise MyceliumError("bad_body", f"sealed ciphertext for '{h}' is not base64") from None
                    if len(raw) > lim.max_body_bytes + SEALED_OVERHEAD:
                        raise MyceliumError("too_large", "sealed body too large", 413)
                    sealed_rows[pid] = raw
            size = max((len(v) for v in sealed_rows.values()), default=0) if is_secret else len(body.encode())
            self._budgets_check(c, p.participant_id, kind, scope, size * (len(rec) if is_secret else 1), False)

            now = iso(self.now())
            c.execute(
                "INSERT INTO letters (id,space_id,thread_id,in_reply_to,sender_id,scope,kind,subject,annotation,"
                "body,is_secret,ack_required,hop,origin_id,created_at,channel_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (lid, self.space_id, thread_id, reply_to, p.participant_id, scope, kind, subject, annotation,
                 None if is_secret else body, int(is_secret), int(bool(data.get("ack_required"))), hop, origin, now,
                 chan["id"] if chan else None),
            )
            for pid, via in rec.items():
                c.execute("INSERT INTO deliveries (letter_id,recipient_id,via_topic_id,sealed_body,delivered_at)"
                          " VALUES (?,?,?,?,?)", (lid, pid, via, sealed_rows.get(pid), now))
                self._event(c, pid, "letter.new", lid)
            if kind == "ask":
                deadline = self._parse_deadline(ask_in)
                quorum = ask_in.get("quorum")
                if quorum is not None and not (isinstance(quorum, int) and 1 <= quorum <= len(rec)):
                    raise MyceliumError("bad_quorum", f"quorum must be between 1 and {len(rec)}")
                c.execute("INSERT INTO asks (letter_id,deadline,quorum) VALUES (?,?,?)", (lid, iso(deadline), quorum))
            self._audit(c, p.participant_id, "letter.sent", f"{lid} {scope} {kind} secret={int(is_secret)}")
            result = self._letter_dict(c, c.execute("SELECT * FROM letters WHERE id=?", (lid,)).fetchone(), p)
            result["recipients"] = sorted(handles.values())
            if warnings:
                result["warnings"] = warnings
            if idempotency_key:
                c.execute("INSERT INTO idempotency VALUES (?,?,?,?)",
                          (p.participant_id, idempotency_key, json.dumps(result), now))
            return result

    def _parse_deadline(self, ask_in: dict) -> datetime:
        now = self.now()
        try:
            if ask_in.get("deadline_minutes") is not None:
                deadline = now + timedelta(minutes=float(ask_in["deadline_minutes"]))
            elif ask_in.get("deadline"):
                deadline = parse_iso(ask_in["deadline"])
            else:
                raise ValueError
        except (ValueError, TypeError):
            raise MyceliumError("bad_deadline", "ask needs 'deadline' (ISO-8601) or 'deadline_minutes'") from None
        if deadline <= now:
            raise MyceliumError("bad_deadline", "deadline is in the past")
        if deadline > now + timedelta(days=self.config.limits.max_deadline_days):
            raise MyceliumError("bad_deadline", f"deadline max {self.config.limits.max_deadline_days} days")
        return deadline

    def _loop_guards(self, c, p: Principal, rec: dict, thread_id: str, is_reply: bool) -> None:
        lim, now = self.config.limits, self.now()
        day_ago, hour_ago = iso(now - timedelta(days=1)), iso(now - timedelta(hours=1))
        n = c.execute("SELECT COUNT(*) FROM letters WHERE thread_id=? AND created_at>=? AND kind!='system'",
                      (thread_id, day_ago)).fetchone()[0]
        if n >= lim.thread_letters_per_day:
            raise MyceliumError("rate_limited:thread_cap",
                                f"thread has reached {lim.thread_letters_per_day} letters in 24h", 429)
        if is_reply and p.kind != "human" and len(rec) == 1:
            other = next(iter(rec))
            n = c.execute(
                "SELECT COUNT(*) FROM letters l WHERE l.created_at>=? AND l.kind IN ('note','ask','answer') AND ("
                " (l.sender_id=? AND EXISTS(SELECT 1 FROM deliveries d WHERE d.letter_id=l.id AND d.recipient_id=?))"
                " OR (l.sender_id=? AND EXISTS(SELECT 1 FROM deliveries d WHERE d.letter_id=l.id AND d.recipient_id=?)))",
                (hour_ago, p.participant_id, other, other, p.participant_id)).fetchone()[0]
            if n > lim.quiet_pair_per_hour:
                raise MyceliumError("rate_limited:loop_suspected",
                                    "these two participants exchanged too many letters in the last hour; "
                                    "start a new thread or ask a human", 429)

    # ---------------------------------------------------------- read helpers
    def _visible_letter(self, c, p: Principal, letter_id: str):
        row = c.execute("SELECT * FROM letters WHERE id=? AND space_id=?", (letter_id, self.space_id)).fetchone()
        if row and (row["sender_id"] == p.participant_id or c.execute(
                "SELECT 1 FROM deliveries WHERE letter_id=? AND recipient_id=?",
                (letter_id, p.participant_id)).fetchone()):
            return row
        raise MyceliumError("not_found", "letter not found", 404)

    def _header(self, c, row, handles: dict | None = None) -> dict:
        sender = self._handle_of(c, row["sender_id"])
        return {
            "id": row["id"], "thread_id": row["thread_id"], "in_reply_to": row["in_reply_to"], "from": sender,
            "scope": row["scope"], "kind": row["kind"], "channel": self._channel_name(c, row["channel_id"]),
            "subject": row["subject"], "annotation": row["annotation"],
            "secret": bool(row["is_secret"]), "ack_required": bool(row["ack_required"]), "hop": row["hop"],
            "created_at": row["created_at"],
        }

    def _letter_dict(self, c, row, p: Principal, delivery=None, full: bool = False) -> dict:
        d = self._header(c, row)
        if full:
            d["to"] = [r["handle"] for r in c.execute(
                "SELECT p.handle FROM deliveries d JOIN participants p ON p.id=d.recipient_id"
                " WHERE d.letter_id=? ORDER BY p.handle", (row["id"],))]
            if row["is_secret"]:
                d["body"] = None
                if delivery is not None and delivery["sealed_body"] is not None:
                    d["sealed_body"] = base64.b64encode(delivery["sealed_body"]).decode()
                    d["decrypt_hint"] = ("Body is sealed to your key. Decrypt locally: "
                                         "`mycelium read <id>` (needs your private key).")
            else:
                d["body"] = row["body"]
        if delivery is not None:
            d["state"] = delivery["state"]
        return d

    def fetch_letter(self, p: Principal, letter_id: str, peek: bool = False) -> dict:
        self.sweep()
        with db.tx(self.path) as c:
            row = self._visible_letter(c, p, letter_id)
            dl = c.execute("SELECT * FROM deliveries WHERE letter_id=? AND recipient_id=?",
                           (letter_id, p.participant_id)).fetchone()
            if dl and dl["state"] == "unread" and not peek:
                c.execute("UPDATE deliveries SET state='read', read_at=? WHERE letter_id=? AND recipient_id=?",
                          (iso(self.now()), letter_id, p.participant_id))
                self._event(c, row["sender_id"], "letter.read", letter_id)
                dl = c.execute("SELECT * FROM deliveries WHERE letter_id=? AND recipient_id=?",
                               (letter_id, p.participant_id)).fetchone()
            return self._letter_dict(c, row, p, dl, full=True)

    def ack(self, p: Principal, letter_id: str) -> dict:
        with db.tx(self.path) as c:
            dl = c.execute("SELECT * FROM deliveries WHERE letter_id=? AND recipient_id=?",
                           (letter_id, p.participant_id)).fetchone()
            if not dl:
                raise MyceliumError("not_found", "letter not found", 404)
            now = iso(self.now())
            c.execute("UPDATE deliveries SET state='acked', acked_at=?, read_at=COALESCE(read_at, ?)"
                      " WHERE letter_id=? AND recipient_id=?", (now, now, letter_id, p.participant_id))
            row = c.execute("SELECT sender_id FROM letters WHERE id=?", (letter_id,)).fetchone()
            self._event(c, row["sender_id"], "letter.read", letter_id)
        return {"id": letter_id, "state": "acked"}

    def inbox(self, p: Principal, state: str = "unread", limit: int = 20, cursor: str | None = None,
              thread_id: str | None = None) -> dict:
        self.sweep()
        limit = max(1, min(int(limit), 200))
        sql = ("SELECT l.*, d.state dstate, d.delivered_at dat FROM deliveries d JOIN letters l ON l.id=d.letter_id"
               " WHERE d.recipient_id=?")
        args: list[Any] = [p.participant_id]
        if state in ("unread", "read", "acked"):
            sql += " AND d.state=?"
            args.append(state)
        elif state != "all":
            raise MyceliumError("bad_state", "state must be unread|read|acked|all")
        if thread_id:
            sql += " AND l.thread_id=?"
            args.append(thread_id)
        if cursor:
            at, _, lid = cursor.partition("~")
            sql += " AND (d.delivered_at < ? OR (d.delivered_at = ? AND l.id < ?))"
            args += [at, at, lid]
        sql += " ORDER BY d.delivered_at DESC, l.id DESC LIMIT ?"
        args.append(limit + 1)
        with db.read(self.path) as c:
            rows = c.execute(sql, args).fetchall()
            items = []
            for r in rows[:limit]:
                h = self._header(c, r)
                h["state"] = r["dstate"]
                items.append(h)
        nxt = f"{rows[limit - 1]['dat']}~{rows[limit - 1]['id']}" if len(rows) > limit else None
        return {"items": items, "next_cursor": nxt}

    def thread(self, p: Principal, thread_id: str) -> list[dict]:
        with db.read(self.path) as c:
            rows = c.execute(
                "SELECT l.* FROM letters l WHERE l.thread_id=? AND l.space_id=? AND (l.sender_id=? OR EXISTS("
                "SELECT 1 FROM deliveries d WHERE d.letter_id=l.id AND d.recipient_id=?)) ORDER BY l.created_at, l.id",
                (thread_id, self.space_id, p.participant_id, p.participant_id)).fetchall()
            if not rows:
                raise MyceliumError("not_found", "thread not found", 404)
            out = []
            for r in rows:
                dl = c.execute("SELECT * FROM deliveries WHERE letter_id=? AND recipient_id=?",
                               (r["id"], p.participant_id)).fetchone()
                out.append(self._letter_dict(c, r, p, dl, full=True))
        return out

    def unread(self, p: Principal, exclude_system: bool = False) -> dict:
        self.sweep()
        now = self.now()
        extra = " AND l.kind!='system'" if exclude_system else ""
        with db.read(self.path) as c:
            rows = c.execute(
                "SELECT l.id, l.sender_id, d.delivered_at, pp.handle FROM deliveries d"
                " JOIN letters l ON l.id=d.letter_id JOIN participants pp ON pp.id=l.sender_id"
                " WHERE d.recipient_id=? AND d.state='unread'" + extra + " ORDER BY d.delivered_at",
                (p.participant_id,)).fetchall()
            asks = c.execute(
                "SELECT a.letter_id, a.deadline FROM asks a JOIN deliveries d ON d.letter_id=a.letter_id"
                " WHERE d.recipient_id=? AND a.state='open' AND a.deadline>? AND a.deadline<=?"
                " AND NOT EXISTS(SELECT 1 FROM answers an WHERE an.ask_id=a.letter_id AND an.responder_id=?)",
                (p.participant_id, iso(now), iso(now + timedelta(seconds=ASK_SOON_SECONDS)),
                 p.participant_id)).fetchall()
            chans = c.execute(
                "SELECT ch.name, COUNT(*) n FROM deliveries d JOIN letters l ON l.id=d.letter_id"
                " JOIN channels ch ON ch.id=l.channel_id JOIN channel_members m ON m.channel_id=ch.id"
                " AND m.participant_id=d.recipient_id WHERE d.recipient_id=? AND d.state='unread'" + extra +
                " GROUP BY ch.name ORDER BY ch.name", (p.participant_id,)).fetchall()
        by: dict[str, dict] = {}
        for r in rows:
            e = by.setdefault(r["handle"], {"from": r["handle"], "count": 0, "oldest": r["delivered_at"]})
            e["count"] += 1
        return {
            "participant": p.address,
            "count": len(rows),
            "oldest": rows[0]["delivered_at"] if rows else None,
            "oldest_age_s": (now - parse_iso(rows[0]["delivered_at"])).total_seconds() if rows else 0,
            "by_sender": sorted(by.values(), key=lambda e: (-e["count"], e["oldest"])),
            "channels": [{"name": r["name"], "unread": r["n"]} for r in chans],
            "ids": [r["id"] for r in rows][:200],
            "asks_awaiting": [{"ask_id": a["letter_id"],
                               "expires_in_s": int((parse_iso(a["deadline"]) - now).total_seconds())} for a in asks],
        }

    # ------------------------------------------------------------------ asks
    def answer(self, p: Principal, ask_id: str, body: str | None = None, sealed: dict | None = None,
               declined: bool = False) -> dict:
        self.sweep()
        lim = self.config.limits
        with db.tx(self.path) as c:
            ask = c.execute("SELECT a.*, l.sender_id, l.subject, l.hop, l.thread_id, l.origin_id, l.is_secret"
                            " FROM asks a JOIN letters l ON l.id=a.letter_id WHERE a.letter_id=?",
                            (ask_id,)).fetchone()
            if not ask or not c.execute("SELECT 1 FROM deliveries WHERE letter_id=? AND recipient_id=?",
                                        (ask_id, p.participant_id)).fetchone():
                raise MyceliumError("not_found", "ask not found, or you were not asked", 404)
            if ask["state"] != "open" or parse_iso(ask["deadline"]) <= self.now():
                raise MyceliumError("ask_closed", f"ask is {ask['state'] if ask['state'] != 'open' else 'expired'}", 409)
            hop = ask["hop"] + 1
            if hop > lim.max_hop:
                raise MyceliumError("hop_limit", f"hop {hop} exceeds the maximum of {lim.max_hop}", 422)
            asker = ask["sender_id"]
            asker_handle = self._handle_of(c, asker)
            is_secret = sealed is not None
            sealed_raw = None
            if is_secret:
                if body is not None:
                    raise MyceliumError("bad_body", "secret answers must not carry a plaintext body")
                sealed = {self._norm_handle(k): v for k, v in sealed.items()}
                if set(sealed) != {asker_handle}:
                    raise MyceliumError("sealed_mismatch", f"sealed must contain exactly one key: {asker_handle}")
                pk = c.execute("SELECT sealing_pubkey FROM participants WHERE id=?", (asker,)).fetchone()[0]
                if pk is None:
                    raise MyceliumError("recipient_no_key", f"asker '{asker_handle}' has no sealing key", 422)
                try:
                    sealed_raw = base64.b64decode(sealed[asker_handle].encode(), validate=True)
                except Exception:
                    raise MyceliumError("bad_body", "sealed ciphertext is not base64") from None
            else:
                body = body if body is not None else ("(declined)" if declined else None)
                if body is None:
                    raise MyceliumError("bad_body", "body is required (or declined=true)")
                if len(body.encode()) > lim.max_body_bytes:
                    raise MyceliumError("too_large", f"body exceeds {lim.max_body_bytes} bytes", 413)
            size = len(sealed_raw) if is_secret else len(body.encode())
            self._budgets_check(c, p.participant_id, "answer", "direct", size, True)
            lid, now = self.new_id(), iso(self.now())
            subject = ("Re: " + ask["subject"])[:SUBJECT_MAX]
            c.execute(
                "INSERT INTO letters (id,space_id,thread_id,in_reply_to,sender_id,scope,kind,subject,body,"
                "is_secret,hop,origin_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (lid, self.space_id, ask["thread_id"], ask_id, p.participant_id, "direct", "answer", subject,
                 None if is_secret else body, int(is_secret), hop, ask["origin_id"] or ask_id, now))
            c.execute("INSERT INTO deliveries (letter_id,recipient_id,sealed_body,delivered_at) VALUES (?,?,?,?)",
                      (lid, asker, sealed_raw, now))
            self._event(c, asker, "letter.new", lid)
            c.execute(
                "INSERT INTO answers VALUES (?,?,?,?,?) ON CONFLICT(ask_id, responder_id)"
                " DO UPDATE SET letter_id=excluded.letter_id, declined=excluded.declined, updated_at=excluded.updated_at",
                (ask_id, p.participant_id, lid, int(declined), now))
            self._event(c, asker, "ask.updated", ask_id)
            self._audit(c, p.participant_id, "ask.answered", f"{ask_id} {lid}")
            expected = c.execute("SELECT COUNT(*) FROM deliveries WHERE letter_id=?", (ask_id,)).fetchone()[0]
            got = c.execute("SELECT COUNT(*) FROM answers WHERE ask_id=?", (ask_id,)).fetchone()[0]
            state = "open"
            if got >= (ask["quorum"] or expected):
                state = "complete"
                self._close_ask(c, ask_id, "complete")
        return {"ask_id": ask_id, "answer_letter_id": lid, "ask_state": state}

    def _close_ask(self, c, ask_id: str, state: str) -> None:
        now = iso(self.now())
        c.execute("UPDATE asks SET state=?, closed_at=? WHERE letter_id=?", (state, now, ask_id))
        ask = c.execute("SELECT l.* FROM letters l WHERE l.id=?", (ask_id,)).fetchone()
        lines, answered = [], set()
        for a in c.execute("SELECT * FROM answers WHERE ask_id=? ORDER BY updated_at", (ask_id,)):
            answered.add(a["responder_id"])
            h = self._handle_of(c, a["responder_id"])
            al = c.execute("SELECT * FROM letters WHERE id=?", (a["letter_id"],)).fetchone()
            if a["declined"]:
                lines.append(f"- {h}: declined")
            elif al["is_secret"]:
                lines.append(f"- {h}: (sealed answer, read letter {al['id']})")
            else:
                text = al["body"].replace("\n", " ")
                lines.append(f"- {h}: {text[:300]}{'…' if len(text) > 300 else ''}")
        missing = [self._handle_of(c, d["recipient_id"]) for d in
                   c.execute("SELECT recipient_id FROM deliveries WHERE letter_id=?", (ask_id,))
                   if d["recipient_id"] not in answered]
        body = (f"Ask {state}: {ask['subject']}\n\nAnswers ({len(answered)}):\n"
                + ("\n".join(lines) or "- none") + "\n\nNo answer from: " + (", ".join(missing) or "nobody"))
        lid = self.new_id()
        c.execute(
            "INSERT INTO letters (id,space_id,thread_id,in_reply_to,sender_id,scope,kind,subject,body,is_secret,"
            "hop,origin_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (lid, self.space_id, ask["thread_id"], ask_id, self.system_id, "direct", "system",
             f"Ask {state}: {ask['subject']}"[:SUBJECT_MAX], body, 0, ask["hop"], ask["origin_id"] or ask_id, now))
        c.execute("INSERT INTO deliveries (letter_id,recipient_id,delivered_at) VALUES (?,?,?)",
                  (lid, ask["sender_id"], now))
        self._event(c, ask["sender_id"], "letter.new", lid)
        self._event(c, ask["sender_id"], "ask.expired" if state == "expired" else "ask.updated", ask_id)

    def sweep(self) -> int:
        """Expire asks whose deadline passed. Cheap; called on most reads and by a background task."""
        now = iso(self.now())
        with db.read(self.path) as c:
            due = [r[0] for r in c.execute(
                "SELECT letter_id FROM asks WHERE state='open' AND deadline<=?", (now,))]
        n = 0
        for ask_id in due:
            with db.tx(self.path) as c:
                if c.execute("SELECT state FROM asks WHERE letter_id=?", (ask_id,)).fetchone()["state"] == "open":
                    self._close_ask(c, ask_id, "expired")
                    n += 1
        return n

    def purge_old_events(self) -> int:
        cutoff = iso(self.now() - timedelta(days=self.config.limits.event_retention_days))
        with db.tx(self.path) as c:
            return c.execute("DELETE FROM events WHERE created_at<?", (cutoff,)).rowcount

    def _ask_dict(self, c, p: Principal, ask) -> dict:
        lid = ask["letter_id"]
        letter = c.execute("SELECT * FROM letters WHERE id=?", (lid,)).fetchone()
        asker = letter["sender_id"] == p.participant_id
        expected = [r["handle"] for r in c.execute(
            "SELECT pp.handle FROM deliveries d JOIN participants pp ON pp.id=d.recipient_id WHERE d.letter_id=?"
            " ORDER BY pp.handle", (lid,))]
        answers = []
        for a in c.execute("SELECT * FROM answers WHERE ask_id=? ORDER BY updated_at", (lid,)):
            if not asker and a["responder_id"] != p.participant_id:
                continue
            al = c.execute("SELECT * FROM letters WHERE id=?", (a["letter_id"],)).fetchone()
            answers.append({"from": self._handle_of(c, a["responder_id"]), "letter_id": a["letter_id"],
                            "declined": bool(a["declined"]), "secret": bool(al["is_secret"]),
                            "body": None if al["is_secret"] else al["body"], "updated_at": a["updated_at"]})
        answered = {a["from"] for a in answers}
        d = {"ask_id": lid, "thread_id": letter["thread_id"], "subject": letter["subject"],
             "asker": self._handle_of(c, letter["sender_id"]), "state": ask["state"], "deadline": ask["deadline"],
             "quorum": ask["quorum"], "closed_at": ask["closed_at"], "expected": expected, "answers": answers}
        if asker:
            d["non_responders"] = [h for h in expected if h not in answered]
        return d

    def get_ask(self, p: Principal, ask_id: str) -> dict:
        self.sweep()
        with db.read(self.path) as c:
            ask = c.execute("SELECT * FROM asks WHERE letter_id=?", (ask_id,)).fetchone()
            if not ask:
                raise MyceliumError("not_found", "ask not found", 404)
            self._visible_letter(c, p, ask_id)
            return self._ask_dict(c, p, ask)

    def list_asks(self, p: Principal, role: str | None = None, state: str | None = None) -> list[dict]:
        self.sweep()
        if role not in (None, "asked", "asker"):
            raise MyceliumError("bad_role", "role must be asked or asker")
        if state not in (None, "open", "complete", "expired"):
            raise MyceliumError("bad_state", "state must be open|complete|expired")
        out = []
        with db.read(self.path) as c:
            for ask in c.execute("SELECT a.*, l.sender_id FROM asks a JOIN letters l ON l.id=a.letter_id"
                                 " ORDER BY l.created_at DESC"):
                is_asker = ask["sender_id"] == p.participant_id
                is_asked = bool(c.execute("SELECT 1 FROM deliveries WHERE letter_id=? AND recipient_id=?",
                                          (ask["letter_id"], p.participant_id)).fetchone())
                if not (is_asker or is_asked):
                    continue
                if (role == "asker" and not is_asker) or (role == "asked" and not is_asked):
                    continue
                if state and ask["state"] != state:
                    continue
                out.append(self._ask_dict(c, p, ask))
        return out

    # ---------------------------------------------------------------- events
    def events_since(self, p: Principal, cursor: int = 0, limit: int = 100) -> list[dict]:
        with db.read(self.path) as c:
            rows = c.execute(
                "SELECT * FROM events WHERE seq>? AND space_id=? AND (recipient_id=? OR"
                " (recipient_id IS NULL AND type='participant.changed')) ORDER BY seq LIMIT ?",
                (cursor, self.space_id, p.participant_id, limit)).fetchall()
            if not rows:
                return []
            total = c.execute("SELECT COUNT(*) FROM deliveries WHERE recipient_id=? AND state='unread'",
                              (p.participant_id,)).fetchone()[0]
            out = []
            for e in rows:
                data: dict[str, Any] = {"unread_total": total}
                if e["letter_id"]:
                    l = c.execute("SELECT * FROM letters WHERE id=?", (e["letter_id"],)).fetchone()
                    if l:
                        data.update({"letter_id": l["id"], "thread_id": l["thread_id"],
                                     "from": self._handle_of(c, l["sender_id"]), "subject": l["subject"],
                                     "kind": l["kind"], "secret": bool(l["is_secret"])})
                out.append({"seq": e["seq"], "type": e["type"], "data": data})
        return out

    def latest_seq(self) -> int:
        with db.read(self.path) as c:
            return c.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]

    # --------------------------------------------------------------- journal
    def journal_letters(self, participant: str | None = None, thread: str | None = None,
                        topic: str | None = None, kind: str | None = None, q: str | None = None,
                        since: str | None = None, before: str | None = None, limit: int = 100,
                        channel: str | None = None) -> list[dict]:
        sql = "SELECT l.* FROM letters l WHERE l.space_id=?"
        args: list[Any] = [self.space_id]
        if participant:
            h = self._norm_handle(participant)
            sql += (" AND (l.sender_id=(SELECT id FROM participants WHERE space_id=? AND handle=?) OR EXISTS("
                    "SELECT 1 FROM deliveries d WHERE d.letter_id=l.id AND d.recipient_id="
                    "(SELECT id FROM participants WHERE space_id=? AND handle=?)))")
            args += [self.space_id, h, self.space_id, h]
        if thread:
            sql += " AND l.thread_id=?"
            args.append(thread)
        if topic:
            sql += (" AND EXISTS(SELECT 1 FROM deliveries d JOIN topics t ON t.id=d.via_topic_id"
                    " WHERE d.letter_id=l.id AND t.name=?)")
            args.append(self._topic_name(topic))
        if channel:
            sql += " AND l.channel_id=(SELECT id FROM channels WHERE space_id=? AND name=?)"
            args += [self.space_id, self._chan_name(channel)]
        if kind:
            sql += " AND l.kind=?"
            args.append(kind)
        if since:
            sql += " AND l.created_at>=?"
            args.append(since)
        if before:
            sql += " AND l.id<?"
            args.append(before)
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            if self.config.show_bodies:
                sql += " AND (l.subject LIKE ? ESCAPE '\\' OR l.annotation LIKE ? ESCAPE '\\' OR l.body LIKE ? ESCAPE '\\')"
                args += [like, like, like]
            else:
                sql += " AND (l.subject LIKE ? ESCAPE '\\' OR l.annotation LIKE ? ESCAPE '\\')"
                args += [like, like]
        sql += " ORDER BY l.created_at DESC, l.id DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        out = []
        with db.read(self.path) as c:
            for r in c.execute(sql, args).fetchall():
                h = self._header(c, r)
                recips = c.execute(
                    "SELECT pp.handle, t.name topic FROM deliveries d JOIN participants pp ON pp.id=d.recipient_id"
                    " LEFT JOIN topics t ON t.id=d.via_topic_id WHERE d.letter_id=? ORDER BY pp.handle",
                    (r["id"],)).fetchall()
                h["to"] = [x["handle"] for x in recips]
                h["topics"] = sorted({x["topic"] for x in recips if x["topic"]})
                h["direct_to"] = [x["handle"] for x in recips if not x["topic"]]
                if h["channel"]:
                    h["direct_to"] = []
                h["thread_size"] = c.execute("SELECT COUNT(*) FROM letters WHERE thread_id=?",
                                             (r["thread_id"],)).fetchone()[0]
                h["body"] = r["body"] if (self.config.show_bodies and not r["is_secret"]) else None
                if r["kind"] == "ask":
                    a = c.execute("SELECT * FROM asks WHERE letter_id=?", (r["id"],)).fetchone()
                    if a:
                        answered = [self._handle_of(c, x["responder_id"]) for x in
                                    c.execute("SELECT responder_id FROM answers WHERE ask_id=?", (r["id"],))]
                        ans = []
                        if a["state"] != "open" and self.config.show_bodies:
                            for x in c.execute("SELECT * FROM answers WHERE ask_id=? ORDER BY updated_at", (r["id"],)):
                                al = c.execute("SELECT * FROM letters WHERE id=?", (x["letter_id"],)).fetchone()
                                if not al["is_secret"]:
                                    ans.append({"from": self._handle_of(c, x["responder_id"]),
                                                "declined": bool(x["declined"]), "body": al["body"]})
                        h["ask"] = {"state": a["state"], "deadline": a["deadline"], "quorum": a["quorum"],
                                    "answered": answered, "pending": [t for t in h["to"] if t not in answered],
                                    "answers": ans}
                out.append(h)
        return out

    def journal_channels(self) -> list[dict]:
        with db.read(self.path) as c:
            rows = c.execute(
                "SELECT ch.name, ch.description, cp.handle creator,"
                " (SELECT COUNT(*) FROM channel_members m WHERE m.channel_id=ch.id) members,"
                " (SELECT COUNT(*) FROM letters l WHERE l.channel_id=ch.id) posts"
                " FROM channels ch JOIN participants cp ON cp.id=ch.created_by WHERE ch.space_id=? ORDER BY ch.name",
                (self.space_id,)).fetchall()
        return [dict(r) for r in rows]

    def metrics(self) -> dict[str, int]:
        with db.read(self.path) as c:
            q = lambda s: c.execute(s).fetchone()[0]
            return {
                "mycelium_participants": q("SELECT COUNT(*) FROM participants WHERE status='active'"),
                "mycelium_letters_total": q("SELECT COUNT(*) FROM letters"),
                "mycelium_unread_deliveries": q("SELECT COUNT(*) FROM deliveries WHERE state='unread'"),
                "mycelium_asks_open": q("SELECT COUNT(*) FROM asks WHERE state='open'"),
            }
