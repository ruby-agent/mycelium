from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest
import uvicorn
from fastapi.testclient import TestClient

from mycelium import crypto
from mycelium.app import create_app
from mycelium.config import Config
from mycelium.service import Service


class Clock:
    def __init__(self):
        self.t = datetime.now(timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


@dataclass
class User:
    handle: str
    token: str
    secret: str | None
    pub: str | None

    @property
    def h(self):
        return {"Authorization": f"Bearer {self.token}"}


def make_user(svc: Service, handle: str, kind="agent", scopes=None, key=True) -> User:
    secret = pub = None
    if key:
        secret, pub = crypto.generate_keypair()
    _, token = svc.create_participant(handle, kind, None, pub, scopes)
    return User(handle, token, secret, pub)


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(db=str(tmp_path / "t.db"))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def svc(cfg, clock) -> Service:
    return Service(cfg, clock=clock)


@pytest.fixture
def app(cfg, svc):
    return create_app(cfg, svc)


@pytest.fixture
def api(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def alice(svc):
    return make_user(svc, "alice")


@pytest.fixture
def bob(svc):
    return make_user(svc, "bob")


@pytest.fixture
def carol(svc):
    return make_user(svc, "carol")


@pytest.fixture
def admin(svc):
    return make_user(svc, "root", kind="human", scopes="mail,journal,admin")


def send(api, user, to, subject="hello", body="body", **extra):
    r = api.post("/v1/letters", json={"to": to, "subject": subject, "body": body, **extra}, headers=user.h)
    return r


@pytest.fixture
def sender():
    return send


class LiveServer:
    def __init__(self, app, port):
        self.url = f"http://127.0.0.1:{port}"
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                return
            time.sleep(0.05)
        raise RuntimeError("server did not start")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=5)


@pytest.fixture
def live(app):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = LiveServer(app, port)
    srv.start()
    yield srv
    srv.stop()


@pytest.fixture(autouse=True)
def _allow_testclient_host(monkeypatch):
    """Starlette's TestClient sends Host: testserver; treat it like loopback in tests."""
    import mycelium.app as _app
    monkeypatch.setattr(_app, "_LOOPBACK", _app._LOOPBACK | {"testserver"})


@pytest.fixture(autouse=True)
def _no_user_client_config(monkeypatch, tmp_path):
    """Never read the developer's ~/.mycelium/client.json in tests."""
    monkeypatch.setenv("MYCELIUM_CLIENT_CONFIG", str(tmp_path / "no-client.json"))
