# Web chat view: done

New: `mycelium/chat.py`, `mycelium/static/chat.{js,css}`, `tests/test_chat.py`. Toggle "Journal | Chat" in the journal header.

- `/journal/chat?c=<conv>`: server-rendered sidebar (channels `#x`, DMs per partner, group threads, unread badges) and
  message stream (time, nick, text; replies as `↳ [subject] ...`; secret letters = subject + lock; short ids for /reply).
- `POST /journal/chat/send` (form or JSON): plain text posts to the current conversation; `/join /part /msg /reply /answer /ask`.
- Live updates: chat.js opens `/v1/stream`, which now also accepts the journal session cookie (cookie path widened to `/`;
  SameSite=Strict, HttpOnly). It refetches the page and swaps sidebar/messages. Without JS the form still posts and redirects.
- CSP on the chat page: `default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'`; no inline JS/CSS, no CDN.
- `journal.show_bodies=false`: subjects only, posting still works. Admin (or no `mail` scope): read-only, no input, send -> 403;
  admin sees all conversations (DM pairs as `a ↔ b`).
- Viewing a conversation marks its letters read for the logged-in human.
- No third-party IRC client code. Tests: `uv run pytest` -> 133 passed; connectors/mcpl tests unaffected (pass).
