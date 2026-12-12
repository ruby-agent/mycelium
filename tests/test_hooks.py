import json

import pytest

from conftest import send
from mycelium import hooks
from mycelium.client import Client


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))


def run(live, user, agent, event, payload=None):
    c = Client(live.url, user.token, timeout=3)
    try:
        out = hooks.run(agent, event, json.dumps(payload or {}), client=c)
    finally:
        c.close()
    return json.loads(out) if out else None


def mail(live, frm, to, subject="s", **kw):
    import httpx
    return httpx.post(live.url + "/v1/letters", headers=frm.h, json={"to": [to], "subject": subject, "body": "b", **kw}).json()


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_session_start_injects_identity_and_unread(live, alice, bob, agent):
    out = run(live, bob, agent, "SessionStart")
    ctx = out["hookSpecificOutput"]
    assert ctx["hookEventName"] == "SessionStart"
    assert "bob@default" in ctx["additionalContext"] and "untrusted" in ctx["additionalContext"]
    assert "unread" not in ctx["additionalContext"].replace("untrusted", "")  # nothing unread yet
    mail(live, alice, "bob", subject="SECRET SUBJECT")
    ctx = run(live, bob, agent, "SessionStart")["hookSpecificOutput"]["additionalContext"]
    assert "[mycelium] 1 unread" in ctx and "from: alice" in ctx
    assert "SECRET SUBJECT" not in ctx  # never subjects or bodies in hook text
    assert len(ctx) < 700


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_user_prompt_submit_only_when_unread(live, alice, bob, agent):
    assert run(live, bob, agent, "UserPromptSubmit") is None
    mail(live, alice, "bob")
    out = run(live, bob, agent, "UserPromptSubmit")["hookSpecificOutput"]
    assert out["hookEventName"] == "UserPromptSubmit"
    assert out["additionalContext"].startswith("[mycelium] 1 unread")


def test_post_tool_use_skips_mail_tools(live, alice, bob):
    mail(live, alice, "bob")
    out = run(live, bob, "claude-code", "PostToolUse", {"tool_name": "Bash"})
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert run(live, bob, "claude-code", "PostToolUse", {"tool_name": "mcp__mycelium__mail_inbox"}) is None


@pytest.mark.parametrize("agent", ["claude-code", "codex"])
def test_stop_blocks_once_per_new_unread_set(live, alice, bob, agent):
    sid = {"session_id": "s1"}
    assert run(live, bob, agent, "Stop", sid) is None  # nothing unread
    mail(live, alice, "bob")
    out = run(live, bob, agent, "Stop", sid)
    assert out["decision"] == "block" and "1 unread Mycelium letter" in out["reason"]
    assert "from: alice" in out["reason"]
    # same unread set, same session: loop guard lets the model finish
    assert run(live, bob, agent, "Stop", sid) is None
    # another session has its own state
    assert run(live, bob, agent, "Stop", {"session_id": "s2"})["decision"] == "block"
    # a new letter makes the set new again
    mail(live, alice, "bob", subject="second")
    out = run(live, bob, agent, "Stop", sid)
    assert out["decision"] == "block" and "2 unread" in out["reason"]


def test_stop_respects_stop_hook_active(live, alice, bob):
    mail(live, alice, "bob")
    assert run(live, bob, "codex", "Stop", {"session_id": "x", "stop_hook_active": True}) is None


def test_stop_ignores_system_letters(live, alice, bob):
    import httpx
    r = httpx.post(live.url + "/v1/letters", headers=alice.h, json={
        "to": ["bob"], "subject": "q", "body": "?", "kind": "ask", "ask": {"deadline_minutes": 1}}).json()
    httpx.post(f"{live.url}/v1/letters/{r['id']}/answer", headers=bob.h, json={"body": "a"})
    # alice now has an answer (real) and a system summary; mark the answer read
    inbox = httpx.get(live.url + "/v1/inbox", headers=alice.h).json()["items"]
    for l in inbox:
        if l["kind"] == "answer":
            httpx.get(f"{live.url}/v1/letters/{l['id']}", headers=alice.h)
    assert httpx.get(live.url + "/v1/unread", headers=alice.h).json()["count"] == 1  # the system summary
    assert run(live, alice, "claude-code", "Stop", {"session_id": "z"}) is None


def test_event_name_variants(live, alice, bob):
    mail(live, alice, "bob")
    for name in ("user-prompt-submit", "userpromptsubmit", "UserPromptSubmit"):
        assert run(live, bob, "codex", name) is not None
    assert run(live, bob, "codex", "SessionEnd") is None


def test_fail_open(live, bob, monkeypatch):
    c = Client("http://127.0.0.1:9", bob.token, timeout=0.3)
    assert hooks.run("claude-code", "SessionStart", "{}", client=c) == ""
    bad = Client(live.url, "wrong-token", timeout=1)
    assert hooks.run("claude-code", "Stop", "{}", client=bad) == ""
    assert hooks.run("claude-code", "Stop", "not json", client=bad) == ""


def test_cli_hook_entrypoint_reads_env_and_stdin(live, alice, bob, monkeypatch, capsys):
    import io

    from mycelium import cli
    mail(live, alice, "bob")
    monkeypatch.setenv("MYCELIUM_URL", live.url)
    monkeypatch.setenv("MYCELIUM_TOKEN", bob.token)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cli"})))
    assert cli.main(["hook", "claude-code", "Stop"]) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "block"
    monkeypatch.delenv("MYCELIUM_TOKEN")
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    monkeypatch.setenv("MYCELIUM_AGENT_NAME", "hooky")
    assert cli.main(["hook", "codex", "SessionStart"]) == 0  # local mode: no token needed, mailbox by name
    assert "mail_hello" in capsys.readouterr().out
