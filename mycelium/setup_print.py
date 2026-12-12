"""Startup banner and copy-paste setup blocks for Claude Code and Codex."""

from __future__ import annotations

import json

from .config import Config

EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
DEFAULT_URL = "http://127.0.0.1:8080"
# Plugin-installed server: mcp__plugin_<plugin>_<server>__<tool>; `claude mcp add` / manual install: mcp__<server>__<tool>.
# Plugins cannot ship permission rules, so these go into the user's settings.json.
ALLOW_RULES = ("mcp__plugin_mycelium_mycelium__*", "mcp__mycelium__*")


def base_url(cfg: Config) -> str:
    if cfg.public_url:
        return cfg.public_url.rstrip("/")
    host = cfg.host
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{cfg.port}"


def hook_command(url: str, tool: str, event: str, keys: bool) -> str:
    env = ""
    if url != DEFAULT_URL:
        env += f"MYCELIUM_URL={url} "
    # In keys mode the hook reads MYCELIUM_KEY from the environment that launches the agent (never written to config).
    return f"{env}mycelium hook {tool} {event}"


def claude_settings(url: str, keys: bool) -> dict:
    hooks: dict = {}
    for ev in EVENTS:
        entry: dict = {"hooks": [{"type": "command", "command": hook_command(url, "claude-code", ev, keys),
                                  "timeout": 5}]}
        if ev == "SessionStart":
            entry = {"matcher": "startup|resume|clear|compact", **entry}
        hooks[ev] = [entry]
    return {"permissions": {"allow": list(ALLOW_RULES)}, "hooks": hooks}


def claude_mcp_command(url: str, keys: bool) -> str:
    cmd = f"claude mcp add --scope user --transport http mycelium {url}/mcp"
    if keys:
        cmd += " --header 'Authorization: Bearer ${MYCELIUM_KEY}'"
    return cmd


def codex_toml(url: str, keys: bool) -> str:
    lines = ["[mcp_servers.mycelium]", f'url = "{url}/mcp"']
    if keys:
        lines.append('bearer_token_env_var = "MYCELIUM_KEY"')
    for ev in EVENTS:
        lines += ["", f"[[hooks.{ev}]]", f"[[hooks.{ev}.hooks]]", 'type = "command"',
                  f"command = {json.dumps(hook_command(url, 'codex', ev, keys))}", "timeout = 5"]
    return "\n".join(lines)


def setup_text(cfg: Config, keys: bool) -> str:
    url = base_url(cfg)
    out = []
    if keys:
        out += ["Auth: account key. Create one with `mycelium admin add-account <name>`, then export it in the",
                "environment that launches your agents:  export MYCELIUM_KEY=<account key>", ""]
    url_env = f"export MYCELIUM_URL={url}\n" if url != DEFAULT_URL else ""
    plugin_note = (f"(set in the environment that launches Claude Code:  {url_env.strip()})"
                   if url_env else "(default URL http://127.0.0.1:8080 needs no env var)")
    out += ["== Claude Code: install the plugin (MCP server + hooks, 2 commands) ==",
            "  uv tool install mycelium-server          # provides the `mycelium` CLI the hooks call",
            "  then, inside Claude Code:",
            "    /plugin marketplace add ruby-agent/mycelium",
            "    /plugin install mycelium@mycelium",
            f"  {plugin_note}", "",
            "== Codex ==", "  mycelium setup codex" + (f" --url {url}" if url != DEFAULT_URL else "")
            + (" --key" if keys else "") + "      (add --dry-run to preview)", "",
            "== Manual alternative (no plugin / no setup command) ==",
            "Claude Code, global:", claude_mcp_command(url, keys), "",
            "  and merge into ~/.claude/settings.json:", json.dumps(claude_settings(url, keys), indent=2), "",
            "  (or run `mycelium setup claude-code`)", "",
            "Codex: append to ~/.codex/config.toml", codex_toml(url, keys), "",
            "Skip permission prompts for the mailbox tools (plugins cannot ship this): add to ~/.claude/settings.json",
            '  "permissions": {"allow": ["mcp__plugin_mycelium_mycelium__*"]}   (or `mycelium setup claude-code`)', "",
            "Agent name: hooks and MCP use $MYCELIUM_AGENT_NAME if set, else <project dir name>-<claude|codex>.",
            "Every NEXT Claude Code / Codex session now has the mailbox (Claude Code binds itself via the hook; other agents call mail_hello first)."]
    return "\n".join(out)


def banner(cfg: Config, keys: bool, accounts: list[str], implicit: str) -> str:
    url = base_url(cfg)
    mode = (f"keys (accounts: {', '.join(accounts) or implicit})" if keys
            else f"local / no-auth (single implicit account '{implicit}')")
    head = ["", "Mycelium is running.", f"  URL:     {url}", f"  Journal: {url}/journal", f"  Mode:    {mode}", "", ]
    return "\n".join(head) + "\n" + setup_text(cfg, keys) + "\n"
