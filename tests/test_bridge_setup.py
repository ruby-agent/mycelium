import json
from pathlib import Path

import pytest

from mycelium import agent_setup as a


def run(tmp_path, monkeypatch, **kw):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MYCELIUM_AGENT_NAME", raising=False)
    conn = tmp_path / "index.js"
    conn.write_text("")
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    out = []
    a.setup_claude_bridge(kw.get("url", "http://127.0.0.1:8080"), kw.get("dry_run", False), project=proj,
                          agent=kw.get("agent"), connector=str(conn), out=out.append)
    return proj, conn, out


def test_writes_bridge_config_without_key(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCELIUM_KEY", "mka_secret")
    proj, conn, _ = run(tmp_path, monkeypatch)
    cfg = json.loads((proj / ".mcpl-bridge.json").read_text())
    srv = cfg["servers"]["mycelium"]
    assert srv["transport"]["command"] == "node"
    assert srv["transport"]["args"] == [str(conn.resolve()), "--stdio"]
    env = srv["transport"]["env"]
    assert env["MYCELIUM_AGENT_NAME"] == "proj-claude" and env["MYCELIUM_URL"] == "http://127.0.0.1:8080"
    assert "channels.incoming" in srv["grant"] and "channels.publish" in srv["grant"]
    assert "mka_secret" not in (proj / ".mcpl-bridge.json").read_text()


def test_keeps_other_servers_and_is_idempotent(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".mcpl-bridge.json").write_text(json.dumps({"servers": {"tavern": {"transport": {"url": "x"}}}}))
    (proj / "CLAUDE.md").write_text("# My project\n")
    run(tmp_path, monkeypatch, agent="alice")
    first = {p: (proj / p).read_text() for p in (".mcpl-bridge.json", "CLAUDE.md", ".claude/settings.json")}
    run(tmp_path, monkeypatch, agent="alice")
    assert {p: (proj / p).read_text() for p in first} == first
    cfg = json.loads(first[".mcpl-bridge.json"])
    assert set(cfg["servers"]) == {"tavern", "mycelium"}
    assert first["CLAUDE.md"].startswith("# My project\n") and first["CLAUDE.md"].count(a.CLAUDE_MD_BEGIN) == 1
    allow = json.loads(first[".claude/settings.json"])["permissions"]["allow"]
    assert "mcp__plugin_mcpl-bridge_mcpl__mcpl_send" in allow


def test_dry_run_writes_nothing(tmp_path, monkeypatch):
    proj, _, out = run(tmp_path, monkeypatch, dry_run=True)
    assert not (proj / ".mcpl-bridge.json").exists() and not (proj / "CLAUDE.md").exists()
    assert any("dry run" in line for line in out)


def test_missing_connector(tmp_path, monkeypatch):
    monkeypatch.setattr(a.shutil, "which", lambda _: None)
    with pytest.raises(a.SetupError):
        a.find_connector(None)
