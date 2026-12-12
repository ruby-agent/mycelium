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


def test_origin_validation_on_mcp(api, svc, alice):
    svc.add_account("acme")
    r = api.post("/mcp", headers={**alice.h, "Origin": "https://evil.example"}, json={})
    assert r.status_code == 403
    assert api.post("/mcp", json={}).status_code == 401


def test_disabled_participant_cannot_be_addressed(api, svc, alice, bob):
    svc.set_status("bob", "disabled")
    r = api.post("/v1/letters", json={"to": ["bob"], "subject": "s", "body": "b"}, headers=alice.h)
    assert r.status_code == 404
