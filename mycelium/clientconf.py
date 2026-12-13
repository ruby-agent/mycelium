"""Where a client finds its server and account key: environment first, then ~/.mycelium/client.json.

`mycelium login` and `mycelium setup claude-code --bridge --global` write the file (mode 600), so tools started without
your shell profile (IDE, Desktop, a launcher) still reach the right server. Environment variables always win.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:8080"


def path() -> Path:
    if os.environ.get("MYCELIUM_CLIENT_CONFIG"):
        return Path(os.environ["MYCELIUM_CLIENT_CONFIG"]).expanduser()
    return Path(os.environ.get("HOME") or Path.home()) / ".mycelium" / "client.json"


def load() -> dict:
    try:
        data = json.loads(path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(url: str | None, key: str | None) -> Path:
    p = path()
    data = load()
    if url:
        data["url"] = url.rstrip("/")
    if key:
        data["key"] = key
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    return p


def url() -> str:
    return (os.environ.get("MYCELIUM_URL") or load().get("url") or DEFAULT_URL).rstrip("/")


def key() -> str | None:
    return os.environ.get("MYCELIUM_TOKEN") or os.environ.get("MYCELIUM_KEY") or load().get("key") or None
