import os, tempfile

from starlette.testclient import TestClient

from mycelium.app import create_app, host_allowed
from mycelium.config import Config


def _client():
    c = Config(); c.db = os.path.join(tempfile.mkdtemp(), "m.db")
    return TestClient(create_app(c)), c


def test_rebinding_host_is_refused():
    t, _ = _client()
    bad = {"Host": "attacker.example:8080", "Origin": "http://attacker.example:8080", "X-Mycelium-Agent": "x"}
    assert t.get("/journal", headers=bad).status_code == 403
    assert t.post("/v1/letters", headers=bad, json={"to": ["x"], "subject": "s", "body": "b"}).status_code == 403
    assert t.post("/mcp", headers=bad, json={}).status_code == 403


def test_loopback_ip_and_configured_hosts_pass():
    c = Config(); c.public_url = "https://mycelium.corp.internal"; c.allowed_hosts = ["box.tail.ts.net"]
    for h in ("127.0.0.1:8080", "localhost", "[::1]:8080", "10.0.0.5:8080", "mycelium.corp.internal", "box.tail.ts.net:8793"):
        assert host_allowed({"host": h}, c), h
    assert not host_allowed({"host": "evil.example"}, c)
