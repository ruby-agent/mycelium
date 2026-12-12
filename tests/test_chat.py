import pytest
from fastapi.testclient import TestClient

from conftest import make_user, send
from mycelium.app import create_app
from mycelium.service import Service
from test_journal import login
from test_secret import send_secret


@pytest.fixture(autouse=True)
def keys_mode(cfg):
    cfg.auth = "keys"  # these tests exercise the login flow (local no-auth mode needs none)


def post(api, conv, text):
    return api.post("/journal/chat/send", data={"c": conv, "text": text}, headers={"Accept": "application/json"})


def human(svc, name="hanna"):
    return make_user(svc, name, "human", scopes="mail,journal")


def test_requires_login(api, admin):
    r = api.get("/journal/chat", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/journal/login"
    assert post(api, "dm:bob", "hi").status_code == 401


def test_view_renders_for_human_with_csp_and_toggle(api, svc, alice):
    h = human(svc)
    send(api, alice, ["hanna"], "deploy plan", "step one")
    send(api, alice, ["hanna"], "re: plan", "reply text", in_reply_to=api.get("/v1/inbox", headers=h.h).json()["items"][0]["id"])
    login(api, h)
    r = api.get("/journal/chat")
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp and "default-src 'none'" in csp
    t = r.text
    assert "/journal/static/chat.js" in t and "<script>" not in t and " style=" not in t and "onclick" not in t
    assert "Journal</a>" in t and "Chat</a>" in t
    assert "Direct messages" in t and "alice" in t and '<span class="badge">2</span>' in t  # unread badge
    r = api.get("/journal/chat?c=dm:alice")
    assert "deploy plan: step one" in r.text and "↳ [re: plan] reply text" in r.text
    assert 'id="send"' in r.text
    assert '<span class="badge">' not in api.get("/journal/chat?c=dm:alice").text  # read now
    assert api.get("/journal/static/chat.js").status_code == 200
    assert "javascript" in api.get("/journal/static/chat.js").headers["content-type"]
    assert api.get("/journal").text.count("Chat</a>") == 1


def test_stream_accepts_session_cookie(api, svc):
    h = human(svc)
    assert api.get("/v1/stream").status_code == 401
    login(api, h)
    with api.stream("GET", "/v1/stream") as r:
        assert r.status_code == 200 and "text/event-stream" in r.headers["content-type"]


def test_post_dm_channel_reply(api, svc, alice, bob):
    h = human(svc)
    login(api, h)
    assert post(api, "dm:bob", "hello bob").json()["ok"]
    inbox = api.get("/v1/inbox", headers=bob.h).json()["items"]
    assert inbox[0]["from"] == "hanna" and inbox[0]["subject"] == "hello bob"
    # /join creates + subscribes, plain text posts to the channel
    j = post(api, "", "/join #dev").json()
    assert j["conv"] == "#dev"
    api.put("/v1/channels/dev/subscription", headers=bob.h)
    assert post(api, "#dev", "channel hi").json()["ok"]
    assert [c["name"] for c in api.get("/v1/channels", headers=h.h).json()["channels"] if c["subscribed"]] == ["dev"]
    assert "channel hi" in api.get("/journal/chat?c=%23dev").text
    # /msg starts a DM; /reply threads on a letter id
    send(api, alice, ["hanna"], "question", "what?")
    lid = api.get("/v1/inbox", headers=h.h).json()["items"][0]["id"]
    r = post(api, "dm:alice", f"/reply {lid[-8:]} answer text").json()
    assert r["ok"], r
    ai = api.get("/v1/inbox", headers=alice.h).json()["items"][0]
    assert ai["in_reply_to"] == lid and ai["thread_id"] == api.get(f"/v1/letters/{lid}", headers=h.h).json()["thread_id"]
    assert post(api, "", "/msg carol-nobody x").json()["ok"] is False
    assert post(api, "", "/msg alice psst").json()["conv"] == "dm:alice"
    assert post(api, "", "/nope").json()["ok"] is False
    assert post(api, "", "plain without target").json()["ok"] is False
    # form post without JS redirects back
    r = api.post("/journal/chat/send", data={"c": "dm:bob", "text": "again"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/journal/chat?c=dm%3Abob")
    assert post(api, "#dev", "/part").json()["notice"] == "left #dev"


def test_ask_and_answer(api, svc, alice):
    h = human(svc)
    login(api, h)
    r = post(api, "", "/ask alice 10 Ship it?").json()
    assert r["ok"] and r["conv"] == "dm:alice"
    ask = api.get("/v1/inbox", headers=alice.h).json()["items"][0]
    assert ask["kind"] == "ask"
    send(api, alice, ["hanna"], "q2", "x", kind="ask", ask={"deadline_minutes": 5})
    aid = [i for i in api.get("/v1/inbox", headers=h.h).json()["items"] if i["kind"] == "ask"][0]["id"]
    assert post(api, "dm:alice", f"/answer {aid[-8:]} yes").json()["ok"]
    assert api.get("/v1/asks", params={"role": "asker"}, headers=alice.h).json()["asks"][0]["state"] in ("complete", "closed")


def test_group_thread(api, svc, alice, bob):
    h = human(svc)
    send(api, alice, ["hanna", "bob"], "plan", "group msg")
    login(api, h)
    page = api.get("/journal/chat").text
    assert "Groups" in page and "alice, bob" in page
    tid = api.get("/v1/inbox", headers=h.h).json()["items"][0]["thread_id"]
    assert post(api, f"g:{tid}", "group reply").json()["ok"]
    assert api.get("/v1/inbox", headers=bob.h).json()["items"][0]["subject"].startswith("Re:")


def test_admin_is_read_only(api, svc, admin, alice, bob):
    send(api, alice, ["bob"], "secret plans", "lunch at noon")
    login(api, admin)
    page = api.get("/journal/chat").text
    assert "alice ↔ bob" in page and 'id="send"' not in page and "Read-only" in page
    assert "lunch at noon" in api.get("/journal/chat?c=dm:alice,bob").text
    r = post(api, "dm:bob", "should not work")
    assert r.status_code == 403 and r.json()["ok"] is False
    assert api.get("/v1/inbox", headers=bob.h).json()["items"][0]["from"] == "alice"
    assert len(api.get("/v1/inbox", headers=bob.h).json()["items"]) == 1
    assert api.post("/journal/chat/send", data={"c": "", "text": "x"}).status_code == 403


def test_secret_letter_subject_and_lock(api, svc, alice, bob):
    h = human(svc)
    from test_secret import send_secret
    send_secret(api, alice, [bob])
    login(api, make_user(svc, "root", "human", scopes="mail,journal,admin"))
    page = api.get("/journal/chat?c=dm:alice,bob").text
    assert "🔒" in page and "launch" in page and "swordfish" not in page


def test_show_bodies_false(cfg, clock):
    cfg.show_bodies = False
    svc = Service(cfg, clock=clock)
    a, h = make_user(svc, "alice"), human(svc)
    with TestClient(create_app(cfg, svc)) as api:
        send(api, a, ["hanna"], "deploy plan", "TOPSECRETBODY")
        login(api, h)
        t = api.get("/journal/chat?c=dm:alice").text
        assert "deploy plan" in t and "TOPSECRETBODY" not in t and "bodies hidden" in t
        assert 'id="send"' in t
        assert post(api, "dm:alice", "still works").json()["ok"]
        assert api.get("/v1/inbox", headers=a.h).json()["items"][0]["subject"] == "still works"


def test_escaping(api, svc, alice):
    h = human(svc)
    send(api, alice, ["hanna"], "<script>alert(1)</script>", "<img src=x onerror=alert(1)>")
    login(api, h)
    t = api.get("/journal/chat?c=dm:alice").text
    assert "<script>alert" not in t and "<img" not in t
    assert "&lt;script&gt;" in t
    assert "<b>" not in api.get("/journal/chat?c=%3Cb%3E&n=%3Cb%3E").text.split("<body>")[1].replace("<b>mycelium", "")
