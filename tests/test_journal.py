import pytest
from fastapi.testclient import TestClient

from conftest import send
from mycelium.app import create_app
from mycelium.service import Service
from test_secret import send_secret


@pytest.fixture(autouse=True)
def keys_mode(cfg):
    cfg.auth = "keys"  # these tests exercise the login flow (local no-auth mode needs none)


def login(api, user):
    r = api.post("/journal/login", data={"token": user.token}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r


def test_journal_requires_login(api, admin, alice):
    r = api.get("/journal", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/journal/login"
    assert api.post("/journal/login", data={"token": "bad"}).status_code == 401
    # a mail-only token has no journal scope
    assert api.post("/journal/login", data={"token": alice.token}).status_code == 403
    r = login(api, admin)
    assert "httponly" in r.headers["set-cookie"].lower() and "samesite=strict" in r.headers["set-cookie"].lower()
    assert api.get("/journal").status_code == 200


def test_forged_cookie_rejected(api, admin):
    api.cookies.set("mycelium_journal", "x.9999999999.deadbeef", path="/journal")
    assert api.get("/journal", follow_redirects=False).status_code == 303


def test_bodies_shown_by_default(api, admin, alice, bob):
    send(api, alice, ["bob"], "deploy plan", "step **one**: freeze main")
    login(api, admin)
    page = api.get("/journal").text
    assert "deploy plan" in page and "alice → bob" in page
    assert "step <strong>one</strong>: freeze main" in page
    assert "no-store" in api.get("/journal").headers["cache-control"]
    assert "script-src" not in api.get("/journal").headers["content-security-policy"]  # default-src 'none'
    assert "<script" not in page


def test_show_bodies_false_hides_bodies(cfg, clock):
    cfg.show_bodies = False
    svc = Service(cfg, clock=clock)
    from conftest import make_user
    a, b, root = make_user(svc, "alice"), make_user(svc, "bob"), make_user(svc, "root", "human")
    with TestClient(create_app(cfg, svc)) as api:
        send(api, a, ["bob"], "deploy plan", "TOPSECRETBODY-visible-nowhere")
        login(api, root)
        page = api.get("/journal").text
        assert "deploy plan" in page and "alice → bob" in page
        assert "TOPSECRETBODY" not in page
        assert "TOPSECRETBODY" not in api.get("/journal?q=TOPSECRET").text  # search ignores hidden bodies
        assert "TOPSECRETBODY" not in str(api.get("/v1/journal/letters", headers=root.h).json())


def test_secret_letter_shows_subject_and_lock_only(api, admin, alice, bob):
    send_secret(api, alice, [bob])
    login(api, admin)
    page = api.get("/journal").text
    assert "🔒" in page and "launch" in page and "see sealed body" in page
    assert "swordfish" not in page
    assert "sealed_body" not in str(api.get("/v1/journal/letters", headers=admin.h).json())


def test_html_is_escaped_and_links_hardened(api, admin, alice, bob):
    send(api, alice, ["bob"], "<script>alert(1)</script>",
         "<img src=x onerror=alert(2)> [click](javascript:alert(3)) [ok](https://example.com) ![i](https://evil/x.png)\x07")
    login(api, admin)
    page = api.get("/journal").text
    assert "<script>alert" not in page and "&lt;script&gt;" in page
    assert "<img" not in page and 'href="javascript' not in page  # raw HTML escaped, js: links not linked
    assert 'src="https://evil' not in page  # images are never rendered (no remote fetch)
    assert 'rel="noopener nofollow ugc"' in page and "\x07" not in page


def test_filters_by_participant_thread_kind(api, admin, alice, bob, carol):
    root = send(api, alice, ["bob"], "alpha-subject").json()
    send(api, bob, ["alice"], "reply-subject", in_reply_to=root["id"])
    send(api, carol, ["bob"], "gamma-subject")
    login(api, admin)
    p = api.get("/journal?participant=carol").text
    assert "gamma-subject" in p and "alpha-subject" not in p
    p = api.get(f"/journal?thread={root['id']}").text
    assert "alpha-subject" in p and "reply-subject" in p and "gamma-subject" not in p
    assert "gamma-subject" not in api.get("/journal?q=alpha").text
    assert "alpha-subject" in api.get("/journal?q=alpha").text
    assert "alpha-subject" not in api.get("/journal?kind=ask").text


def test_ask_card(api, admin, alice, bob, carol):
    r = api.post("/v1/letters", headers=alice.h, json={"to": ["bob", "carol"], "subject": "ship it?", "body": "?",
                                                        "kind": "ask", "ask": {"deadline_minutes": 30}}).json()
    api.post(f"/v1/letters/{r['id']}/answer", headers=bob.h, json={"body": "yes ship"})
    login(api, admin)
    page = api.get("/journal?kind=ask").text
    assert "ask open" in page and "answered: bob" in page and "waiting: carol" in page
    assert "yes ship" not in page.split("ask open")[1]  # plain answers listed only after close
    api.post(f"/v1/letters/{r['id']}/answer", headers=carol.h, json={"body": "ok go"})
    page = api.get("/journal?kind=ask").text
    assert "ask complete" in page and "yes ship" in page


def test_logout(api, admin):
    login(api, admin)
    api.post("/journal/logout")
    assert api.get("/journal", follow_redirects=False).status_code == 303
