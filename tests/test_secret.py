import base64
import sqlite3

import pytest
from nacl.exceptions import CryptoError
from ulid import ULID

from mycelium import crypto

PLAINTEXT = "the launch code is swordfish-7731"


def send_secret(api, sender, recipients, body=PLAINTEXT, **extra):
    lid = str(ULID())
    env = crypto.make_envelope(sender=f"{sender.handle}@default", letter_id=lid, thread_id=lid, body=body)
    sealed = {r.handle: crypto.seal(env, r.pub) for r in recipients}
    return api.post("/v1/letters", headers=sender.h, json={
        "id": lid, "to": [r.handle for r in recipients], "subject": "launch", "annotation": "see sealed body",
        "secret": True, "sealed": sealed, **extra})


def test_roundtrip_and_server_never_sees_plaintext(api, cfg, alice, bob, carol):
    r = send_secret(api, alice, [bob, carol])
    assert r.status_code == 201, r.text
    lid = r.json()["id"]
    assert r.json()["secret"] is True and "body" not in r.json()

    got = api.get(f"/v1/letters/{lid}", headers=bob.h).json()
    assert got["secret"] and got["body"] is None and got["subject"] == "launch"
    env = crypto.open_envelope(got["sealed_body"], bob.secret)
    assert env["body"] == PLAINTEXT and env["from"] == "alice@default" and env["letter_id"] == lid
    # each recipient has their own ciphertext
    other = api.get(f"/v1/letters/{lid}", headers=carol.h).json()["sealed_body"]
    assert other != got["sealed_body"]
    assert crypto.open_envelope(other, carol.secret)["body"] == PLAINTEXT
    # one recipient's key cannot open another's ciphertext
    with pytest.raises(CryptoError):
        crypto.open_envelope(got["sealed_body"], carol.secret)

    # the database never contains the plaintext, in any column
    db = sqlite3.connect(cfg.db)
    db.execute("PRAGMA wal_checkpoint(FULL)")
    assert db.execute("SELECT body FROM letters WHERE id=?", (lid,)).fetchone()[0] is None
    dump = "\n".join(db.iterdump()).encode()
    assert b"swordfish" not in dump
    assert b"swordfish" not in open(cfg.db, "rb").read()


def test_sender_cannot_reopen(api, alice, bob):
    lid = send_secret(api, alice, [bob]).json()["id"]
    mine = api.get(f"/v1/letters/{lid}", headers=alice.h).json()
    assert mine["body"] is None and "sealed_body" not in mine


def test_recipient_without_key(api, svc, alice):
    from conftest import make_user
    make_user(svc, "keyless", key=False)
    bob = make_user(svc, "bob2")
    r = send_secret(api, alice, [bob])
    assert r.status_code == 201
    env = crypto.make_envelope(sender="alice@default", letter_id="x", thread_id="x", body="s")
    r = api.post("/v1/letters", headers=alice.h, json={
        "to": ["keyless"], "subject": "s", "secret": True, "sealed": {"keyless": crypto.seal(env, bob.pub)}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "recipient_no_key"


def test_sealed_must_cover_recipients_and_exclude_body(api, alice, bob, carol):
    env = crypto.make_envelope(sender="alice", letter_id="x", thread_id="x", body="s")
    base = {"to": ["bob", "carol"], "subject": "s", "secret": True}
    r = api.post("/v1/letters", headers=alice.h, json={**base, "sealed": {"bob": crypto.seal(env, bob.pub)}})
    assert r.json()["error"]["code"] == "sealed_mismatch"
    full = {"bob": crypto.seal(env, bob.pub), "carol": crypto.seal(env, carol.pub)}
    r = api.post("/v1/letters", headers=alice.h, json={**base, "sealed": full, "body": "oops plaintext"})
    assert r.json()["error"]["code"] == "bad_body"
    r = api.post("/v1/letters", headers=alice.h, json={**base})
    assert r.json()["error"]["code"] == "bad_body"
    r = api.post("/v1/letters", headers=alice.h, json={**base, "sealed": {"bob": "###", "carol": "###"}})
    assert r.json()["error"]["code"] == "bad_body"


def test_key_registration_and_rotation(api, svc, alice):
    from conftest import make_user
    u = make_user(svc, "nokey", key=False)
    assert not [p for p in api.get("/v1/participants", headers=u.h).json()["participants"]
                if p["handle"] == "nokey"][0]["has_sealing_key"]
    sk, pk = crypto.generate_keypair()
    assert api.put("/v1/participants/me/key", json={"public_key": pk}, headers=u.h).status_code == 200
    entry = [p for p in api.get("/v1/participants", headers=u.h).json()["participants"] if p["handle"] == "nokey"][0]
    assert entry["pubkey"] == pk
    assert api.put("/v1/participants/me/key", json={"public_key": "AAAA"}, headers=u.h).status_code == 400


def test_secret_ask_and_sealed_answer(api, alice, bob):
    lid = str(ULID())
    env = crypto.make_envelope(sender="alice@default", letter_id=lid, thread_id=lid, body="secret question")
    r = api.post("/v1/letters", headers=alice.h, json={
        "id": lid, "to": ["bob"], "subject": "q", "secret": True, "kind": "ask",
        "ask": {"deadline_minutes": 30}, "sealed": {"bob": crypto.seal(env, bob.pub)}})
    assert r.status_code == 201, r.text
    ans = crypto.make_envelope(sender="bob@default", letter_id="a", thread_id=lid, body="secret answer")
    r = api.post(f"/v1/letters/{lid}/answer", headers=bob.h, json={"sealed": {"alice": crypto.seal(ans, alice.pub)}})
    assert r.status_code == 200
    rec = api.get(f"/v1/asks/{lid}", headers=alice.h).json()
    assert rec["answers"][0]["secret"] and rec["answers"][0]["body"] is None
    inbox = api.get("/v1/inbox?state=all", headers=alice.h).json()["items"]
    a = next(i for i in inbox if i["kind"] == "answer")
    full = api.get(f"/v1/letters/{a['id']}", headers=alice.h).json()
    assert crypto.open_envelope(full["sealed_body"], alice.secret)["body"] == "secret answer"


def test_mcp_cannot_send_secret_but_returns_ciphertext(api, alice, bob):
    # remote HTTP front-end: read returns ciphertext + hint (see test_mcp for the tool-level checks)
    lid = send_secret(api, alice, [bob]).json()["id"]
    got = api.get(f"/v1/letters/{lid}", headers=bob.h).json()
    assert base64.b64decode(got["sealed_body"]) and "decrypt_hint" in got
