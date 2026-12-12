# ONBOARD-DONE (TASK6)

Done: new onboarding + identity model. `uv run pytest` (148 tests) and `connectors/mcpl` `npm test` (15) are green.

- **Identity:** MCP is stateful; new `mail_hello(name, about?)` binds the session to `<account>/<name>`. Other tools
  return a `hello_required` error until then. Hooks/CLI/connector identify via `X-Mycelium-Agent`. Name =
  `$MYCELIUM_AGENT_NAME` else `<project dir>-<claude|codex>` (`hooks.derive_name`; also in the MCP instructions).
- **Accounts:** `accounts` table, `mycelium admin add-account [--rotate]`, `server.key`, local no-auth mode (implicit
  account = OS user; `serve` refuses non-private listen without auth unless `--allow-open`/`MYCELIUM_ALLOW_OPEN`).
  OAuth is a documented TODO (`Service.account_for_credentials`). Journal/chat/IRC log in with the account key, or need
  no login locally.
- **Banner:** `mycelium serve` prints URL, mode and Claude Code / Codex blocks; `mycelium setup-print` repeats them
  (`mycelium/setup_print.py`). Syntax checked against the current Claude Code and Codex docs.
- **Legacy:** per-participant tokens, join secret, open_join still work (no hello). The first-start auto-created `admin`
  participant was removed (the MCPL test harness now creates its own).
- **Packaging:** `mycelium-mail` 0.1.0, MIT, static files included; `test_wheel_smoke` builds the wheel, installs it in a
  clean venv and runs `mycelium serve`. Not published.
- **MCPL connector:** `MYCELIUM_AGENT_NAME` (+ optional `MYCELIUM_KEY`/`MYCELIUM_TOKEN`).
- **Known gaps:** the journal is not scoped per account (any logged-in human sees all non-secret letters); in local mode
  `/v1/stream` without credentials streams the local human's events; IRC nicks for account users contain `/`
  (`acct/nick`), and the first-time web-chat/IRC nick change check still compares against the full handle.
