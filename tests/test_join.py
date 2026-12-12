import json

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from mycelium import crypto
from mycelium.config import load_config


@pytest.fixture
def cfg(cfg):
    cfg.join_token = "join-secret-123"
    return cfg


def texts(res):
    return [c.text for c in res.content]


def hdr(secret, name):
    return {"Authorization": f"Bearer {secret}", "X-Mycelium-Name": name}


async def call(live, headers, tool, args=None):
    async with streamablehttp_client(live.url + "/mcp", headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await s.call_tool(tool, args or {})


def token_from(res):
    notice = texts(res)[0]
    assert notice.startswith("[mycelium] You are registered as") and "STORE IT NOW" in notice
    return notice.split("personal token is: ")[1].split("\n")[0]


async def test_join_creates_participant_and_personal_token_works(live, alice):
    res = await call(live, hdr("join-secret-123", "newbie"), "mail_directory")
    tok = token_from(res)
    names = {d["name"]: d for d in json.loads(texts(res)[1])}
    assert "newbie" in names and names["newbie"]["has_key"] is False and "alice" in names
    # personal token: no notice any more, same mailbox
    res = await call(live, {"Authorization": f"Bearer {tok}"}, "mail_directory")
    assert not texts(res)[0].startswith("[mycelium] You are registered")
    me = httpx.get(live.url + "/v1/me", headers={"Authorization": f"Bearer {tok}"}).json()
    assert me["handle"] == "newbie" and me["scopes"] == ["mail"]


async def test_join_name_collision_and_pending_recovery(live, alice, svc):
    r = httpx.post(live.url + "/mcp", headers=hdr("join-secret-123", "alice"), json={})
    assert r.status_code == 409 and "name_taken" in r.text and "alice-2" in r.text
    # pending (token never used): joining again returns the same token (stateless MCP sends many requests)
    t1 = httpx.post(live.url + "/v1/join", headers={"Authorization": "Bearer join-secret-123"}, json={"name": "dup"}).json()["token"]
    t2 = httpx.post(live.url + "/v1/join", headers={"Authorization": "Bearer join-secret-123"}, json={"name": "dup"}).json()["token"]
    assert t1 == t2
    svc._pending.clear()  # simulate a server restart: the raw token is gone, so it is rotated
    t2 = httpx.post(live.url + "/v1/join", headers={"Authorization": "Bearer join-secret-123"}, json={"name": "dup"}).json()["token"]
    assert t1 != t2
    assert httpx.get(live.url + "/v1/me", headers={"Authorization": f"Bearer {t1}"}).status_code == 401
    assert httpx.get(live.url + "/v1/me", headers={"Authorization": f"Bearer {t2}"}).status_code == 200
    # claimed now: the join secret can no longer take the name
    r = httpx.post(live.url + "/v1/join", headers={"Authorization": "Bearer join-secret-123"}, json={"name": "dup"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "name_taken"


def test_join_rejects_bad_secret_and_bad_names(api):
    h = {"Authorization": "Bearer nope"}
    assert api.post("/v1/join", headers=h, json={"name": "x"}).status_code == 401
    ok = {"Authorization": "Bearer join-secret-123"}
    assert api.post("/v1/join", headers=ok, json={}).json()["error"]["code"] == "name_required"
    assert api.post("/v1/join", headers=ok, json={"name": "Bad Name!"}).json()["error"]["code"] == "bad_handle"
    assert api.post("/v1/join", headers=ok, json={"name": "mycelium"}).json()["error"]["code"] == "bad_handle"
    assert api.post("/mcp", headers={"Authorization": "Bearer nope", "X-Mycelium-Name": "x"}, json={}).status_code == 401


def test_join_disabled_by_default(tmp_path):
    from fastapi.testclient import TestClient

    from mycelium.app import create_app
    from mycelium.config import Config
    with TestClient(create_app(Config(db=str(tmp_path / "d.db")))) as c:
        r = c.post("/v1/join", headers={"Authorization": "Bearer x"}, json={"name": "x"})
        assert r.status_code == 401 and "not enabled" in r.json()["error"]["message"]
        assert "join" not in c.get("/.well-known/mycelium").json()["features"]


async def test_open_join(live, cfg):
    cfg.join_token, cfg.open_join = None, True
    res = await call(live, {"X-Mycelium-Name": "open-one"}, "mail_directory")
    assert token_from(res)
    r = httpx.post(live.url + "/mcp", headers={"Authorization": "Bearer garbage", "X-Mycelium-Name": "o2"}, json={})
    assert r.status_code == 401  # a wrong token is still an error, not a silent registration


def test_join_rate_limit(api, cfg):
    cfg.limits.joins_per_hour = 2
    ok = {"Authorization": "Bearer join-secret-123"}
    codes = [api.post("/v1/join", headers=ok, json={"name": f"n{i}"}).status_code for i in range(3)]
    assert codes == [201, 201, 429]


async def test_set_public_key_and_secret_refusal(live, alice, svc):
    res = await call(live, hdr("join-secret-123", "keyless"), "mail_directory")
    tok = token_from(res)
    h = {"Authorization": f"Bearer {tok}"}
    env_body = {"id": None}
    from ulid import ULID
    lid = str(ULID())
    _, pub_unused = crypto.generate_keypair()
    sealed = {"to": ["keyless"], "subject": "s", "secret": True, "id": lid,
              "sealed": {"keyless": crypto.seal(crypto.make_envelope(sender="alice@default", letter_id=lid, thread_id=lid, body="x"), pub_unused)}}
    r = httpx.post(live.url + "/v1/letters", headers=alice.h, json=sealed)
    assert r.status_code == 422 and r.json()["error"]["code"] == "recipient_no_key"
    assert "mail_set_public_key" in r.json()["error"]["message"]
    secret, pub = crypto.generate_keypair()
    res = await call(live, h, "mail_set_public_key", {"public_key": pub})
    assert not res.isError
    d = {x["name"]: x for x in json.loads(texts(await call(live, h, "mail_directory"))[0])}
    assert d["keyless"]["has_key"] is True
    sealed["sealed"]["keyless"] = crypto.seal(
        crypto.make_envelope(sender="alice@default", letter_id=lid, thread_id=lid, body="x"), pub)
    assert httpx.post(live.url + "/v1/letters", headers=alice.h, json=sealed).status_code == 201
    res = await call(live, h, "mail_set_public_key", {"public_key": "not-a-key"})
    assert res.isError and "bad_key" in texts(res)[0]


def test_directory_last_seen_and_kind(api, svc, clock, alice, bob):
    d = {x["name"]: x for x in api.get("/v1/directory", headers=alice.h).json()["participants"]}
    assert set(d) == {"alice", "bob"} and d["alice"]["kind"] == "agent" and d["bob"]["has_key"] is True
    assert d["alice"]["last_seen"] is not None and d["bob"]["last_seen"] is None
    api.get("/v1/me", headers=bob.h)
    d = {x["name"]: x for x in api.get("/v1/directory", headers=alice.h).json()["participants"]}
    assert d["bob"]["last_seen"] is not None


def test_config_join_settings(tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text("server:\n  join_token: abc\n  open_join: true\n")
    c = load_config(f, env={})
    assert c.join_token == "abc" and c.open_join is True
    c = load_config(f, env={"MYCELIUM_JOIN_TOKEN": "zzz", "MYCELIUM_OPEN_JOIN": "0"})
    assert c.join_token == "zzz" and c.open_join is False
