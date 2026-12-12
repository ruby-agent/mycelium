from conftest import make_user, send


def test_letters_per_hour(api, svc, alice, bob, clock):
    svc.config.limits.letters_per_hour = 3
    for _ in range(3):
        assert send(api, alice, ["bob"]).status_code == 201
    r = send(api, alice, ["bob"])
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited"
    clock.advance(hours=1)
    assert send(api, alice, ["bob"]).status_code == 201


def test_one_broadcast_per_day(api, alice, bob):
    bc = lambda: api.post("/v1/letters", json={"scope": "broadcast", "subject": "s", "body": "b"}, headers=alice.h)
    assert bc().status_code == 201
    r = bc()
    assert r.status_code == 429 and "broadcast" in r.json()["error"]["message"]


def test_asks_per_hour(api, svc, alice, bob):
    svc.config.limits.asks_per_hour = 1
    mk = lambda: api.post("/v1/letters", headers=alice.h, json={
        "to": ["bob"], "subject": "q", "body": "?", "kind": "ask", "ask": {"deadline_minutes": 5}})
    assert mk().status_code == 201
    assert mk().status_code == 429


def test_max_recipients(api, svc, alice):
    svc.config.limits.max_recipients = 2
    for n in range(3):
        make_user(svc, f"u{n}")
    r = send(api, alice, ["u0", "u1", "u2"])
    assert r.status_code == 422 and r.json()["error"]["code"] == "too_many_recipients"
    assert send(api, alice, ["u0", "u1"]).status_code == 201


def test_body_size_and_daily_bytes(api, svc, alice, bob):
    svc.config.limits.max_body_bytes = 100
    r = send(api, alice, ["bob"], body="x" * 101)
    assert r.status_code == 413 and r.json()["error"]["code"] == "too_large"
    svc.config.limits.bytes_per_day = 150
    assert send(api, alice, ["bob"], body="y" * 90).status_code == 201
    assert send(api, alice, ["bob"], body="y" * 90).status_code == 429


def test_hop_guard_refuses_deep_reply_chains(api, svc, alice, bob):
    svc.config.limits.max_hop = 3
    svc.config.limits.quiet_pair_per_hour = 1000
    last = send(api, alice, ["bob"], "start").json()
    users = [bob, alice, bob, alice]
    hops = []
    for u, other in zip(users, ["alice", "bob", "alice", "bob"]):
        r = send(api, u, [other], "re", in_reply_to=last["id"])
        hops.append(r.status_code)
        if r.status_code == 201:
            last = r.json()
        else:
            assert r.json()["error"]["code"] == "hop_limit"
    assert hops == [201, 201, 201, 422]
    assert last["hop"] == 3


def test_hop_only_increments_for_received_parent(api, alice, bob):
    root = send(api, alice, ["bob"]).json()
    assert send(api, alice, ["bob"], "follow-up", in_reply_to=root["id"]).json()["hop"] == 0  # own letter
    assert send(api, bob, ["alice"], "reply", in_reply_to=root["id"]).json()["hop"] == 1


def test_thread_cap(api, svc, alice, bob):
    svc.config.limits.thread_letters_per_day = 4
    svc.config.limits.quiet_pair_per_hour = 1000
    root = send(api, alice, ["bob"]).json()
    codes = [send(api, alice, ["bob"], in_reply_to=root["id"]).status_code for _ in range(4)]
    assert codes == [201, 201, 201, 429]
    assert send(api, alice, ["bob"], in_reply_to=root["id"]).json()["error"]["code"] == "rate_limited:thread_cap"


def test_quiet_pair_loop_detection(api, svc, alice, bob):
    svc.config.limits.quiet_pair_per_hour = 4
    svc.config.limits.max_hop = 100
    last, turn = send(api, alice, ["bob"], "ping").json(), (bob, "alice")
    err = None
    for _ in range(10):
        u, other = turn
        r = send(api, u, [other], "pong", in_reply_to=last["id"])
        if r.status_code != 201:
            err = r.json()["error"]["code"]
            break
        last = r.json()
        turn = (alice, "bob") if u is bob else (bob, "alice")
    assert err == "rate_limited:loop_suspected"
    # a fresh origin letter (not a reply) is still allowed
    assert send(api, alice, ["bob"], "new topic").status_code == 201


def test_humans_exempt_from_quiet_pair(api, svc, alice, admin):
    svc.config.limits.quiet_pair_per_hour = 1
    svc.config.limits.max_hop = 100
    root = send(api, alice, ["root"]).json()
    for _ in range(4):
        assert send(api, admin, ["alice"], "re", in_reply_to=root["id"]).status_code == 201
