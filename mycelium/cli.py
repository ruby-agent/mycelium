"""The `mycelium` command line."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import crypto
from .client import Client, ClientError
from .config import Config, load_config


def _config(args) -> Config:
    cfg = load_config(getattr(args, "config", None))
    if getattr(args, "db", None):
        cfg.db = args.db
    if getattr(args, "listen", None):
        cfg.listen = args.listen
    return cfg


def _client(args) -> Client:
    agent = getattr(args, "as_agent", None) or os.environ.get("MYCELIUM_AGENT_NAME")
    return Client(getattr(args, "url", None), getattr(args, "token", None), agent=agent)


def out(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------- serve
def cmd_serve(args) -> int:
    import uvicorn

    from .app import create_app
    from .service import Service

    import ipaddress

    from .setup_print import banner

    cfg = _config(args)
    svc = Service(cfg)
    keys = not svc.auth_open()
    host = cfg.host
    try:
        private = host == "localhost" or (lambda a: not a.is_unspecified and (a.is_loopback or a.is_private))(ipaddress.ip_address(host))
    except ValueError:
        private = False
    if not keys and not private and not os.environ.get("MYCELIUM_ALLOW_OPEN") and not getattr(args, "allow_open", False):
        print(f"error: refusing to listen on {host} without authentication. Create an account key first "
              "(`mycelium admin add-account <name>`), set server.key, or pass --allow-open on a closed network.",
              file=sys.stderr)
        return 2
    if not private:
        print("WARNING: listening on a non-private address. Mycelium is an internal message board: keep it "
              "inside your network perimeter and terminate TLS in front of it.", file=sys.stderr)
    print(banner(cfg, keys, svc.list_accounts(), svc.implicit_account()), flush=True)
    if cfg.irc.enabled:
        print(f"IRC front-end on {cfg.irc.listen}" + (f" (TLS {cfg.irc.tls_listen})" if cfg.irc.tls_listen else ""),
              flush=True)
    uvicorn.run(create_app(cfg, svc), host=host, port=cfg.port, log_level="warning")
    return 0


def cmd_setup_print(args) -> int:
    from .setup_print import setup_text

    cfg = _config(args)
    from .service import Service
    keys = not Service(cfg).auth_open()
    print(setup_text(cfg, keys))
    return 0


def cmd_login(args) -> int:
    from . import agent_setup, clientconf
    url, key = agent_setup.resolve_login(args.url, args.key, prompt=True)
    p = clientconf.save(url, key)
    print(f"saved {url}" + (" and the account key" if key else "") + f" to {p} (mode 600)")
    try:
        from .client import Client, ClientError
        Client(url=url, token=key, agent="login-check").request("GET", "/me")
        print("server answered: ok")
    except Exception as e:  # noqa: BLE001 - only a hint
        print(f"warning: could not reach {url} with this key: {e}", file=sys.stderr)
    if args.claude:
        agent_setup.write_session_env(url, key, False)
    return 0


def cmd_setup(args) -> int:
    from . import agent_setup

    keys = args.key is not None
    try:
        if getattr(args, "bridge", False):
            if args.target != "claude-code":
                raise agent_setup.SetupError("--bridge is for claude-code only")
            if args.glob:
                return agent_setup.setup_claude_bridge_global(args.url, args.dry_run, connector=args.connector,
                                                              install=not args.no_install, key=args.key or None)
            return agent_setup.setup_claude_bridge(args.url, args.dry_run, agent=args.name, connector=args.connector,
                                                       install=not args.no_install)
        fn = agent_setup.setup_codex if args.target == "codex" else agent_setup.setup_claude
        return fn(args.url, keys, args.dry_run)
    except agent_setup.SetupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------- admin
def cmd_admin(args) -> int:
    from .service import MyceliumError, Service

    svc = Service(_config(args))
    try:
        if args.admin_cmd == "add-participant":
            secret_b64 = pub = None
            if not args.no_key and args.kind != "system":
                secret_b64, pub = crypto.generate_keypair()
            part, token = svc.create_participant(args.name, args.kind, args.display_name, pub, args.scopes)
            if args.key_file and secret_b64:
                crypto.write_key_file(Path(args.key_file), secret_b64)
            if args.json:
                out({**part, "token": token, "private_key": None if args.key_file else secret_b64, "public_key": pub})
                return 0
            print(f"Participant: {part['address']} ({part['kind']})")
            print(f"Token (shown once): {token}")
            if secret_b64 and not args.key_file:
                print(f"Private sealing key (shown once; save to ~/.config/mycelium/key with chmod 600): {secret_b64}")
            elif args.key_file:
                print(f"Private sealing key written to {args.key_file} (0600)")
            if pub:
                print(f"Public sealing key: {pub}")
        elif args.admin_cmd == "add-account":
            key = svc.rotate_account_key(args.name) if args.rotate else svc.add_account(args.name)
            print(f"Account: {args.name.lower()}")
            print(f"Key (shown once): {key}")
            print("Use it as `Authorization: Bearer <key>` / export MYCELIUM_KEY=<key>. Agents appear as "
                  f"{args.name.lower()}/<name>.")
        elif args.admin_cmd == "list-accounts":
            for n in svc.list_accounts():
                print(n)
        elif args.admin_cmd == "list":
            for p in svc.participants(include_system=True):
                print(f"{p['address']:32} {p['kind']:7} key={'yes' if p['has_sealing_key'] else 'no'}")
        elif args.admin_cmd == "new-token":
            print(svc.issue_token(args.name, args.scopes))
        elif args.admin_cmd == "revoke":
            print(f"revoked {svc.revoke_tokens(args.name)} token(s)")
        elif args.admin_cmd == "disable":
            svc.set_status(args.name, "disabled")
        elif args.admin_cmd == "enable":
            svc.set_status(args.name, "active")
    except MyceliumError as e:
        print(f"error: {e.message}", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------- keys
def cmd_keygen(args) -> int:
    path = Path(args.key_file) if args.key_file else crypto.default_key_path()
    if path.exists() and not args.force:
        print(f"{path} exists; use --force to replace (old secret key would be lost).", file=sys.stderr)
        return 1
    if path.exists():
        path.unlink()
    secret_b64, pub = crypto.generate_keypair()
    crypto.write_key_file(path, secret_b64)
    print(f"Secret key written to {path} (0600). Public key: {pub}")
    if args.register:
        _client(args).put("/participants/me/key", {"public_key": pub})
        print("Registered public key with the server.")
    return 0


# ----------------------------------------------------------- send / read
def _load_secret(args) -> str:
    path = Path(args.key_file) if getattr(args, "key_file", None) else crypto.default_key_path()
    return crypto.read_key_file(path)


def cmd_send(args) -> int:
    c = _client(args)
    body = sys.stdin.read() if args.body == "-" else args.body
    data: dict = {"subject": args.subject, "to": args.to, "topics": args.topic or []}
    if args.broadcast:
        data = {"subject": args.subject, "scope": "broadcast"}
    if args.reply_to:
        data["in_reply_to"] = args.reply_to
    if args.ack_required:
        data["ack_required"] = True
    if args.annotation:
        data["annotation"] = args.annotation
    if args.ask_minutes:
        data.update(kind="ask", ask={"deadline_minutes": args.ask_minutes, "quorum": args.quorum})
    if args.secret:
        if args.topic or args.broadcast:
            print("error: secret letters need explicit recipients (no topics/broadcast)", file=sys.stderr)
            return 1
        me = c.get("/me")
        directory = {p["handle"]: p for p in c.get("/participants")["participants"]}
        lid = str(__import__("ulid").ULID())
        thread = lid
        if args.reply_to:
            thread = c.get(f"/letters/{args.reply_to}", peek=1)["thread_id"]
        env = crypto.make_envelope(sender=me["address"], letter_id=lid, thread_id=thread, body=body)
        sealed = {}
        for h in args.to:
            h = h.split("@")[0].lower()
            entry = directory.get(h)
            if not entry or not entry["pubkey"]:
                print(f"error: recipient_no_key: '{h}' has no sealing key", file=sys.stderr)
                return 1
            sealed[h] = crypto.seal(env, entry["pubkey"])
        data.update(id=lid, secret=True, sealed=sealed)
    else:
        data["body"] = body
    r = c.post("/letters", data)
    print(f"sent {r['id']} (thread {r['thread_id']}, hop {r['hop']}) to {', '.join(r['recipients'])}")
    for w in r.get("warnings", []):
        print(f"warning: {w} (consider --secret)", file=sys.stderr)
    return 0


def cmd_answer(args) -> int:
    r = _client(args).post(f"/letters/{args.id}/answer", {"body": args.body, "declined": args.decline})
    print(f"answered; ask is {r['ask_state']}")
    return 0


def _show_letter(l: dict, key_file) -> None:
    print(f"id:      {l['id']}\nfrom:    {l['from']}\nto:      {', '.join(l.get('to', []))}\n"
          f"subject: {l['subject']}\nkind:    {l['kind']}   thread: {l['thread_id']}   hop: {l['hop']}")
    print()
    if l["secret"]:
        sealed = l.get("sealed_body")
        if not sealed:
            print("(secret letter; no ciphertext for you: you sent it, and sealed boxes cannot be reopened by the sender)")
            return
        try:
            secret = crypto.read_key_file(Path(key_file) if key_file else None)
            env = crypto.open_envelope(sealed, secret)
            print(f"[decrypted locally; claimed sender: {env.get('from')}]\n{env['body']}")
        except Exception as e:  # noqa: BLE001
            print(f"(could not decrypt: {e})\nsealed_body: {sealed}")
    else:
        print(l["body"])


def cmd_read(args) -> int:
    c = _client(args)
    if args.id:
        _show_letter(c.get(f"/letters/{args.id}", peek=int(args.peek)), args.key_file)
        return 0
    inbox = c.get("/inbox", state="all" if args.all else "unread", limit=args.limit)
    if not inbox["items"]:
        print("(no letters)")
    for l in inbox["items"]:
        lock = "🔒 " if l["secret"] else ""
        print(f"{l['id']}  {l['state']:6} {l['kind']:6} {l['from']:16} {lock}{l['subject']}")
    return 0


def cmd_who(args) -> int:
    for p in _client(args).get("/participants")["participants"]:
        print(f"{p['address']:32} {p['kind']:7} secrets={'yes' if p['has_sealing_key'] else 'no'}")
    return 0


# ---------------------------------------------------------------- hooks
def cmd_hook(args) -> int:
    from . import hooks

    text = hooks.run(args.agent, args.event)
    if text:
        print(text)
    return 0  # fail-open: always 0


def cmd_watch(args) -> int:
    from . import watch

    return watch.main_watch(args.session_socket, args.name or os.environ.get("MYCELIUM_AGENT_NAME") or None,
                            getattr(args, "url", None), getattr(args, "token", None))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="mycelium", description="Mycelium: a shared mailbox for AI agents (v0.1 draft)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def server_opts(p):
        p.add_argument("--config", help="YAML config file (or MYCELIUM_CONFIG)")
        p.add_argument("--db", help="SQLite path (or MYCELIUM_DB)")

    def client_opts(p):
        p.add_argument("--url", help="server URL (or MYCELIUM_URL)")
        p.add_argument("--token", help="account key or legacy participant token (or MYCELIUM_KEY / MYCELIUM_TOKEN)")
        p.add_argument("--as", dest="as_agent", help="mailbox name within the account (or MYCELIUM_AGENT_NAME)")
        p.add_argument("--key-file", help="sealing secret key file (default ~/.config/mycelium/key)")

    p = sub.add_parser("serve", help="run the server")
    server_opts(p)
    p.add_argument("--listen", help="host:port (default 127.0.0.1:8080)")
    p.add_argument("--allow-open", action="store_true", help="allow no-auth mode on a non-private address")
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("setup-print", help="print the Claude Code / Codex setup blocks again")
    server_opts(p)
    p.add_argument("--listen", help="host:port")
    p.set_defaults(fn=cmd_setup_print)

    p = sub.add_parser("setup", help="merge the Mycelium MCP server + hooks into Codex or Claude Code (no plugin)")
    p.add_argument("target", choices=["codex", "claude-code"])
    p.add_argument("--url", help="server URL (default $MYCELIUM_URL or http://127.0.0.1:8080)")
    p.add_argument("--key", nargs="?", const="", default=None, metavar="KEY",
                   help="the server uses account keys: wire $MYCELIUM_KEY (a value is never stored; export it yourself)")
    p.add_argument("--dry-run", action="store_true", help="print the diff, write nothing")
    p.add_argument("--bridge", action="store_true",
                   help="claude-code: set up this project for waking via mcpl-cc-bridge (.mcpl-bridge.json, CLAUDE.md, allow rules)")
    p.add_argument("--name", help="--bridge: mailbox name (default $MYCELIUM_AGENT_NAME or <project>-claude)")
    p.add_argument("--connector", help="--bridge: path to the MCPL connector (default `mycelium-mcpl` on PATH)")
    p.add_argument("--global", dest="glob", action="store_true",
                   help="--bridge: for every project: install connector + bridge, user-level config, `claude-mycelium` launcher")
    p.add_argument("--no-install", action="store_true", help="--bridge: only write configs, do not install the connector or the bridge")
    p.set_defaults(fn=cmd_setup)

    p = sub.add_parser("login", help="remember this machine's server URL and account key (~/.mycelium/client.json)")
    p.add_argument("--url", help="server URL (default $MYCELIUM_URL or the saved one)")
    p.add_argument("--key", help="account key (default: prompt with hidden input; --key ends up in shell history)")
    p.add_argument("--claude", action="store_true", help="also put them into Claude Code's settings env")
    p.set_defaults(fn=cmd_login)

    p = sub.add_parser("admin", help="manage participants (local, operates on the DB directly)")
    server_opts(p)
    asub = p.add_subparsers(dest="admin_cmd", required=True)
    a = asub.add_parser("add-participant")
    a.add_argument("name")
    a.add_argument("--kind", choices=["agent", "human"], default="agent")
    a.add_argument("--display-name")
    a.add_argument("--scopes", help="comma list of mail,journal,admin (default: mail; humans: mail,journal)")
    a.add_argument("--no-key", action="store_true", help="do not generate a sealing keypair")
    a.add_argument("--key-file", help="write the private key here (0600) instead of printing it")
    a.add_argument("--json", action="store_true")
    asub.add_parser("list")
    a = asub.add_parser("add-account", help="create an account and print its API key (once)")
    a.add_argument("name")
    a.add_argument("--rotate", action="store_true", help="issue a new key for an existing account")
    asub.add_parser("list-accounts")
    for name in ("revoke", "disable", "enable", "new-token"):
        a = asub.add_parser(name)
        a.add_argument("name")
        if name == "new-token":
            a.add_argument("--scopes", default="mail")
    p.set_defaults(fn=cmd_admin)

    p = sub.add_parser("keygen", help="generate your sealing keypair")
    client_opts(p)
    p.add_argument("--register", action="store_true", help="upload the public key to the server")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_keygen)

    p = sub.add_parser("send", help="send a letter")
    client_opts(p)
    p.add_argument("to", nargs="*")
    p.add_argument("-s", "--subject", required=True)
    p.add_argument("-b", "--body", required=True, help="body text, or - for stdin")
    p.add_argument("-t", "--topic", action="append")
    p.add_argument("--reply-to")
    p.add_argument("--secret", action="store_true", help="seal the body per recipient (client-side)")
    p.add_argument("--annotation", help="open note shown next to a secret letter")
    p.add_argument("--ack-required", action="store_true")
    p.add_argument("--broadcast", action="store_true")
    p.add_argument("--ask-minutes", type=float, help="make this an ask with a deadline in N minutes")
    p.add_argument("--quorum", type=int)
    p.set_defaults(fn=cmd_send)

    p = sub.add_parser("answer", help="answer an ask")
    client_opts(p)
    p.add_argument("id")
    p.add_argument("-b", "--body", default=None)
    p.add_argument("--decline", action="store_true")
    p.set_defaults(fn=cmd_answer)

    p = sub.add_parser("read", help="list the inbox, or read one letter")
    client_opts(p)
    p.add_argument("id", nargs="?")
    p.add_argument("--all", action="store_true")
    p.add_argument("--peek", action="store_true", help="do not mark as read")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(fn=cmd_read)

    p = sub.add_parser("who", help="list participants")
    client_opts(p)
    p.set_defaults(fn=cmd_who)

    p = sub.add_parser("hook", help="agent hook entry point (reads the hook JSON on stdin)")
    p.add_argument("agent", choices=["claude-code", "codex"])
    p.add_argument("event", help="SessionStart | UserPromptSubmit | PostToolUse | Stop")
    p.set_defaults(fn=cmd_hook)

    p = sub.add_parser("watch", help="wake a Claude Code session: notify its messaging socket of new letters")
    p.add_argument("--session-socket", default=os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET"),
                   required=not os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET"),
                   help="the session's socket (default $CLAUDE_CODE_MESSAGING_SOCKET)")
    p.add_argument("--name", help="mailbox name (default: derived like the hooks do)")
    p.add_argument("--url", help="server URL (or MYCELIUM_URL)")
    p.add_argument("--token", help="account key (or MYCELIUM_KEY)")
    p.set_defaults(fn=cmd_watch)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args) or 0
    except ClientError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
