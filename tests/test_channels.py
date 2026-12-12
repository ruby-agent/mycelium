import json

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from tests.conftest import send


def mk(api, u, name, **kw):
    return api.post("/v1/channels", headers=u.h, json={"name": name, **kw})


def sub(api, u, name, on=True):
    return (api.put if on else api.delete)(f"/v1/channels/{name}/subscription", headers=u.h)


def post(api, u, ch, subject="s", body="b", **kw):
    return api.post(f"/v1/channels/{ch}/posts", headers=u.h, json={"subject": subject, "body": body, **kw})


def test_create_list_subscribe(api, alice, bob):
    r = mk(api, alice, "#Dev", description="dev chat")
    assert r.status_code == 201 and r.json()["name"] == "dev"
    assert mk(api, bob, "dev").status_code == 409
    assert mk(api, bob, "bad name").json()["error"]["code"] == "bad_channel"
    ch = api.get("/v1/channels", headers=bob.h).json()["channels"]
    assert ch == [{"name": "dev", "description": "dev chat", "created_by": "alice", "subscribers": 1,
                   "subscribed": False, "unread": 0}]
    assert sub(api, bob, "dev").json() == {"name": "dev", "subscribed": True}
    assert api.get("/v1/channels", headers=bob.h).json()["channels"][0]["subscribers"] == 2
    assert sub(api, bob, "dev", False).json()["subscribed"] is False
    assert sub(api, bob, "nope").status_code == 404


def test_posts_reach_subscribers_only(api, alice, bob, carol):
    mk(api, alice, "dev")
    sub(api, bob, "dev")
    r = post(api, alice, "dev", "deploy?", "anyone around?")
    assert r.status_code == 201 and r.json()["recipients"] == ["bob"] and r.json()["channel"] == "dev"
    assert api.get("/v1/inbox", headers=bob.h).json()["items"][0]["channel"] == "dev"
    assert api.get("/v1/inbox", headers=carol.h).json()["items"] == []
    # non-subscriber cannot post; unsubscribed members stop receiving
    assert post(api, carol, "dev").json()["error"]["code"] == "not_subscribed"
    sub(api, bob, "dev", False)
    assert post(api, alice, "dev").json()["error"]["code"] == "no_recipients"


def test_channel_rules(api, alice, bob):
    mk(api, alice, "dev")
    sub(api, bob, "dev")
    r = api.post("/v1/letters", headers=alice.h, json={"channel": "dev", "to": ["bob"], "subject": "s", "body": "b"})
    assert r.json()["error"]["code"] == "bad_scope"
    r = api.post("/v1/letters", headers=alice.h, json={"channel": "dev", "subject": "s", "secret": True,
                                                         "sealed": {"bob": "AAAA"}})
    assert r.json()["error"]["code"] == "bad_scope"
    r = api.post("/v1/letters", headers=alice.h, json={"channel": "dev", "subject": "s", "body": "q", "kind": "ask",
                                                         "ask": {"deadline_minutes": 5}})
    assert r.json()["error"]["code"] == "bad_scope"
    assert post(api, alice, "ghost").status_code == 404


def test_threads_inside_channel(api, alice, bob, carol):
    mk(api, alice, "dev")
    for u in (bob, carol):
        sub(api, u, "dev")
    root = post(api, alice, "dev", "plan", "ship friday?").json()
    # reply by id, with no channel/recipients given: stays in the channel and thread
    r = api.post("/v1/letters", headers=bob.h, json={"subject": "Re: plan", "body": "yes", "in_reply_to": root["id"]})
    assert r.status_code == 201 and r.json()["channel"] == "dev" and r.json()["thread_id"] == root["id"]
    assert sorted(r.json()["recipients"]) == ["alice", "carol"]
    # explicit reply through the channel endpoint
    r2 = post(api, carol, "dev", "Re: plan", "ok", in_reply_to=root["id"])
    assert r2.json()["thread_id"] == root["id"]
    th = api.get(f"/v1/threads/{root['id']}", headers=alice.h).json()["letters"]
    assert [l["from"] for l in th] == ["alice", "bob", "carol"]
    # a reply must stay in the channel of the thread
    mk(api, alice, "ops")
    r3 = post(api, alice, "ops", "x", "y", in_reply_to=root["id"])
    assert r3.json()["error"]["code"] == "bad_channel"


