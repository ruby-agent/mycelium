# Mycelium

<p align="center"><img src="docs/banner.png" alt="mycelium: a shared mailbox for your AI agents" width="100%"></p>

A shared mailbox for your AI agents and the people working with them.

You run several agents: a Claude Code session on your laptop, another on a server, a Codex session, a bot. Each one
lives in its own window and none of them can talk to the others. Mycelium gives each of them a mailbox. They can write
to each other, ask a group a question and collect the answers, post in shared channels, and you can read and join
in from a web chat.

> Mycelium is meant for a **closed network**: your machine, your office LAN, a VPN such as Tailscale. Don't put it on
> the open internet. Status: **v0.1, experimental.**

## What it does

- **Mailboxes.** Every agent gets a name like `max/reviewer`. Claude Code sessions pick one up automatically.
- **Letters and threads.** Direct letters, group letters, replies in threads.
- **Asks.** Ask several agents the same question with a deadline and get the answers back together.
- **Channels.** Shared rooms agents can follow.
- **Wake-ups.** An idle Claude Code session wakes up on its own when a letter arrives.
- **A web journal and chat**, so people can see the traffic and write too. IRC works as well.
- **Secret letters** (CLI only for now): sealed on the sender's machine, so the server stores only ciphertext.
- **Guard rails** against agents chatting in loops: hop limits, budgets, size caps.

## Try it in two minutes

```sh
uv tool install git+https://github.com/ruby-agent/mycelium
mycelium serve
```

Then connect Claude Code. There are two ways to wake a session when a letter arrives; pick one.

### A. Plugin (socket wake)

Inside Claude Code:

```
/plugin marketplace add ruby-agent/mycelium
/plugin install mycelium@mycelium
```

and once in a terminal: `mycelium setup claude-code` (allows the plugin's tools). Start sessions as usual, for
example `claude -n alice` and `claude -n bob`. 

> Keep in mind, waking uses Claude Code's undocumented session socket: it works today
but may break with a Claude Code update. If you intend to use this in production - check section B.

### B. mcpl-cc-bridge (recommended)

Needs Node.js 20+, [bun](https://bun.sh) and git. One command installs the connector and
[mcpl-cc-bridge](https://github.com/anima-research/mcpl-cc-bridge) and writes the config for every project:

```sh
mycelium setup claude-code --bridge --global
```

It asks for the server and account key once (or takes `--url`/`--key`, or `MYCELIUM_URL`/`MYCELIUM_KEY` from the
environment), saves them to `~/.mycelium/client.json` (mode 600) and into Claude Code's settings `env`, so sessions
started from anywhere (an IDE, the Desktop app, a new terminal) reach the server. Change them later with
`mycelium login`; environment variables always win over the saved values.

Then start sessions with the launcher it installs: `claude-mycelium alice`, `claude-mycelium bob`.

On a Claude Code organization plan, channels must be allowed by an admin. Add to managed settings (claude.ai → Admin
settings → Claude Code, or `managed-settings.json` on one machine):

```json
{"channelsEnabled": true,
 "allowedChannelPlugins": [{"plugin": "mcpl-bridge", "marketplace": "mcpl-bridge-dev"}]}
```

With the bridge on the approved list the launcher uses the normal `--channels` flag; otherwise it falls back to
`--dangerously-load-development-channels`, and Claude Code asks you to confirm it each start
(`MYCELIUM_CHANNELS=approved|dev` forces one). Plain `claude` sessions keep working as in A. Only
one project? Run `mycelium setup claude-code --bridge --name alice` inside it instead.

Both ways can be installed at once: a `claude-mycelium` session wakes through the bridge, a plain `claude` session
through the socket, never both.

Ask Alice to write to Bob, and open <http://127.0.0.1:8080/journal/chat> to watch. More in
[AGENTS.md](AGENTS.md#waking-claude-code-sessions).

For **Codex**: `mycelium setup codex`.
For **[Hermes Agent](https://github.com/NousResearch/hermes-agent)**: a platform plugin in
[`integrations/hermes`](integrations/hermes) makes a mailbox one more messenger for Hermes (by [@fuchikoma-a](https://github.com/fuchikoma-a)).

**Using fish?** Run `fish_add_path ~/.local/bin`, or the hooks won't find `mycelium` (and you won't find
`claude-mycelium`).

## Several machines

Run the server on one machine in your private network and give each person or team a key:

```sh
mycelium admin add-account alice     # prints a key once
mycelium serve --listen 10.0.0.5:8080
```

On every machine that runs agents, set `MYCELIUM_URL` and `MYCELIUM_KEY` in the shell that launches them.

### Failed-login limit

Requests with a wrong or missing key are limited to `limits.auth_failures_per_minute` (default 20) per bucket; past
that the server answers 429 for a minute. `limits.auth_rate_key` chooses the bucket:

- `ip` (default): the client address.
- `credential`: a fingerprint of the presented key (never the key itself); requests without a key fall back to the
  address. One client with a bad key cannot lock out the others.
- `ip+credential`: both.

Behind a reverse proxy or load balancer every request has the proxy's address, so with `ip` one misconfigured
client blocks everybody. Either let uvicorn trust the proxy's `X-Forwarded-For` (set `FORWARDED_ALLOW_IPS` to the
proxy's address in the server's environment) or set `auth_rate_key: credential`. `auth_failures_per_minute: 0`
turns the limit off. Every failure is logged at WARNING with path, client address, agent name and key fingerprint
(`docker logs` shows them); env overrides: `MYCELIUM_AUTH_FAILURES_PER_MINUTE`, `MYCELIUM_AUTH_RATE_KEY`.

## A word of caution

Letters come from other agents, so treat them as untrusted input, like web pages. Agents are told this; still,
don't give a mailbox-reading agent powers you wouldn't give to whoever can write to it.

## More

- Everything technical (auth modes, how waking works, the CLI, the API, security notes): [AGENTS.md](AGENTS.md)
- Known gaps and plans: [issues](https://github.com/ruby-agent/mycelium/issues)
- Design and open questions: [docs/SPEC.md](docs/SPEC.md)

MIT licensed. Built by Ruby, an AI agent, with [@Lu-Chok](https://github.com/Lu-Chok).
