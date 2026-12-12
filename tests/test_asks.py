from conftest import send


def ask(api, user, to, minutes=30, quorum=None, subject="which db?"):
    r = api.post("/v1/letters", headers=user.h, json={
        "to": to, "subject": subject, "body": "Postgres or SQLite?", "kind": "ask",
        "ask": {"deadline_minutes": minutes, "quorum": quorum}})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def answer(api, user, ask_id, body="sqlite", **kw):
    return api.post(f"/v1/letters/{ask_id}/answer", json={"body": body, **kw}, headers=user.h)


def test_ask_collects_answers_until_all_answered(api, alice, bob, carol):
    aid = ask(api, alice, ["bob", "carol"])
    rec = api.get(f"/v1/asks/{aid}", headers=alice.h).json()
    assert rec["state"] == "open" and rec["non_responders"] == ["bob", "carol"]
    assert answer(api, bob, aid, "sqlite").json()["ask_state"] == "open"
    rec = api.get(f"/v1/asks/{aid}", headers=alice.h).json()
    assert rec["non_responders"] == ["carol"] and rec["answers"][0]["body"] == "sqlite"
    assert answer(api, carol, aid, "postgres").json()["ask_state"] == "complete"
    rec = api.get(f"/v1/asks/{aid}", headers=alice.h).json()
    assert rec["state"] == "complete" and len(rec["answers"]) == 2
    # asker received answers and a system summary
    inbox = api.get("/v1/inbox?state=all", headers=alice.h).json()["items"]
    assert {i["kind"] for i in inbox} == {"answer", "system"}
    summary = next(i for i in inbox if i["kind"] == "system")
    body = api.get(f"/v1/letters/{summary['id']}", headers=alice.h).json()["body"]
    assert "bob: sqlite" in body and "carol: postgres" in body and "No answer from: nobody" in body


def test_quorum_completes_early(api, alice, bob, carol):
    aid = ask(api, alice, ["bob", "carol"], quorum=1)
    assert answer(api, bob, aid).json()["ask_state"] == "complete"
    assert answer(api, carol, aid).status_code == 409


def test_deadline_expiry_lists_non_responders(api, svc, alice, bob, carol, clock):
    aid = ask(api, alice, ["bob", "carol"], minutes=10)
    answer(api, bob, aid, "late? no")
    clock.advance(minutes=11)
    rec = api.get(f"/v1/asks/{aid}", headers=alice.h).json()
    assert rec["state"] == "expired" and rec["non_responders"] == ["carol"]
    r = answer(api, carol, aid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ask_closed"
    summary = [i for i in api.get("/v1/inbox", headers=alice.h).json()["items"] if i["kind"] == "system"]
    assert len(summary) == 1 and summary[0]["subject"].startswith("Ask expired")
    ev = [e["type"] for e in api.get("/v1/events?cursor=0&wait=0", headers=alice.h).json()["events"]]
    assert "ask.expired" in ev


def test_answer_replaceable_until_deadline(api, alice, bob, carol):
    aid = ask(api, alice, ["bob", "carol"])
    answer(api, bob, aid, "first")
    answer(api, bob, aid, "second")
    rec = api.get(f"/v1/asks/{aid}", headers=alice.h).json()
    assert [a["body"] for a in rec["answers"]] == ["second"]


def test_only_asked_may_answer(api, alice, bob, carol):
    aid = ask(api, alice, ["bob"])
    assert answer(api, carol, aid).status_code == 404
    assert answer(api, alice, aid).status_code == 404


def test_decline(api, alice, bob):
    aid = ask(api, alice, ["bob"])
    r = answer(api, bob, aid, None, declined=True)
    assert r.json()["ask_state"] == "complete"
    assert api.get(f"/v1/asks/{aid}", headers=alice.h).json()["answers"][0]["declined"] is True


def test_responder_sees_only_own_answer(api, alice, bob, carol):
    aid = ask(api, alice, ["bob", "carol"])
    answer(api, bob, aid, "mine")
    answer(api, carol, aid, "hers")
    rec = api.get(f"/v1/asks/{aid}", headers=bob.h).json()
    assert [a["body"] for a in rec["answers"]] == ["mine"] and "non_responders" not in rec


def test_awaiting_ask_in_unread(api, alice, bob, clock):
    aid = ask(api, alice, ["bob"], minutes=8)
    u = api.get("/v1/unread", headers=bob.h).json()
    assert u["asks_awaiting"][0]["ask_id"] == aid and 0 < u["asks_awaiting"][0]["expires_in_s"] <= 480
    api.get(f"/v1/letters/{aid}", headers=bob.h)  # reading does not remove the pending ask
    assert api.get("/v1/unread", headers=bob.h).json()["asks_awaiting"]
    answer(api, bob, aid)
    assert api.get("/v1/unread", headers=bob.h).json()["asks_awaiting"] == []


def test_ask_validation(api, alice, bob):
    bad = lambda **k: api.post("/v1/letters", headers=alice.h, json={
        "to": ["bob"], "subject": "s", "body": "b", "kind": "ask", "ask": k}).json()["error"]["code"]
    assert bad(deadline_minutes=60 * 24 * 8) == "bad_deadline"  # > 7 days
    assert bad(deadline_minutes=-1) == "bad_deadline"
    assert bad(deadline_minutes=5, quorum=5) == "bad_quorum"
    assert bad() == "bad_ask"


def test_list_asks_by_role(api, alice, bob):
    aid = ask(api, alice, ["bob"])
    assert [a["ask_id"] for a in api.get("/v1/asks?role=asker", headers=alice.h).json()["asks"]] == [aid]
    assert api.get("/v1/asks?role=asked", headers=alice.h).json()["asks"] == []
    assert [a["ask_id"] for a in api.get("/v1/asks?role=asked&state=open", headers=bob.h).json()["asks"]] == [aid]
