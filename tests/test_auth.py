import sqlite3

from conftest import make_user


def test_requires_token(api):
    assert api.get("/v1/unread").status_code == 401
    r = api.get("/v1/unread", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"


def test_valid_token_identifies_participant(api, alice):
    me = api.get("/v1/me", headers=alice.h).json()
    assert me["address"] == "alice@default"


def test_tokens_hashed_at_rest(svc, alice, cfg):
    raw = open(cfg.db, "rb").read() + (open(cfg.db + "-wal", "rb").read() if __import__("os").path.exists(cfg.db + "-wal") else b"")
    assert alice.token.encode() not in raw
    rows = sqlite3.connect(cfg.db).execute("SELECT token_hash FROM tokens").fetchall()
    assert all(len(r[0]) == 32 for r in rows)


def test_revoked_and_disabled(api, svc, alice, bob):
    assert api.get("/v1/me", headers=alice.h).status_code == 200
    svc.revoke_tokens("alice")
    assert api.get("/v1/me", headers=alice.h).status_code == 401
    svc.set_status("bob", "disabled")
    assert api.get("/v1/me", headers=bob.h).status_code == 401


def test_expired_token(api, svc, alice, clock):
    from datetime import timedelta

    from mycelium.service import iso
    tok = svc.issue_token("alice", "mail", iso(clock() + timedelta(minutes=5)))
    h = {"Authorization": f"Bearer {tok}"}
    assert api.get("/v1/me", headers=h).status_code == 200
    clock.advance(minutes=6)
    assert api.get("/v1/me", headers=h).status_code == 401


def test_scopes(api, svc, alice, admin):
    body = {"handle": "newbie", "kind": "agent"}
    assert api.post("/v1/admin/participants", json=body, headers=alice.h).status_code == 403
    r = api.post("/v1/admin/participants", json=body, headers=admin.h)
    assert r.status_code == 201 and r.json()["token"].startswith("myc_")
    assert api.get("/v1/journal/letters", headers=alice.h).status_code == 403
    assert api.get("/v1/journal/letters", headers=admin.h).status_code == 200


def test_sender_is_never_client_supplied(api, alice, bob):
    r = api.post("/v1/letters", json={"to": ["bob"], "subject": "s", "body": "b", "from": "bob", "sender": "bob"},
                 headers=alice.h)
    assert r.json()["from"] == "alice"


def test_auth_failure_rate_limit(api, svc):
    svc.config.limits.auth_failures_per_minute = 3
    codes = [api.get("/v1/unread", headers={"Authorization": "Bearer bad"}).status_code for _ in range(5)]
    assert codes[:3] == [401, 401, 401] and codes[3:] == [429, 429]



def test_auth_failure_limit_off(api, svc):
    svc.config.limits.auth_failures_per_minute = 0
    codes = {api.get("/v1/unread", headers={"Authorization": "Bearer bad"}).status_code for _ in range(30)}
    assert codes == {401}
    assert not svc._auth_failures


def test_auth_rate_key_credential(api, svc, alice):
    svc.config.limits.auth_failures_per_minute = 3
    svc.config.limits.auth_rate_key = "credential"
    bad = {"Authorization": "Bearer badA"}
    codes = [api.get("/v1/unread", headers=bad).status_code for _ in range(5)]
    assert codes == [401, 401, 401, 429, 429]
    # same IP, different (valid) credential: not affected
    assert api.get("/v1/unread", headers=alice.h).status_code == 200
    key = svc.add_account("acme")
    h = {"Authorization": f"Bearer {key}", "X-Mycelium-Agent": "b"}
    assert api.get("/v1/unread", headers=h).status_code == 200
    # another bad credential has its own bucket
    assert api.get("/v1/unread", headers={"Authorization": "Bearer badB"}).status_code == 401


def test_auth_rate_key_credential_without_bearer_uses_ip(api, svc):
    svc.config.limits.auth_failures_per_minute = 2
    svc.config.limits.auth_rate_key = "credential"
    codes = [api.get("/v1/unread").status_code for _ in range(3)]
    assert codes == [401, 401, 429]


def test_auth_rate_key_ip_plus_credential(svc):
    from mycelium.service import MyceliumError
    svc.config.limits.auth_failures_per_minute = 2
    svc.config.limits.auth_rate_key = "ip+credential"

    def code(token, ip):
        try:
            svc.authenticate(token, ip)
        except MyceliumError as e:
            return e.status

    assert [code("badA", "10.0.0.1") for _ in range(3)] == [401, 401, 429]
    assert code("badA", "10.0.0.2") == 401  # same key, other IP
    assert code("badB", "10.0.0.1") == 401  # same IP, other key
    assert any(k.startswith("10.0.0.1|") for k in svc._auth_failures)


def test_auth_failure_is_logged_without_token(api, svc, caplog):
    import hashlib
    import logging
    svc.config.limits.auth_failures_per_minute = 2
    svc.config.limits.auth_rate_key = "credential"
    svc.add_account("acme")  # keys mode: /mcp without a key fails
    secret = "mka_wrong_key_do_not_log"
    with caplog.at_level(logging.WARNING, logger="mycelium.auth"):
        assert api.post("/mcp", json={}).status_code == 401
        for _ in range(2):
            api.get("/v1/unread", headers={"Authorization": f"Bearer {secret}", "X-Mycelium-Agent": "bob"})
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    fp = hashlib.sha256(secret.encode()).hexdigest()[:8]
    assert any("auth failure" in m and fp in m and "/v1/unread" in m and "agent=bob" in m for m in msgs)
    assert sum("rate_limited" in m for m in msgs) == 1
    assert any("where=/mcp" in m and "credential=none" in m for m in msgs)
    assert secret not in caplog.text


def test_auth_rate_config(tmp_path):
    import pytest

    from mycelium.config import load_config
    p = tmp_path / "c.yaml"
    p.write_text("limits:\n  auth_failures_per_minute: 0\n  auth_rate_key: credential\n")
    cfg = load_config(p, env={})
    assert cfg.limits.auth_failures_per_minute == 0 and cfg.limits.auth_rate_key == "credential"
    assert load_config(p, env={"MYCELIUM_AUTH_RATE_KEY": "ip+credential"}).limits.auth_rate_key == "ip+credential"
    with pytest.raises(ValueError):
        load_config(None, env={"MYCELIUM_AUTH_RATE_KEY": "nope"})

def test_origin_validation_on_mcp(api, svc, alice):
    svc.add_account("acme")
    r = api.post("/mcp", headers={**alice.h, "Origin": "https://evil.example"}, json={})
    assert r.status_code == 403
    assert api.post("/mcp", json={}).status_code == 401


def test_disabled_participant_cannot_be_addressed(api, svc, alice, bob):
    svc.set_status("bob", "disabled")
    r = api.post("/v1/letters", json={"to": ["bob"], "subject": "s", "body": "b"}, headers=alice.h)
    assert r.status_code == 404
