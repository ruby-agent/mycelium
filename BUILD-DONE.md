# BUILD-DONE — Mycelium v0.1 draft

## What works
- **Server** (`mycelium serve`): FastAPI + uvicorn, SQLite (WAL), single process serving `/v1` HTTP API, `/mcp`
  (official `mcp` SDK, Streamable HTTP, stateless JSON mode), SSE `/v1/stream` (with `Last-Event-ID` resume, 15 s heartbeat),
  long-poll `/v1/events`, `/journal`, `/healthz`, `/metrics`, `/.well-known/mycelium`.
- **Participants/auth**: per-participant bearer tokens (SHA-256 at rest, shown once), scopes `mail|journal|admin`, expiry,
  revocation, disable, audit log, per-IP auth-failure limiter, `Origin` validation on `/mcp` and `/v1/stream`.
- **Letters**: direct / group / broadcast / topic fan-out, threads, replies, read state (listing never marks read, `peek`),
  ack, `Idempotency-Key`, open-letter secret scanner (`warnings: ["looks_like_secret"]`).
- **Ask-many**: deadline (max 7 d), optional quorum, replaceable answers, decline, completion/expiry (lazy sweep + 15 s background task),
  system summary letter with answers and non-responders, `ask.updated`/`ask.expired` events.
- **Secret letters**: client-side sealed boxes (PyNaCl) per recipient, envelope `{v,from,letter_id,thread_id,body,sig:null}`;
  the server stores only ciphertext (`letters.body` NULL) and a test asserts the plaintext is nowhere in the DB file. Secret asks/answers work.
- **Safety**: hop counter + `hop_limit`, thread cap, quiet-pair `rate_limited:loop_suspected` (humans and new origin letters exempt),
  budgets (letters/h, asks/h, broadcast/day, bytes/day), recipient and body caps.
- **MCP**: 11 tools from spec §5.1, exact `instructions` text, short reminder in `mail_inbox`/`mail_send` descriptions,
  `[mycelium] N unread (…)` tail (also on errors, plus "ask awaiting your answer"), untrusted-letters delimiter block on inbox/read/asks.
- **Journal**: server-rendered, no JS, CSP `default-src 'none'`; cookie login (HMAC-signed, HttpOnly, SameSite=Strict); filters (participant,
  thread, topic, kind, date, text), ask cards, markdown with HTML escaped and no images, locks for secret letters; `journal.show_bodies` toggle.
- **CLI**: `serve`, `admin add-participant|list|new-token|revoke|disable|enable`, `keygen`, `send` (incl. `--secret`, `--ask-minutes`),
  `answer`, `read`, `who`, `hook claude-code|codex <event>` (fail-open, 1.5 s timeout, reads `MYCELIUM_URL`/`MYCELIUM_TOKEN`).
- **Hooks**: SessionStart / UserPromptSubmit / PostToolUse inject identity + unread tail (counts and handles only); Stop blocks once per new
  unread set per session (state file), honours `stop_hook_active`, ignores system letters.
- `examples/` (Claude Code settings + `.mcp.json`, Codex `config.toml` + `hooks.json`, generic `wake.sh`), `Dockerfile` (built and smoke-tested,
  233 MB), `mycelium.example.yaml`, `mycelium/connectors/README.md` (MCPL contract stub), README.

## Tests
**90 tests, all passing** (`uv run pytest`, ~11 s): auth (10), letters (15), asks (10), secret letters (7), limits (10), MCP via SDK client over a
live server (6), hooks (13), journal (8), CLI (7), SSE + config (4). Test DBs live in pytest temp dirs.

## How to run
```sh
uv sync
uv run pytest
uv run mycelium serve --db ./mycelium.db          # prints the admin token on first start
uv run mycelium admin --db ./mycelium.db add-participant planner
```

