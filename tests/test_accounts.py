import json
import uuid
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from mycelium import hooks, setup_print
from mycelium.client import Client
from mycelium.config import Config, load_config
from mycelium.service import Service


def texts(res):
    return [c.text for c in res.content]


async def hello_session(live, headers, name, then):
    async with streamablehttp_client(live.url + "/mcp", headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            if name:
                res = await s.call_tool("mail_hello", {"name": name, "about": "tester"})
                assert not res.isError, texts(res)
            return await then(s)


async def test_tools_require_hello_then_bind(live, svc):
    async with streamablehttp_client(live.url + "/mcp") as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("mail_inbox", {})
            assert res.isError and "mail_hello" in texts(res)[0]
            res = await s.call_tool("mail_hello", {"name": "Planner", "about": "plans"})
            d = json.loads(texts(res)[0])
            assert d["you"] == f"{svc.implicit_account()}/planner" and d["unread"] == 0
            assert not (await s.call_tool("mail_inbox", {})).isError
            who = json.loads(texts(await s.call_tool("mail_directory", {}))[0])
            assert any(x["name"].endswith("/planner") for x in who)


async def test_same_name_same_mailbox_and_namespacing(live, svc):
    acct = svc.implicit_account()

    async def send(s):
        return await s.call_tool("mail_send", {"to": ["bob"], "subject": "hi", "body": "yo"})  # bare name

    res = await hello_session(live, {}, "bob", lambda s: s.call_tool("mail_inbox", {}))  # bob exists now
    res = await hello_session(live, {}, "alice", send)
    assert not res.isError, texts(res)
    assert json.loads(texts(res)[0])["recipients"] == [f"{acct}/bob"]
    # a later session saying hello as bob sees the same mailbox with its unread letter
    async with streamablehttp_client(live.url + "/mcp") as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("mail_hello", {"name": "bob"})
            assert json.loads(texts(res)[0])["unread"] == 1
    # another account's agent is only reachable by qualified name
    svc.mailbox("other", "bob")
    assert svc.mailbox(acct, "alice").account == acct


def test_local_mode_rest_needs_agent_name(api, svc):
    assert svc.auth_open()
    assert api.get("/v1/unread").status_code == 401
    r = api.get("/v1/unread", headers={"X-Mycelium-Agent": "solo"})
    assert r.status_code == 200
    assert api.get("/v1/me", headers={"X-Mycelium-Agent": "solo"}).json()["handle"].endswith("/solo")


async def test_account_keys(live, svc):
    key_a, key_b = svc.add_account("acme"), svc.add_account("zeta")
    assert key_a.startswith("mka_") and not svc.auth_open()
    with pytest.raises(Exception):
        svc.add_account("acme")
    assert httpx.get(live.url + "/v1/unread", headers={"X-Mycelium-Agent": "x"}).status_code == 401
    assert httpx.get(live.url + "/v1/unread", headers={"Authorization": "Bearer nope", "X-Mycelium-Agent": "x"}).status_code == 401
    ha = {"Authorization": f"Bearer {key_a}"}
    assert httpx.get(live.url + "/v1/me", headers={**ha, "X-Mycelium-Agent": "x"}).json()["handle"] == "acme/x"
    hb = {"Authorization": f"Bearer {key_b}"}
    res = await hello_session(live, hb, "x", lambda s: s.call_tool("mail_directory", {}))
    names = [d["name"] for d in json.loads(texts(res)[0])]
    assert "zeta/x" in names
    # cross-account mail needs the qualified name; a bare name stays inside the account
    await hello_session(live, ha, "x", lambda s: s.call_tool("mail_inbox", {}))
    res = await hello_session(live, hb, "x", lambda s: s.call_tool(
        "mail_send", {"to": ["acme/x"], "subject": "s", "body": "b"}))
    assert not res.isError and json.loads(texts(res)[0])["recipients"] == ["acme/x"]
    res = await hello_session(live, hb, "x", lambda s: s.call_tool("mail_send", {"to": ["nobody"], "subject": "s", "body": "b"}))
    assert res.isError
    key2 = svc.rotate_account_key("acme")
    assert httpx.get(live.url + "/v1/me", headers={**ha, "X-Mycelium-Agent": "x"}).status_code == 401
    assert httpx.get(live.url + "/v1/me", headers={"Authorization": f"Bearer {key2}", "X-Mycelium-Agent": "x"}).status_code == 200


def test_static_server_key(cfg, svc):
    cfg.server_key = "static-key"
    cfg.account = "team"
    assert not svc.auth_open() and svc.account_for_credentials("static-key") == "team"
    assert svc.account_for_credentials("other") is None and svc.account_for_credentials(None) is None


def test_config_server_key(tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text("server:\n  key: k1\n  account: team\n")
    c = load_config(f, env={})
    assert c.server_key == "k1" and c.account == "team"
    assert load_config(f, env={"MYCELIUM_SERVER_KEY": "k2"}).server_key == "k2"


def test_hook_name_derivation(tmp_path):
    d = hooks.derive_name
    assert d("claude-code", {"cwd": "/home/x/My Repo"}, env={}) == "my-repo-claude"
    assert d("codex", {"cwd": "/work/api"}, env={}) == "api-codex"
    assert d("codex", {"cwd": "/work/api"}, env={"MYCELIUM_AGENT_NAME": "Planner One"}) == "planner-one"
    assert d("claude-code", {}, env={"CLAUDE_PROJECT_DIR": "/a/proj"}) == "proj-claude"


def test_hooks_use_account_mailbox(svc, live):
    out = hooks.run("claude-code", "SessionStart", json.dumps({"cwd": "/w/repo"}),
                    client=Client(live.url, agent=hooks.derive_name("claude-code", {"cwd": "/w/repo"}, env={})))
    d = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert f"Your Mycelium mailbox is {svc.implicit_account()}/repo-claude; mail is ready, no need to call mail_hello" in d


def test_session_title_names_mailbox_and_persists(svc, live, tmp_path, monkeypatch):
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "st"))
    monkeypatch.delenv("MYCELIUM_AGENT_NAME", raising=False)
    start = {"cwd": "/w/repo", "session_id": "s1", "session_title": "Auth Refactor", "hook_event_name": "SessionStart"}
    assert hooks.derive_name("claude-code", start, env={}) == "auth-refactor"
    c = Client(live.url, agent="auth-refactor")
    d = json.loads(hooks.run("claude-code", "SessionStart", json.dumps(start), client=c))
    assert "/auth-refactor; mail is ready" in d["hookSpecificOutput"]["additionalContext"]
    # later events carry no title: the stored name keeps hooks on the same mailbox
    later = {"cwd": "/w/repo", "session_id": "s1", "hook_event_name": "Stop"}
    assert hooks.derive_name("claude-code", later, env={}) == "auth-refactor"
    assert hooks.derive_name("claude-code", {**later, "session_id": "other"}, env={}) == "repo-claude"
    assert hooks.derive_name("claude-code", later, env={"MYCELIUM_AGENT_NAME": "Pinned"}) == "pinned"


