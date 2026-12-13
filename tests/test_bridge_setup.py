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


def test_bridge_active_needs_config_and_flag(tmp_path, monkeypatch):
    from mycelium import watch
    proj = tmp_path / "p"
    proj.mkdir()
    env = {"HOME": str(tmp_path / "h"), "CLAUDE_PROJECT_DIR": str(proj), "CLAUDE_PID": "4242"}
    calls = []

    class R:
        def __init__(self, out):
            self.stdout = out

    monkeypatch.setattr(watch.subprocess if hasattr(watch, "subprocess") else __import__("subprocess"), "run",
                        lambda *a, **k: calls.append(a) or R("claude --dangerously-load-development-channels plugin:mcpl-bridge@mcpl-bridge-dev"))
    assert watch.bridge_active(env) is False            # no config
    (proj / ".mcpl-bridge.json").write_text(json.dumps({"servers": {"other": {}}}))
    assert watch.bridge_active(env) is False            # no mycelium server
    (proj / ".mcpl-bridge.json").write_text(json.dumps({"servers": {"mycelium": {}}}))
    assert watch.bridge_active(env) is True
    assert watch.bridge_active({**env, "CLAUDE_PID": ""}) is False   # unknown session: keep the watcher


def test_global_writes_user_config_and_launcher(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("MYCELIUM_KEY", "mka_secret")
    conn = tmp_path / "index.js"
    conn.write_text("")
    out = []
    monkeypatch.setenv("MYCELIUM_URL", "http://mail.example:8080")
    a.setup_claude_bridge_global(None, False, connector=str(conn), install=False, prompt=False, out=out.append)
    cfg = json.loads((home / ".claude" / "mcpl-bridge" / "config.json").read_text())
    assert "env" not in cfg["servers"]["mycelium"]["transport"]    # URL, key, name and cursor all come from the session
    env = json.loads((home / ".claude" / "settings.json").read_text())["env"]
    assert env == {"MYCELIUM_URL": "http://mail.example:8080", "MYCELIUM_KEY": "mka_secret"}
    assert "mka_secret" not in (home / ".claude" / "mcpl-bridge" / "config.json").read_text()
    assert a.CLAUDE_MD_BEGIN in (home / ".claude" / "CLAUDE.md").read_text()
    allow = json.loads((home / ".claude" / "settings.json").read_text())["permissions"]["allow"]
    assert "mcp__plugin_mcpl-bridge_mcpl__mcpl_send" in allow
    launcher = home / ".local" / "bin" / "claude-mycelium"
    assert launcher.read_text() == a.LAUNCHER and launcher.stat().st_mode & 0o111


def test_global_saves_login_and_session_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("MYCELIUM_URL", raising=False)
    monkeypatch.delenv("MYCELIUM_KEY", raising=False)
    cc = tmp_path / "client.json"
    monkeypatch.setenv("MYCELIUM_CLIENT_CONFIG", str(cc))
    conn = tmp_path / "index.js"
    conn.write_text("")
    a.setup_claude_bridge_global("http://mail.example:8793", False, connector=str(conn), install=False,
                                 key="mka_k1", prompt=False, out=lambda m: None)
    assert json.loads(cc.read_text()) == {"url": "http://mail.example:8793", "key": "mka_k1"}
    assert cc.stat().st_mode & 0o777 == 0o600
    settings = home / ".claude" / "settings.json"
    assert json.loads(settings.read_text())["env"] == {"MYCELIUM_URL": "http://mail.example:8793", "MYCELIUM_KEY": "mka_k1"}
    assert settings.stat().st_mode & 0o777 == 0o600
    bridge = (home / ".claude" / "mcpl-bridge" / "config.json").read_text()
    assert "mka_k1" not in bridge and "mail.example" not in bridge
    # a re-run without arguments reuses the saved login (no prompt, nothing lost)
    a.setup_claude_bridge_global(None, False, connector=str(conn), install=False, prompt=False, out=lambda m: None)
    assert json.loads(settings.read_text())["env"]["MYCELIUM_KEY"] == "mka_k1"
    from mycelium import clientconf
    assert clientconf.url() == "http://mail.example:8793" and clientconf.key() == "mka_k1"
    monkeypatch.setenv("MYCELIUM_URL", "http://other:1")      # environment wins over the file
    assert clientconf.url() == "http://other:1"
