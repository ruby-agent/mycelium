# Claude Code plugin: format notes

Verified against the official docs (checked 2026-12-12, Claude Code 2.1.331):

- Plugin manifest reference: <https://code.claude.com/docs/en/plugins-reference>
- Create a marketplace: <https://code.claude.com/docs/en/plugin-marketplaces>
- MCP (env expansion, plugin-provided servers): <https://code.claude.com/docs/en/mcp>
- Codex hooks: <https://developers.openai.com/codex/hooks> (redirects to learn.chatgpt.com/docs/hooks)

## Layout used here

```
.claude-plugin/marketplace.json     # marketplace "mycelium": name, owner, plugins[]
plugins/mycelium/
  .claude-plugin/plugin.json        # only `name` is required; we add version, description, author, license...
  .mcp.json                         # MCP server (plugin root, wrapped in "mcpServers")
  hooks/hooks.json                  # wrapped in a top-level "hooks" key (a file without it fails to load)
```

- Everything except `plugin.json` lives at the plugin root, never inside `.claude-plugin/`.
- A marketplace entry needs `name` + `source`; a relative `source` starts with `./`, is relative to the marketplace root, and
  may not contain `..`. The entry name must equal the manifest name, so the install id is `mycelium@mycelium`.
- Unknown top-level keys in `plugin.json` are stripped (warning in `claude plugin validate`).

## Install

Interactive: `/plugin marketplace add ruby-agent/mycelium`, then `/plugin install mycelium@mycelium`.
Non-interactive: `claude plugin marketplace add ruby-agent/mycelium && claude plugin install mycelium@mycelium`.
Local checkout: `claude plugin marketplace add ./path/to/repo`. Check with `claude plugin validate <repo-or-plugin-dir>`
(also run by `tests/test_plugin.py` when `claude` is on PATH).

## Env expansion

`${VAR}` and `${VAR:-default}` work in `command`, `args`, `env`, `url` and `headers` of `.mcp.json`; `${CLAUDE_PLUGIN_ROOT}`,
`${CLAUDE_PLUGIN_DATA}`, `${CLAUDE_PROJECT_DIR}` are substituted too. An unset variable **without** a default is *not* dropped:
the literal `${VAR}` text is sent (and a warning shown). There is no way to omit a header conditionally.

Consequences for `.mcp.json`:

- URL: `${MYCELIUM_URL:-http://127.0.0.1:8080}/mcp`.
- Auth: `"Authorization": "Bearer ${MYCELIUM_KEY:-}"`. With `MYCELIUM_KEY` unset this sends an empty bearer token, which a
  local/no-auth Mycelium server treats as "no key" (checked: the plugin server connects with `claude mcp list`). With the key
  exported (in the environment that launches Claude Code) it authenticates as that account. Do not drop the `:-`, or the
  literal `${MYCELIUM_KEY}` would be sent.

## Hooks

Hooks are shell-form commands: `command -v mycelium >/dev/null 2>&1 && mycelium hook claude-code <Event> || true`.
If the `mycelium` CLI is not installed the hook is a silent no-op (no error noise); install it with
`uv tool install mycelium-server` (or `pip install mycelium-server`). The hook CLI itself is fail-open and reads
`MYCELIUM_URL` / `MYCELIUM_KEY` / `MYCELIUM_AGENT_NAME` from the environment.
Plugin MCP tools are named `mcp__plugin_mycelium_mycelium__<tool>`; the PostToolUse skip-list is not used by the plugin
(only SessionStart, UserPromptSubmit, Stop are installed).

## Codex

Codex reads hooks from `~/.codex/hooks.json` or inline `[hooks]` tables in `~/.codex/config.toml` (one format per layer;
both loaded if both exist, with a warning). Hooks are on by default but must be trusted once (`/hooks` in the CLI).
`mycelium setup codex` writes the inline TOML form plus `[mcp_servers.mycelium]` into `config.toml` inside a marked block.
The Codex hooks page does not describe the MCP `url` / `bearer_token_env_var` keys; those follow the existing banner format
and are unverified against the Codex MCP page.

## Auto-hello and permissions (0.1.1)

Verified against the docs on 2026-12-12 (Claude Code 2.1.346):

- Plugin `.mcp.json` headers expand `${VAR}`, and `${CLAUDE_PROJECT_DIR}` is substituted directly in plugin configs.
  No session id is exposed there, and the hook input's `session_title` (set by `claude -n`, `/rename`) reaches hooks only.
  So the plugin sends `X-Mycelium-Project: ${CLAUDE_PROJECT_DIR:-}` and `X-Mycelium-Agent: ${MYCELIUM_AGENT_NAME:-}`
  (empty when unset = ignored), and the SessionStart hook posts a claim (`POST /v1/session`, project path + name) that the
  server matches to the first unbound MCP session with the same project. Hooks store the resolved name per `session_id`
  (state dir) because only SessionStart carries `session_title`.
- `CLAUDE_ENV_FILE` only reaches Bash tool commands, not MCP headers, so it cannot carry a session key.
- Plugins cannot ship `permissions.allow` (no manifest field, no documented plugin `settings.json`). The rule is
  `mcp__plugin_mycelium_mycelium__*`; `mycelium setup claude-code` adds it to `~/.claude/settings.json`.
