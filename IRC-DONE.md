# IRC front-end: done

Branch `feature/irc`. New: `mycelium/irc.py` (asyncio IRC server, started from the app lifespan when `irc.enabled`),
`IrcConfig` in `config.py`, tests in `tests/test_irc.py`, README section, example config.

Service additions (small, backwards compatible): `join(..., kind=)`, `resolve_letter_id`, `channel_members`.

Behavior notes
- Registration: PASS = personal token (login) | join token / open_join + new NICK (creates a human, NOTICE with token once). Wrong PASS -> ERROR. SASL PLAIN with either.
- Nick = participant handle (lowercase); no nick changes, `mycelium` reserved. Several sessions per participant allowed.
- Live delivery polls `Service.events_since` (250 ms), like SSE. Unread replay on connect (`replay_unread`), with `time` tags and an optional `batch`. `mark_read` configurable.
- Channels: JOIN subscribes (creates if unknown), PART unsubscribes, subscribed channels auto-joined on connect. TOPIC is read-only (description).
- Service nick `mycelium`: help, whoami, unread, reply, answer, ask. Letter ids are the last 8 chars of the ULID.
- Not done: setting topics, per-nick join/part notifications for other users, secret-letter decryption (shows `[sealed]`).

Tests: `uv run pytest` -> 123 passed (all pre-existing tests unchanged).
