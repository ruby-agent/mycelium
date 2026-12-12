# MCPL connector — done

Location: `connectors/mcpl/` (TypeScript, Node 22, ESM, `@animalabs/mcpl-core@^0.4.0` from public npm). README there.

## What works
- stdio MCPL server; policy handling via `featureSets/update` (adapted from heartbeat-mcpl); plain MCP mode logs "push is unavailable".
- Registers `mycelium:dm:<name>` per directory participant (label "DM with <name>", slugified ids), `mycelium:group:<thread-id-short>` on first sight of a group letter, `mycelium:#<name>` per subscription, `mycelium:asks` (bidirectional, initiallyOpen). Subscription and directory changes are polled and sent as `channels/changed`. Also handles `channels/list|open|close` (a closed channel is not pushed).
- SSE `/v1/stream` with `Last-Event-ID` resume, idle timeout, backoff reconnect, dedupe by letter id; optional cursor file.
- `channels/incoming` per new letter (author, threadId, messageId, `subject\n\nbody`, sealed placeholder for secret letters, metadata incl. askId/deadline). Letters are fetched with `peek=1`: nothing is marked read.
- `channels/publish` (request or notification): dm publish (threadId hint -> that thread; open thread with the partner within `MYCELIUM_DM_THREAD_MINUTES` (default 30) -> reply; else new letter, subject = first line max 80, body = rest), group reply-all, channel post (with threadId hint), answer to latest ask. Returns `{delivered, messageId}`.
- One tool: `mycelium_status`.

## Tests
`cd connectors/mcpl && npm test` — 14 tests against a real `uv run mycelium serve` (temp db, free port) and a scripted MCPL host: registration, incoming + still-unread, secret placeholder, dm reply thread routing, new DM from host (subject/body split), stale thread -> new letter, group channel reply-all, new dm channel on directory change, channel push/post/thread hint, ask push + answer, channels/changed, plain MCP mode, no-grant = no push, reconnect after server kill/restart (no loss, no duplicates). All pass (run 3×, stable).

## Gaps
- Without `MYCELIUM_CURSOR_FILE`, a restarted connector starts from "now"; letters arriving while it was down are not pushed (they remain in the inbox). A brand-new stream also misses events between connect request and server cursor assignment (ms).
- Subscription and directory changes are polled (default 30 s); the server emits no event for them.
- Open-thread tracking is in memory only (lost on connector restart, so the first publish after a restart starts a new letter unless a threadId hint is given). Group channels are likewise re-registered only when a group letter is seen again. Replies are reply-all; no per-publish recipient override.
- Asks: "most recent" is tracked in memory only; not restored after connector restart. Answers are text only (no decline).
- Secret letters are never decrypted; channel letters carry plain notes only (server rule).
- `channels/changed` is sent in Request form; hosts that don't implement it just produce a logged warning.
- Host acknowledgment, typing and streaming channel capabilities are not implemented.
