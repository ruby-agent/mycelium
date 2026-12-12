from conftest import send


def test_send_and_read_marks_read(api, alice, bob):
    lid = send(api, alice, ["bob"], "hi", "there").json()["id"]
    inbox = api.get("/v1/inbox", headers=bob.h).json()["items"]
    assert [i["id"] for i in inbox] == [lid] and inbox[0]["state"] == "unread"
    assert "body" not in inbox[0]
    # listing does not mark read
    assert api.get("/v1/unread", headers=bob.h).json()["count"] == 1
    # peek does not mark read
    assert api.get(f"/v1/letters/{lid}?peek=1", headers=bob.h).json()["state"] == "unread"
    letter = api.get(f"/v1/letters/{lid}", headers=bob.h).json()
    assert letter["body"] == "there" and letter["state"] == "read"
    assert api.get("/v1/unread", headers=bob.h).json()["count"] == 0
    assert api.get("/v1/inbox", headers=bob.h).json()["items"] == []
    assert len(api.get("/v1/inbox?state=all", headers=bob.h).json()["items"]) == 1


def test_unread_summary(api, alice, bob, carol):
    send(api, alice, ["carol"])
    send(api, alice, ["carol"])
    send(api, bob, ["carol"])
    u = api.get("/v1/unread", headers=carol.h).json()
    assert u["count"] == 3
    assert u["by_sender"][0] == {"from": "alice", "count": 2, "oldest": u["by_sender"][0]["oldest"]}
    assert {s["from"] for s in u["by_sender"]} == {"alice", "bob"}


def test_only_participants_can_read(api, alice, bob, carol):
    lid = send(api, alice, ["bob"]).json()["id"]
    assert api.get(f"/v1/letters/{lid}", headers=carol.h).status_code == 404
    assert api.get(f"/v1/letters/{lid}?peek=1", headers=alice.h).status_code == 200  # sender may view


def test_group_letter(api, alice, bob, carol):
    r = send(api, alice, ["bob", "carol"]).json()
    assert r["scope"] == "group" and r["recipients"] == ["bob", "carol"]
    for u in (bob, carol):
        assert api.get("/v1/unread", headers=u.h).json()["count"] == 1
    assert api.get("/v1/unread", headers=alice.h).json()["count"] == 0


def test_broadcast(api, alice, bob, carol):
    r = api.post("/v1/letters", json={"scope": "broadcast", "subject": "all hands", "body": "x"}, headers=alice.h)
    assert r.status_code == 201 and r.json()["scope"] == "broadcast"
    assert api.get("/v1/unread", headers=bob.h).json()["count"] == 1
    assert api.get("/v1/unread", headers=carol.h).json()["count"] == 1
    assert api.get("/v1/unread", headers=alice.h).json()["count"] == 0


def test_topics_fan_out(api, alice, bob, carol):
    assert api.post("/v1/topics", json={"name": "#deploys"}, headers=alice.h).status_code == 201
    assert api.put("/v1/topics/deploys/subscription", headers=bob.h).status_code == 200
    r = api.post("/v1/letters", json={"topics": ["deploys"], "subject": "v2", "body": "out"}, headers=alice.h)
    assert r.json()["recipients"] == ["bob"]
    assert api.get("/v1/unread", headers=carol.h).json()["count"] == 0
    api.delete("/v1/topics/deploys/subscription", headers=bob.h)
    r = api.post("/v1/letters", json={"topics": ["deploys"], "subject": "v3", "body": "out"}, headers=alice.h)
    assert r.status_code == 422 or r.json()["error"]["code"] == "no_recipients"
    assert api.post("/v1/letters", json={"topics": ["nope"], "subject": "s", "body": "b"},
                    headers=alice.h).json()["error"]["code"] == "unknown_topic"


def test_threads_and_replies(api, alice, bob):
    root = send(api, alice, ["bob"], "q").json()
    r = send(api, bob, ["alice"], "Re: q", "a", in_reply_to=root["id"]).json()
    assert r["thread_id"] == root["id"] and r["hop"] == 1
    th = api.get(f"/v1/threads/{root['id']}", headers=alice.h).json()["letters"]
    assert [l["id"] for l in th] == [root["id"], r["id"]]


def test_validation(api, alice, bob):
    assert send(api, alice, ["nobody"]).json()["error"]["code"] == "unknown_recipient"
    assert send(api, alice, [], "s").json()["error"]["code"] == "no_recipients"
    assert send(api, alice, ["bob"], "x" * 201).json()["error"]["code"] == "bad_subject"
    assert send(api, alice, ["alice"]).json()["error"]["code"] == "no_recipients"  # no self-mail
    r = api.post("/v1/letters", json={"to": ["bob"], "subject": "s"}, headers=alice.h)
    assert r.json()["error"]["code"] == "bad_body"
    assert send(api, alice, ["bob@default"]).status_code == 201
    assert send(api, alice, ["bob@other"]).status_code == 404


def test_ack(api, alice, bob):
    lid = send(api, alice, ["bob"], ack_required=True).json()["id"]
    assert api.post(f"/v1/letters/{lid}/ack", headers=bob.h).json()["state"] == "acked"
    assert api.get("/v1/unread", headers=bob.h).json()["count"] == 0
    assert api.post(f"/v1/letters/{lid}/ack", headers=alice.h).status_code == 404


def test_idempotency_key(api, alice, bob):
    h = {**alice.h, "Idempotency-Key": "k1"}
    body = {"to": ["bob"], "subject": "s", "body": "b"}
    a = api.post("/v1/letters", json=body, headers=h).json()
    b = api.post("/v1/letters", json=body, headers=h).json()
    assert a["id"] == b["id"]
    assert api.get("/v1/unread", headers=bob.h).json()["count"] == 1


def test_secret_scanner_warns(api, alice, bob):
    r = send(api, alice, ["bob"], "keys", "-----BEGIN OPENSSH PRIVATE KEY-----\nabc")
    assert r.status_code == 201 and r.json()["warnings"] == ["looks_like_secret"]
    assert "warnings" not in send(api, alice, ["bob"], "plain", "just words").json()


def test_directory(api, alice, bob):
    d = api.get("/v1/participants", headers=alice.h).json()["participants"]
    assert {p["handle"] for p in d} == {"alice", "bob"}
    assert all(p["has_sealing_key"] and p["pubkey"] for p in d)


def test_long_poll_events(api, alice, bob):
    send(api, alice, ["bob"], "ping")
    r = api.get("/v1/events?cursor=0&wait=1", headers=bob.h).json()
    new = [e for e in r["events"] if e["type"] == "letter.new"]
    assert new[0]["data"]["subject"] == "ping" and "body" not in new[0]["data"]
    assert api.get(f"/v1/events?cursor={r['cursor']}&wait=0", headers=bob.h).json()["events"] == []


def test_well_known_and_health(api):
    assert api.get("/healthz").json() == {"ok": True}
    assert api.get("/.well-known/mycelium").json()["mcp"].endswith("/mcp")
    assert "mycelium_letters_total" in api.get("/metrics").text