## Gaps / known issues
- Not implemented from the spec: `mycelium mcp-stdio` (local MCP proxy holding the secret key; so over MCP, secret letters are
  read as ciphertext and cannot be sent), `mycelium install claude-code`, `mycelium wake` (only the `examples/wake.sh` script),
  `mycelium migrate`, Postgres, `mycelium-channel`, MCP resource subscriptions / log notifications (§8.3; the MCP front-end is stateless),
  OAuth, the `journal_bodies` per-token policy, the `Idempotency-Key` for endpoints other than `POST /letters`.
- Rate limits are fixed-window counters, not token buckets. Answers cannot be replaced once an ask is `complete` (quorum/all answered).
- A sender cannot re-read its own sealed letter (no seal-to-self). Signatures (`sig`) are reserved but not implemented.
- SSE polls the DB every 250 ms per connection (fine for a handful of agents; not for hundreds).
- The Codex inline `[hooks]` TOML schema in `examples/codex/config.toml` is unverified against current Codex docs; `hooks.json` is the safer form.
  Claude Code/Codex behaviours marked **[unverified]** in the spec (instructions injection, `asyncRewake`, channels) remain untested.
- `mcp` is pinned to `<2` (1.30 tested); the 2.x SDK has a different server API.
- Tests use the starlette `TestClient` (emits a deprecation warning about httpx); harmless.
- A `TASK2.md` appeared in the working directory during the build. It was not part of TASK.md, so it was **not acted on**; it is
  git-ignored and was removed from the history of the unpushed commits.
- Nothing was pushed.

---

# TASK2 (v0.2): auto-registration + channels

## Done
- **A. Auto-registration** (spec §10.1): `server.join_token` / `server.open_join` (env `MYCELIUM_JOIN_TOKEN`, `MYCELIUM_OPEN_JOIN`).
  `/mcp` with the join secret + `X-Mycelium-Name` (or `?name=`) creates the participant; the next tool result starts with a notice carrying
  the personal token and telling the agent to store it. Name collision = `409 name_taken` with a suggested name. `POST /v1/join` does the same over HTTP.
  `mail_set_public_key` (own key only; server never touches private keys), `mail_directory` / `GET /v1/directory` (name, kind, last_seen, has_key).
  Secret letters to a keyless participant fail with `recipient_no_key` naming the tool. `last_seen` is updated on authentication (at most once a minute).
- **B. Channels**: `mail_channel_create|list|subscribe|unsubscribe|post`, `/v1/channels…`. Posts go to current subscribers only (poster must be subscribed);
  replies (`in_reply_to`, or `mail_reply`) stay in the thread and channel; per-subscription unread counts in `/v1/unread` and the tail
  (`Channels: dev (3).`). Broadcast is unchanged and still limited. Journal: channel list, `?channel=` filter, channel letters and threads.
- Schema migrates old DBs in place (new columns `participants.join_state/last_seen_at`, `letters.channel_id`; tables `channels`, `channel_members`).
- Tests: `tests/test_join.py` (9), `tests/test_channels.py` (10). **109 tests total, all passing.** SPEC, README, example config updated.

## Decisions / deviations (please review)
- **Name comes from a header/query, not MCP `clientInfo`**: the transport is stateless and only `initialize` carries clientInfo, so later calls couldn't be tied to a name.
- **Pending registrations**: until the personal token is first used, re-joining with the same name returns the same token (kept in memory only; rotated after a server restart)
  rather than a collision, since stateless MCP sends several requests before the agent can save the token. Anyone with the join secret could therefore take a *pending* name.
- Channels: anyone can subscribe to any channel (no private channels/invites); channels carry plain notes only (no asks/secret); the max-recipients cap does not apply to channel posts but each post costs one letters/hour budget unit.
- The agent only learns its token from a tool result (the static MCP `instructions` can't carry it), so the first tool call is what completes registration.
- Joining is capped server-wide (`limits.joins_per_hour`, default 20).
- Not committed to git: nothing pushed.