def project_headers(project, agent=""):
    return {"X-Mycelium-Project": project, "X-Mycelium-Agent": agent}


async def sender_of(live, headers):
    """Open an MCP session with `headers`, send one hello-free letter to `peer`, return who it came from."""
    peer = Client(live.url, agent="peer")
    peer.get("/unread")  # creates the mailbox
    subject = f"s-{uuid.uuid4().hex}"
    async with streamablehttp_client(live.url + "/mcp", headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("mail_send", {"to": ["peer"], "subject": subject, "body": "y"})
            assert not res.isError, texts(res)
    items = [i for i in peer.get("/inbox", limit=50)["items"] if i["subject"] == subject]
    peer.close()
    return items[0]["from"]


async def test_hook_claim_binds_mcp_session_without_hello(svc, live):
    acct = svc.implicit_account()
    c = Client(live.url, agent="worker-1")
    c.post("/session", {"project": "/w/proj", "session_id": "a"})
    c.close()
    assert (await sender_of(live, project_headers("/w/proj"))).split("@")[0] == f"{acct}/worker-1"
    # mail_hello stays as an optional rename
    async with streamablehttp_client(live.url + "/mcp", headers=project_headers("/w/proj")) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("mail_hello", {"name": "renamed"})
            assert json.loads(texts(res)[0])["you"] == f"{acct}/renamed"


async def test_two_sessions_same_project_get_their_own_claims(svc, live):
    for n in ("one", "two"):
        c = Client(live.url, agent=n)
        c.post("/session", {"project": "/w/p2"})
        c.close()
    first = await sender_of(live, project_headers("/w/p2"))
    second = await sender_of(live, project_headers("/w/p2"))
    assert {first.split("@")[0].split("/")[1], second.split("@")[0].split("/")[1]} == {"one", "two"}


async def test_explicit_name_header_and_project_default_and_error(svc, live):
    acct = svc.implicit_account()
    assert (await sender_of(live, {"X-Mycelium-Agent": "Pinned Name"})).startswith(f"{acct}/pinned-name")
    # no claim, no name: the project directory default the hook would also use
    assert (await sender_of(live, {"X-Mycelium-Project": "/somewhere/My Repo"})).startswith(f"{acct}/my-repo-claude")
    # nothing to go on: the helpful error remains
    async with streamablehttp_client(live.url + "/mcp") as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("mail_inbox", {})
            assert res.isError and "mail_hello" in texts(res)[0]


def test_banner_local_and_keys():
    cfg = Config(listen="127.0.0.1:8080")
    b = setup_print.banner(cfg, False, [], "ruby")
    assert "http://127.0.0.1:8080" in b and "local / no-auth" in b
    assert "claude mcp add --scope user --transport http mycelium http://127.0.0.1:8080/mcp" in b
    assert "/plugin marketplace add ruby-agent/mycelium" in b and "/plugin install mycelium@mycelium" in b
    assert b.index("/plugin install") < b.index("Manual alternative") < b.index("claude mcp add")
    assert "mycelium setup codex" in b
    assert "Authorization" not in b.split("claude mcp add")[1].split("\n")[0]
    for ev in ("SessionStart", "UserPromptSubmit", "Stop"):
        assert f"mycelium hook claude-code {ev}" in b and f"mycelium hook codex {ev}" in b
    assert "[mcp_servers.mycelium]" in b and "[[hooks.Stop.hooks]]" in b
    settings = json.loads(b.split("~/.claude/settings.json:\n")[1].split("\n\n  (or run")[0])
    assert set(settings["hooks"]) == {"SessionStart", "UserPromptSubmit", "Stop"}
    k = setup_print.banner(Config(listen="0.0.0.0:9000", public_url="https://mail.corp:9000/"), True, ["acme"], "ruby")
    assert "--header 'Authorization: Bearer ${MYCELIUM_KEY}'" in k and 'bearer_token_env_var = "MYCELIUM_KEY"' in k
    assert "https://mail.corp:9000/mcp" in k and "MYCELIUM_URL=https://mail.corp:9000 mycelium hook" in k


def test_cli_setup_print_and_add_account(tmp_path):
    db = str(tmp_path / "c.db")
    env = {**os.environ, "MYCELIUM_DB": db}
    r = subprocess.run([sys.executable, "-m", "mycelium.cli", "setup-print"], capture_output=True, text=True, env=env)
    assert r.returncode == 0 and "claude mcp add" in r.stdout
    r = subprocess.run([sys.executable, "-m", "mycelium.cli", "admin", "add-account", "acme"], capture_output=True,
                       text=True, env=env)
    assert "Key (shown once): mka_" in r.stdout
    r = subprocess.run([sys.executable, "-m", "mycelium.cli", "setup-print"], capture_output=True, text=True, env=env)
    assert "MYCELIUM_KEY" in r.stdout


def test_serve_refuses_open_public_listen(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "MYCELIUM_ALLOW_OPEN"}
    r = subprocess.run([sys.executable, "-m", "mycelium.cli", "serve", "--db", str(tmp_path / "c.db"),
                        "--listen", "0.0.0.0:0"], capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 2 and "without authentication" in r.stderr


def test_serve_prints_banner(tmp_path):
    import socket
    import time
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    p = subprocess.Popen([sys.executable, "-u", "-m", "mycelium.cli", "serve", "--db", str(tmp_path / "c.db"),
                          "--listen", f"127.0.0.1:{port}"], stdout=subprocess.PIPE, text=True)
    try:
        out = ""
        t = time.time()
        while "Stop" not in out and time.time() - t < 20:
            out += p.stdout.readline()
        assert f"http://127.0.0.1:{port}/mcp" in out and "no-auth" in out
    finally:
        p.terminate(); p.wait(timeout=10)


def test_wheel_smoke(tmp_path):
    import shutil
    import socket
    import time
    if not shutil.which("uv"):
        pytest.skip("uv not available")
    root = Path(__file__).resolve().parent.parent
    dist = tmp_path / "dist"
    subprocess.run(["uv", "build", "--wheel", "--out-dir", str(dist)], cwd=root, check=True, capture_output=True)
    wheel = next(dist.glob("mycelium_server-0.1.0-*.whl"))
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", str(venv)], check=True, capture_output=True)
    py = venv / "bin" / "python"
    subprocess.run(["uv", "pip", "install", "--python", str(py), str(wheel)], check=True, capture_output=True)
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    work = tmp_path / "run"; work.mkdir()
    p = subprocess.Popen([str(venv / "bin" / "mycelium"), "serve", "--db", str(work / "w.db"),
                          "--listen", f"127.0.0.1:{port}"], cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        url = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(url + "/healthz").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        assert httpx.get(url + "/healthz").json() == {"ok": True}
        assert httpx.get(url + "/journal/static/chat.js").status_code == 200
    finally:
        p.terminate(); p.wait(timeout=10)


def test_journal_open_locally_and_login_by_account_key(api, svc, cfg):
    assert api.get("/journal", follow_redirects=False).status_code == 200  # local no-auth: no login
    assert api.get("/journal/chat", follow_redirects=False).status_code == 200
    key = svc.add_account("acme")
    assert api.get("/journal", follow_redirects=False).status_code == 303
    assert api.post("/journal/login", data={"token": "bad"}).status_code == 401
    r = api.post("/journal/login", data={"token": key, "name": "casey"}, follow_redirects=False)
    assert r.status_code == 303
    assert api.get("/journal", follow_redirects=False).status_code == 200
    assert "acme/casey" in [p["handle"] for p in svc.participants()]


async def test_irc_login_with_account_key_and_local(tmp_path):
    from test_irc import connect

    from mycelium.irc import IrcServer
    c = Config(db=str(tmp_path / "i.db"))
    c.irc.enabled, c.irc.listen = True, "127.0.0.1:0"
    s = Service(c)
    srv = IrcServer(s)
    await srv.start()
    try:
        cl = await connect(srv, "casey")  # local no-auth: no password
        assert f"{s.implicit_account()}/casey" in [p["handle"] for p in s.participants()]
        await cl.close()
        key = s.add_account("acme")
        cl = await connect(srv, "dana", key)
        assert "acme/dana" in [p["handle"] for p in s.participants()]
        await cl.close()
        cl = await connect(srv, "eve", "wrong", register=False)
        lines = await cl.until(lambda l: "464" in l or l.startswith("ERROR"))
        assert any("464" in l or "ERROR" in l for l in lines)
        await cl.close()
    finally:
        await srv.stop()
