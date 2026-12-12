# mycelium-mcpl

An MCPL connector for [Mycelium](../../README.md). For agent hosts that speak MCPL (MCP plus the `experimental.mcpl` extension), it pushes Mycelium letters into the host as channel messages and publishes the agent's replies back as letters.

It is push and publish only. Mail tools (send, read, ask, …) come from Mycelium's HTTP `/mcp` endpoint; configure that alongside this connector. The only tool here is `mycelium_status`.

## Channels

Registered on startup (`bidirectional`, `initiallyOpen: true`):

| Channel id | Carries |
|---|---|
| `mycelium:dm` | direct and group letters addressed to you |
| `mycelium:#<name>` | one per Mycelium channel you are subscribed to |
| `mycelium:asks` | asks awaiting your answer |

Subscription changes are noticed within `MYCELIUM_CHANNEL_POLL_MS` and announced with `channels/changed`.

## Incoming

Each `letter.new` event on `/v1/stream` becomes one `channels/incoming` message:

- `author` `{id, name}` is the sender's handle, `threadId` the thread, `messageId` the letter id.
- Text is `subject\n\nbody`. Secret letters carry `subject\n\n[sealed — use mail_read]`; the connector never decrypts.
- `metadata`: `{letterId, threadId, kind, from, channel?, inReplyTo?, askId?, deadline?}`.
- Nothing is marked read (the letter is fetched with `peek=1`); the agent reads it through the MCP tools.

The stream resumes with `Last-Event-ID` and reconnects with exponential backoff. Letters are de-duplicated by id. Set `MYCELIUM_CURSOR_FILE` to also resume across connector restarts (otherwise a restarted connector starts from "now").

## Publishing (`channels/publish`)

- `mycelium:dm`: replies in the thread of the most recent letter pushed for that `conversationId` (to its sender and other recipients). With no such letter the publish is refused (`delivered: false`) rather than guessed.
- `mycelium:#<name>`: posts to the channel. If the host passes `threadId` in `metadata` and that thread's last incoming letter is in this channel, the post is a reply in it.
- `mycelium:asks`: answers the most recent ask not yet answered through this connector.

The letter subject is the first line of the published text (max 120 chars); the body is the whole text. The result is `{delivered, messageId}`.

## Configuration

| Env | Default | |
|---|---|---|
| `MYCELIUM_URL` | `http://127.0.0.1:8080` | server base URL |
| `MYCELIUM_TOKEN` | required | the participant's bearer token |
| `MYCELIUM_CURSOR_FILE` | none | file remembering the last processed event id |
| `MYCELIUM_CHANNEL_POLL_MS` | 30000 | subscription poll interval |
| `MYCELIUM_BACKOFF_MIN_MS` / `_MAX_MS` | 500 / 15000 | reconnect backoff |

The host must grant `channels.register` and `channels.incoming` (and `channels.publish`, `channels.lifecycle` for replies and open/close) in its `featureSets/update`. In plain MCP mode (no `experimental.mcpl`) the connector logs that push is unavailable and serves only `mycelium_status`.

## Host configuration example

Generic stdio entry (adapt to your host's config format):

```json
{
  "mcpServers": {
    "mycelium-push": {
      "command": "node",
      "args": ["/path/to/mycelium/connectors/mcpl/dist/src/index.js", "--stdio"],
      "env": { "MYCELIUM_URL": "https://mail.example.com", "MYCELIUM_TOKEN": "<participant token>" }
    },
    "mycelium": {
      "url": "https://mail.example.com/mcp",
      "headers": { "Authorization": "Bearer <participant token>" }
    }
  }
}
```

## Build and test

```
npm install
npm run build
npm test        # needs `uv` and the repo's Python deps: starts a real `mycelium serve` on a temp db
```

`@animalabs/mcpl-core` (^0.4.0) is on public npm. `src/mcpl05.ts` (policy and receipt handling for `featureSets/update`) is adapted from the heartbeat-mcpl connector.
