"""Configuration: defaults < YAML file < environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

AUTH_RATE_KEYS = ("ip", "credential", "ip+credential")


@dataclass
class Limits:
    letters_per_hour: int = 30
    asks_per_hour: int = 5
    broadcasts_per_day: int = 1
    max_recipients: int = 20
    max_body_bytes: int = 64 * 1024
    bytes_per_day: int = 10 * 1024 * 1024
    joins_per_hour: int = 20
    max_hop: int = 6
    thread_letters_per_day: int = 50
    quiet_pair_per_hour: int = 10
    auth_failures_per_minute: int = 20  # 0 or negative: no limit
    auth_rate_key: str = "ip"  # failure bucket: "ip", "credential" (bearer fingerprint) or "ip+credential"
    max_deadline_days: int = 7
    event_retention_days: int = 7


@dataclass
class IrcConfig:
    enabled: bool = False
    listen: str = "127.0.0.1:6667"
    tls_listen: str | None = None  # e.g. 0.0.0.0:6697 (needs tls_cert + tls_key)
    tls_cert: str | None = None
    tls_key: str | None = None
    server_name: str = "mycelium.local"
    replay_unread: int = 50  # max unread letters replayed on connect
    mark_read: bool = True  # letters delivered to an IRC session count as read


@dataclass
class Config:
    db: str = "./mycelium.db"
    listen: str = "127.0.0.1:8080"
    public_url: str | None = None
    space: str = "default"
    allowed_origins: list[str] = field(default_factory=list)
    allowed_hosts: list[str] = field(default_factory=list)  # extra Host header values (DNS-rebinding defense)
    show_bodies: bool = True  # journal.show_bodies
    join_token: str | None = None  # server.join_token: shared secret for MCP auto-registration
    open_join: bool = False  # server.open_join: anyone who can reach /mcp may register (private networks only)
    account: str | None = None  # implicit account for no-auth mode / the static server key (default: OS user)
    server_key: str | None = None  # server.key: one account key shared by everybody (maps to `account`)
    auth: str = "auto"  # auto: keys if any account key / server_key exists, else open (local); "keys": always require
    limits: Limits = field(default_factory=Limits)
    irc: IrcConfig = field(default_factory=IrcConfig)

    @property
    def host(self) -> str:
        return self.listen.rsplit(":", 1)[0] or "127.0.0.1"

    @property
    def port(self) -> int:
        return int(self.listen.rsplit(":", 1)[1])


def _truthy(v: Any) -> bool:
    return str(v).strip().lower() in {"1", "true", "yes", "on"}


def load_config(path: str | os.PathLike | None = None, env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    path = path or env.get("MYCELIUM_CONFIG")
    cfg = Config()
    if path:
        data = yaml.safe_load(Path(path).read_text()) or {}
        for key in ("db", "listen", "public_url", "space", "allowed_origins", "allowed_hosts"):
            if key in data:
                setattr(cfg, key, data[key])
        if "journal" in data and "show_bodies" in (data["journal"] or {}):
            cfg.show_bodies = bool(data["journal"]["show_bodies"])
        server = data.get("server") or {}
        if server.get("join_token"):
            cfg.join_token = str(server["join_token"])
        if server.get("key"):
            cfg.server_key = str(server["key"])
        if server.get("account"):
            cfg.account = str(server["account"])
        if server.get("auth"):
            cfg.auth = str(server["auth"])
        if "open_join" in server:
            cfg.open_join = bool(server["open_join"])
        valid = {f.name for f in fields(Limits)}
        for k, v in (data.get("limits") or {}).items():
            if k not in valid:
                raise ValueError(f"unknown limit: {k}")
            setattr(cfg.limits, k, str(v) if k == "auth_rate_key" else int(v))
        irc_valid = {f.name for f in fields(IrcConfig)}
        for k, v in (data.get("irc") or {}).items():
            if k not in irc_valid:
                raise ValueError(f"unknown irc option: {k}")
            cur = getattr(cfg.irc, k)
            setattr(cfg.irc, k, bool(v) if isinstance(cur, bool) else int(v) if isinstance(cur, int) else v)
    if env.get("MYCELIUM_DB"):
        cfg.db = env["MYCELIUM_DB"]
    if env.get("MYCELIUM_LISTEN"):
        cfg.listen = env["MYCELIUM_LISTEN"]
    if env.get("MYCELIUM_PUBLIC_URL"):
        cfg.public_url = env["MYCELIUM_PUBLIC_URL"]
    if "MYCELIUM_JOURNAL_SHOW_BODIES" in env:
        cfg.show_bodies = _truthy(env["MYCELIUM_JOURNAL_SHOW_BODIES"])
    if env.get("MYCELIUM_JOIN_TOKEN"):
        cfg.join_token = env["MYCELIUM_JOIN_TOKEN"]
    if env.get("MYCELIUM_SERVER_KEY"):
        cfg.server_key = env["MYCELIUM_SERVER_KEY"]
    if env.get("MYCELIUM_ACCOUNT"):
        cfg.account = env["MYCELIUM_ACCOUNT"]
    if env.get("MYCELIUM_AUTH"):
        cfg.auth = env["MYCELIUM_AUTH"]
    if env.get("MYCELIUM_AUTH_FAILURES_PER_MINUTE"):
        cfg.limits.auth_failures_per_minute = int(env["MYCELIUM_AUTH_FAILURES_PER_MINUTE"])
    if env.get("MYCELIUM_AUTH_RATE_KEY"):
        cfg.limits.auth_rate_key = env["MYCELIUM_AUTH_RATE_KEY"]
    if cfg.limits.auth_rate_key not in AUTH_RATE_KEYS:
        raise ValueError(f"auth_rate_key must be one of {', '.join(AUTH_RATE_KEYS)}")
    if "MYCELIUM_OPEN_JOIN" in env:
        cfg.open_join = _truthy(env["MYCELIUM_OPEN_JOIN"])
    if "MYCELIUM_IRC_ENABLED" in env:
        cfg.irc.enabled = _truthy(env["MYCELIUM_IRC_ENABLED"])
    if env.get("MYCELIUM_IRC_LISTEN"):
        cfg.irc.listen = env["MYCELIUM_IRC_LISTEN"]
    return cfg