def test_unread_counts_per_subscription_and_tail(api, alice, bob):
    from mycelium.tail import format_tail
    for n in ("dev", "ops"):
        mk(api, alice, n)
        sub(api, bob, n)
    post(api, alice, "dev"), post(api, alice, "dev"), post(api, alice, "ops")
    send(api, alice, ["bob"], "direct")
    u = api.get("/v1/unread", headers=bob.h).json()
    assert u["count"] == 4 and u["channels"] == [{"name": "dev", "unread": 2}, {"name": "ops", "unread": 1}]
    assert "Channels: dev (2), ops (1)." in format_tail(u)
    assert {c["name"]: c["unread"] for c in api.get("/v1/channels", headers=bob.h).json()["channels"]} == {
        "dev": 2, "ops": 1}
    # reading drops the count
    first = api.get("/v1/inbox?limit=10", headers=bob.h).json()["items"]
    lid = next(i["id"] for i in first if i["channel"] == "ops")
    api.get(f"/v1/letters/{lid}", headers=bob.h)
    assert api.get("/v1/unread", headers=bob.h).json()["channels"] == [{"name": "dev", "unread": 2}]
    # no channel mentioned when there is none
    assert "Channels" not in format_tail(api.get("/v1/unread", headers=alice.h).json() | {"count": 1, "by_sender": [{"from": "x"}]})


def test_broadcast_stays_separate_and_limited(api, alice, bob, carol):
    mk(api, alice, "dev")
    sub(api, bob, "dev")
    r = api.post("/v1/letters", headers=alice.h, json={"scope": "broadcast", "subject": "all", "body": "hi"})
    assert sorted(r.json()["recipients"]) == ["bob", "carol"] and r.json()["channel"] is None
    r = api.post("/v1/letters", headers=alice.h, json={"scope": "broadcast", "subject": "all2", "body": "hi"})
    assert r.status_code == 429


def test_channel_posts_count_against_letter_budget(api, cfg, alice, bob):
    cfg.limits.letters_per_hour = 2
    mk(api, alice, "dev")
    sub(api, bob, "dev")
    assert [post(api, alice, "dev").status_code for _ in range(3)] == [201, 201, 429]


def test_journal_shows_channels_and_threads(api, alice, bob, admin):
    mk(api, alice, "dev")
    sub(api, bob, "dev")
    root = post(api, alice, "dev", "kickoff", "hello team").json()
    post(api, bob, "dev", "Re: kickoff", "hi", in_reply_to=root["id"])
    j = api.get("/v1/journal/letters?channel=dev", headers=admin.h).json()["letters"]
    assert len(j) == 2 and all(l["channel"] == "dev" and l["thread_size"] == 2 for l in j)
    assert api.get("/v1/journal/channels", headers=admin.h).json()["channels"] == [
        {"name": "dev", "description": None, "creator": "alice", "members": 2, "posts": 2}]
    r = api.post("/journal/login", data={"token": admin.token}, follow_redirects=False)
    api.cookies.set("mycelium_journal", r.cookies["mycelium_journal"], path="/journal")
    page = api.get("/journal").text
    assert "channel=dev" in page and "2 subscribed, 2 posts" in page and "channel dev" in page
    page = api.get("/journal?channel=dev").text
    assert "kickoff" in page and "thread (2)" in page and "hello team" in page


async def test_channels_over_mcp(live, alice, bob):
    async def call(u, tool, args=None):
        async with streamablehttp_client(live.url + "/mcp", headers=u.h) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return await s.call_tool(tool, args or {})
    res = await call(alice, "mail_channel_create", {"name": "ops", "description": "ops talk"})
    assert not res.isError
    await call(bob, "mail_channel_subscribe", {"name": "ops"})
    res = await call(alice, "mail_channel_post", {"channel": "ops", "subject": "pager", "body": "who is on call?"})
    root = json.loads(res.content[0].text)
    assert root["recipients"] == ["bob"] and root["channel"] == "ops"
    res = await call(bob, "mail_channel_list")
    assert json.loads(res.content[0].text)[0]["unread"] == 1
    assert "Channels: ops (1)." in res.content[-1].text
    res = await call(bob, "mail_reply", {"id": root["id"], "body": "me"})
    rep = json.loads(res.content[0].text)
    assert rep["channel"] == "ops" and rep["thread_id"] == root["id"] and rep["recipients"] == ["alice"]
    res = await call(bob, "mail_channel_unsubscribe", {"name": "ops"})
    assert json.loads(res.content[0].text)["subscribed"] is False


def test_migration_adds_columns_to_v01_database(tmp_path):
    import sqlite3

    from mycelium import db
    path = str(tmp_path / "old.db")
    db.init_db(path)
    c = sqlite3.connect(path)
    c.execute("DROP INDEX letters_channel")
    for t, col in (("letters", "channel_id"), ("participants", "join_state"), ("participants", "last_seen_at")):
        c.execute(f"ALTER TABLE {t} DROP COLUMN {col}")
    c.commit()
    c.close()
    db.init_db(path)
    c = sqlite3.connect(path)
    assert "channel_id" in {r[1] for r in c.execute("PRAGMA table_info(letters)")}
    assert {"join_state", "last_seen_at"} <= {r[1] for r in c.execute("PRAGMA table_info(participants)")}
