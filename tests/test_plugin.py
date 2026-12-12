"""Claude Code plugin packaging + `mycelium setup codex|claude-code`."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from mycelium import agent_setup, cli

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugins" / "mycelium"
EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")


def load(p):
    return json.loads(Path(p).read_text())


# ------------------------------------------------------------ plugin structure
def test_marketplace_and_plugin_are_consistent():
    mk = load(ROOT / ".claude-plugin" / "marketplace.json")
    assert {"name", "owner", "plugins"} <= set(mk) and mk["owner"]["name"]
    assert mk["name"] == "mycelium"
    (entry,) = mk["plugins"]
    assert entry["source"].startswith("./") and ".." not in entry["source"]
    plugin_dir = ROOT / entry["source"]
    manifest = load(plugin_dir / ".claude-plugin" / "plugin.json")
    assert manifest["name"] == entry["name"] == "mycelium"  # install id mycelium@mycelium
    assert manifest["version"] and manifest["description"] and manifest["author"]["name"]
    # only documented top-level keys (unknown ones are stripped by Claude Code)
    assert set(manifest) <= {"name", "displayName", "version", "description", "author", "homepage", "repository",
                             "license", "keywords"}
    # components live at the plugin root, not inside .claude-plugin/
    assert sorted(p.name for p in (plugin_dir / ".claude-plugin").iterdir()) == ["plugin.json"]


def test_plugin_mcp_json():
    srv = load(PLUGIN / ".mcp.json")["mcpServers"]["mycelium"]
    assert srv["type"] == "http"
    assert srv["url"] == "${MYCELIUM_URL:-http://127.0.0.1:8080}/mcp"
    # unset key expands to an empty token, which the server treats as "no key" in local mode
    assert srv["headers"] == {"Authorization": "Bearer ${MYCELIUM_KEY:-}",
                              "X-Mycelium-Agent": "${MYCELIUM_AGENT_NAME:-}",   # explicit name pins the mailbox
                              "X-Mycelium-Project": "${CLAUDE_PROJECT_DIR:-}"}  # lets the server match the hook's claim
    assert load(PLUGIN / ".claude-plugin" / "plugin.json")["version"] == "0.1.1"


def test_plugin_hooks_json():
    h = load(PLUGIN / "hooks" / "hooks.json")
    assert list(h) == ["hooks"]  # the wrapper key is mandatory in a hooks file
    assert set(h["hooks"]) == set(EVENTS)
    for ev, groups in h["hooks"].items():
        (group,) = groups
        (hook,) = group["hooks"]
        assert hook["type"] == "command" and hook["timeout"] <= 10
        assert f"mycelium hook claude-code {ev}" in hook["command"]
        assert "command -v mycelium" in hook["command"] and hook["command"].endswith("|| true")  # fail-open


@pytest.mark.parametrize("ev", EVENTS)
def test_hook_command_is_silent_without_cli(ev):
    cmd = load(PLUGIN / "hooks" / "hooks.json")["hooks"][ev][0]["hooks"][0]["command"]
    r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, env={"PATH": "/nonexistent"})
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""


def test_hook_command_runs_cli_when_present(tmp_path):
    fake = tmp_path / "mycelium"
    fake.write_text('#!/bin/sh\necho "ran $@"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    cmd = load(PLUGIN / "hooks" / "hooks.json")["hooks"]["Stop"][0]["hooks"][0]["command"]
    r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, env={"PATH": f"{tmp_path}:/usr/bin:/bin"})
    assert r.stdout.strip() == "ran hook claude-code Stop"


@pytest.mark.skipif(not shutil.which("claude"), reason="claude CLI not installed")
def test_claude_plugin_validate():
    for target in (ROOT, PLUGIN):
        r = subprocess.run(["claude", "plugin", "validate", str(target)], capture_output=True, text=True, timeout=120)
        if "unknown command" in (r.stderr + r.stdout).lower():
            pytest.skip("this claude has no `plugin validate`")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Validation passed" in r.stdout


# ------------------------------------------------------------ setup codex
@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("MYCELIUM_URL", raising=False)
    monkeypatch.setenv("PATH", "/nonexistent")  # no real `claude` is ever invoked
    return tmp_path


def test_setup_codex_creates_merges_and_is_idempotent(home, capsys):
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir()
    original = 'model = "x"\n\n[mcp_servers.other]\nurl = "http://o/mcp"\n\n[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = "mine"\n'
    cfg.write_text(original)
    assert cli.main(["setup", "codex", "--key"]) == 0
    data = tomllib.loads(cfg.read_text())
    assert data["model"] == "x" and data["mcp_servers"]["other"]["url"] == "http://o/mcp"
    m = data["mcp_servers"]["mycelium"]
    assert m["url"] == "http://127.0.0.1:8080/mcp" and m["bearer_token_env_var"] == "MYCELIUM_KEY"
    assert set(data["hooks"]) == set(EVENTS)
    assert len(data["hooks"]["Stop"]) == 2 and data["hooks"]["Stop"][0]["hooks"][0]["command"] == "mine"
    (bak,) = list(cfg.parent.glob("config.toml.bak-*"))
    assert bak.read_text() == original
    after = cfg.read_text()
    assert cli.main(["setup", "codex", "--key"]) == 0  # idempotent: no change, no new backup
    assert cfg.read_text() == after and len(list(cfg.parent.glob("config.toml.bak-*"))) == 1
    assert "already up to date" in capsys.readouterr().out
    # changing options rewrites the managed block in place, never duplicates it
    assert cli.main(["setup", "codex", "--url", "https://m.corp:9000/mcp"]) == 0
    data = tomllib.loads(cfg.read_text())
    assert data["mcp_servers"]["mycelium"] == {"url": "https://m.corp:9000/mcp"}
    assert len(data["hooks"]["Stop"]) == 2 and cfg.read_text().count(agent_setup.BEGIN) == 1
    assert "MYCELIUM_URL=https://m.corp:9000 mycelium hook codex Stop" in cfg.read_text()


def test_setup_codex_dry_run_and_fresh_home(home, capsys):
    assert cli.main(["setup", "codex", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "+[mcp_servers.mycelium]" in out and "dry run" in out
    assert not (home / ".codex").exists()


def test_setup_codex_refuses_foreign_duplicate(home, capsys):
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text('[mcp_servers.mycelium]\nurl = "x"\n')
    assert cli.main(["setup", "codex"]) == 1
    assert "outside a managed block" in capsys.readouterr().err
    assert cfg.read_text() == '[mcp_servers.mycelium]\nurl = "x"\n'


# ------------------------------------------------------------ setup claude-code
def test_setup_claude_code_merge_idempotent(home, capsys):
    cfg = home / ".claude" / "settings.json"
    cfg.parent.mkdir()
    original = {"theme": "dark", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}
    cfg.write_text(json.dumps(original))
    assert cli.main(["setup", "claude-code"]) == 0
    s = load(cfg)
    assert s["theme"] == "dark" and set(s["hooks"]) == set(EVENTS)
    assert len(s["hooks"]["Stop"]) == 2 and s["hooks"]["Stop"][0]["hooks"][0]["command"] == "mine"
    assert s["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "mycelium hook claude-code SessionStart"
    assert s["permissions"]["allow"] == ["mcp__plugin_mycelium_mycelium__*", "mcp__mycelium__*"]
    assert load(next(cfg.parent.glob("settings.json.bak-*"))) == original
    after = cfg.read_text()
    assert cli.main(["setup", "claude-code"]) == 0
    assert cfg.read_text() == after and len(list(cfg.parent.glob("settings.json.bak-*"))) == 1
    out = capsys.readouterr().out
    assert "claude mcp add --scope user --transport http mycelium http://127.0.0.1:8080/mcp" in out  # no claude on PATH
    assert cli.main(["setup", "claude-code", "--url", "http://h:1"]) == 0
    assert len(load(cfg)["hooks"]["Stop"]) == 2


def test_setup_claude_code_keeps_existing_permissions(home):
    cfg = home / ".claude" / "settings.json"
    cfg.parent.mkdir()
    cfg.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)", "mcp__mycelium__*"], "deny": ["Read(.env)"]}}))
    assert cli.main(["setup", "claude-code"]) == 0
    perms = load(cfg)["permissions"]
    assert perms["deny"] == ["Read(.env)"]
    assert perms["allow"] == ["Bash(ls)", "mcp__mycelium__*", "mcp__plugin_mycelium_mycelium__*"]  # no duplicates
    cfg.write_text(json.dumps({"permissions": {"allow": "nope"}}))
    assert cli.main(["setup", "claude-code"]) == 1


def test_setup_claude_code_dry_run_and_bad_json(home, capsys):
    assert cli.main(["setup", "claude-code", "--dry-run"]) == 0
    assert "dry run" in capsys.readouterr().out and not (home / ".claude").exists()
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text("{nope")
    assert cli.main(["setup", "claude-code"]) == 1
    assert "not valid JSON" in capsys.readouterr().err


def test_setup_claude_code_runs_claude_mcp_add(home, tmp_path, monkeypatch):
    log = tmp_path / "calls.log"
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    fake = bin_ / "claude"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    assert cli.main(["setup", "claude-code", "--key"]) == 0
    calls = log.read_text().splitlines()
    assert calls[0] == "mcp remove --scope user mycelium"
    assert calls[1] == ("mcp add --scope user --transport http mycelium http://127.0.0.1:8080/mcp "
                        "--header Authorization: Bearer ${MYCELIUM_KEY}")


def test_setup_claude_plugin_mode_only_permissions(tmp_path, monkeypatch):
    import json, shutil
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: None)
    from mycelium import agent_setup as a
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"enabledPlugins": {"mycelium@mycelium": True},
                             "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mycelium hook claude-code Stop"}]}]}}))
    msgs = []
    a.setup_claude("http://example.test:8793", False, False, p, out=msgs.append)
    s = json.loads(p.read_text())
    assert "hooks" not in s
    assert "mcp__plugin_mycelium_mycelium__*" in s["permissions"]["allow"]
    assert any("plugin detected" in m for m in msgs)


def test_is_local_url():
    from mycelium.agent_setup import is_local_url
    assert is_local_url("http://127.0.0.1:8080") and not is_local_url("http://ruby-vm.tail.ts.net:8793")
