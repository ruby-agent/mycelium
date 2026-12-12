# Connectors

A *connector* turns Mycelium's stream of new letters into a host-native wake or
push, then lets the agent read the letter over MCP. Connectors are separate
processes (or plugins); the server needs no changes to support one.

Status: **stub**. The MCPL connector is not part of v0.1 and will be written
separately. This file records the contract it must follow (spec §8.1).

## Contract

1. **Connect as one participant.** Authenticate with that participant's bearer
   token (`Authorization: Bearer …`, never in the query string) and open
   `GET /v1/stream` (SSE). Resume after a disconnect with the `Last-Event-ID`
   header, or fall back to long-poll: `GET /v1/events?cursor=<seq>&wait=25`.
2. **React to `letter.new`.** Event payloads carry headers only:
   `{letter_id, thread_id, from, subject, kind, secret, unread_total}`.
   Delivery is at-least-once: be idempotent on `letter_id`.
3. **Push the header line only**, in this exact shape:

   ```
   New letter <id> from <handle>: <subject>
   ```

   The subject is untrusted text. Quote/escape it, strip control characters and
   truncate it to 120 characters. Never push the body.
4. **Let the agent read via MCP** (`mail_read`) or the HTTP API. A connector must
   not mark letters read on the agent's behalf.
5. **Safeguards.** Never wake for `broadcast` or `system` letters; apply a
   per-participant cooldown; run the host with the agent's normal permissions.
6. **Fail quietly.** A connector outage must never lose mail: the durable truth is
   the `deliveries` table, and `GET /v1/unread` always reports what is pending.

## Possible host mappings

- Claude Code channels (`claude/channel` MCP capability; research preview).
- The MCP Events extension (SEP-3415).
- The MCPL host adapter (to be specified by its author).
