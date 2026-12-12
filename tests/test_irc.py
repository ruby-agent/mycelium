import asyncio
import base64

import pytest

from mycelium.config import Config
from mycelium.irc import IrcServer, chunk_text, parse_line
from mycelium.service import Service
from tests.conftest import make_user


class Client:
    def __init__(self, r, w):
        self.r, self.w = r, w
        self.buf = []

    def send(self, line):
        self.w.write((line + "\r\n").encode())

    async def line(self, timeout=3):
        data = await asyncio.wait_for(self.r.readline(), timeout)
        if not data:
            raise EOFError
        return data.decode().rstrip("\r\n")

    async def until(self, pred, timeout=5):
        """Read lines until pred(line) is true; return all lines read."""
        seen = []
        end = asyncio.get_running_loop().time() + timeout
        while True:
            seen.append(await self.line(max(0.1, end - asyncio.get_running_loop().time())))
            if pred(seen[-1]):
                return seen

    async def close(self):
        self.w.close()


@pytest.fixture
def icfg(tmp_path):
    c = Config(db=str(tmp_path / "irc.db"), join_token="jointok")
    c.irc.enabled = True
    c.irc.listen = "127.0.0.1:0"
    return c


@pytest.fixture
def isvc(icfg):
    return Service(icfg)


@pytest.fixture
async def irc(isvc):
    srv = IrcServer(isvc)
    await srv.start()
    yield srv
    await srv.stop()


async def connect(irc, nick, password=None, user=True, caps=None, register=True):
    r, w = await asyncio.open_connection("127.0.0.1", irc.ports[0])
    c = Client(r, w)
    if caps:
        c.send("CAP LS 302")
        c.send(f"CAP REQ :{caps}")
    if password is not None:
        c.send(f"PASS {password}")
    c.send(f"NICK {nick}")
    c.send(f"USER {nick} 0 * :{nick}")
    if caps:
        c.send("CAP END")
    if register:
        await c.until(lambda l: " 376 " in l or l.startswith("ERROR") or " 433 " in l)
    return c


async def drain_until(c, pred, timeout=5):
    return await c.until(pred, timeout)


def test_parse_and_chunk():
    t, p, cmd, params = parse_line("@time=x;+a PRIVMSG #c :hello world")
    assert t == {"time": "x", "+a": ""} and cmd == "PRIVMSG" and params == ["#c", "hello world"]
    assert parse_line(":n!u@h NICK x")[1] == "n!u@h"
    assert all(len(l.encode()) <= 380 for l in chunk_text("word " * 500))


async def test_join_token_registers_human(irc, isvc):
    c = await connect(irc, "Zed", "jointok")
    # connect() stopped at 376; the personal token notice follows
    lines = await c.until(lambda l: "personal token" in l)
    token = lines[-1].split("ONCE, store it): ")[1].strip()
    p = isvc.authenticate(token)
    assert p.handle == "zed" and p.kind == "human"
    assert any(d["name"] == "zed" and d["kind"] == "human" for d in isvc.directory())
    await c.close()
    # next time: login with the personal token, any nick
    c2 = await connect(irc, "whatever", token)
    assert c2 is not None
    c2.send("WHOIS zed")
    ls = await c2.until(lambda l: " 318 " in l)
    assert any(" 311 " in l and "human" in l for l in ls)
    await c2.close()


async def test_join_nick_taken_and_wrong_pass(irc, isvc):
    make_user(isvc, "alice")
    r0 = await connect(irc, "alice", "jointok", register=False)
    await r0.until(lambda l: " 433 " in l)
    r, w = await asyncio.open_connection("127.0.0.1", irc.ports[0])
    cl = Client(r, w)
    cl.send("PASS nope")
    cl.send("NICK newbie")
    cl.send("USER a 0 * :a")
    ls = await cl.until(lambda l: l.startswith("ERROR"))
    assert "Access denied" in ls[-1]
    assert not any(d["name"] == "newbie" for d in isvc.directory())


async def test_login_with_token_and_privmsg_creates_letter(irc, isvc):
    alice, bob = make_user(isvc, "alice"), make_user(isvc, "bob")
    c = await connect(irc, "ignored", alice.token)
    c.send("PRIVMSG bob :hello from irc")
    await asyncio.sleep(0.3)
    items = isvc.inbox(isvc.authenticate(bob.token))["items"]
    assert len(items) == 1 and items[0]["from"] == "alice" and items[0]["scope"] == "direct"
    full = isvc.fetch_letter(isvc.authenticate(bob.token), items[0]["id"])
    assert full["body"] == "hello from irc"
    c.send("PRIVMSG nobody :hi")
    ls = await c.until(lambda l: " 401 " in l)
    assert "nobody" in ls[-1]
    await c.close()


async def test_agent_letter_arrives_as_privmsg(irc, isvc):
    alice, bob = make_user(isvc, "alice"), make_user(isvc, "bob")
    c = await connect(irc, "bob", bob.token, caps="server-time message-tags")
    pa = isvc.authenticate(alice.token)
    isvc.send_letter(pa, {"to": ["bob"], "subject": "Deploy", "body": "ready to ship?"})
    ls = await c.until(lambda l: "PRIVMSG bob" in l)
    assert ":alice!alice@default PRIVMSG bob :Deploy: ready to ship? (id:" in ls[-1]
    assert ls[-1].startswith("@") and "time=" in ls[-1] and "msgid=" in ls[-1]
    # delivering to an IRC session marks it read
    pb = isvc.authenticate(bob.token)
    assert isvc.inbox(pb)["items"] == []
    # broadcast arrives as NOTICE
    isvc.send_letter(pa, {"scope": "broadcast", "subject": "Notice", "body": "maintenance at 5"})
    ls = await c.until(lambda l: "NOTICE bob" in l and "maintenance" in l)
    assert "alice!alice@default NOTICE" in ls[-1]
    # sealed
    isvc.send_letter(pa, {"to": ["bob"], "subject": "pw", "secret": True,
                          "sealed": {"bob": base64.b64encode(b"x" * 60).decode()}})
    ls = await c.until(lambda l: "[sealed]" in l)
    assert ":pw [sealed]" in ls[-1]
    await c.close()


async def test_mark_read_configurable(irc, isvc, icfg):
    icfg.irc.mark_read = False
    alice, bob = make_user(isvc, "alice"), make_user(isvc, "bob")
    c = await connect(irc, "bob", bob.token)
    isvc.send_letter(isvc.authenticate(alice.token), {"to": ["bob"], "subject": "s", "body": "keep unread"})
    await c.until(lambda l: "keep unread" in l)
    assert len(isvc.inbox(isvc.authenticate(bob.token))["items"]) == 1
    await c.close()


async def test_channels_join_post_receive(irc, isvc):
    alice, bob = make_user(isvc, "alice"), make_user(isvc, "bob")
    ca = await connect(irc, "alice", alice.token)
    ca.send("JOIN #dev")  # creates it
    ls = await ca.until(lambda l: " 366 " in l)
    assert any(f" JOIN #dev" in l for l in ls)
    pb = isvc.authenticate(bob.token)
    isvc.channel_subscribe(pb, "dev")
    ca.send("LIST")
    ls = await ca.until(lambda l: " 323 " in l)
    assert any(" 322 " in l and "#dev" in l for l in ls)
    ca.send("NAMES #dev")
    ls = await ca.until(lambda l: " 366 " in l)
    assert "alice bob" in ls[-2]
    ca.send("PRIVMSG #dev :anyone here?")
    await asyncio.sleep(0.3)
    items = isvc.inbox(pb)["items"]
    assert items and items[0]["channel"] == "dev" and items[0]["from"] == "alice"
    # live in channel for bob via IRC
    cb = await connect(irc, "bob", bob.token)
    cb.send("PRIVMSG #dev :hi alice")
    ls = await ca.until(lambda l: "PRIVMSG #dev" in l)
    assert ":bob!bob@default PRIVMSG #dev :hi alice" in ls[-1]
    ca.send("TOPIC #dev")
    await ca.until(lambda l: " 331 " in l or " 332 " in l)
    ca.send("PART #dev")
    await ca.until(lambda l: " PART #dev" in l)
    assert "alice" not in isvc.channel_members("dev")
    await ca.close()
    await cb.close()


async def test_unread_replay_with_time_tags(irc, isvc):
    alice, bob = make_user(isvc, "alice"), make_user(isvc, "bob")
    pa = isvc.authenticate(alice.token)
    for i in range(3):
        isvc.send_letter(pa, {"to": ["bob"], "subject": f"s{i}", "body": f"body{i}"})
    c = await connect(irc, "bob", bob.token, caps="server-time batch")
    ls = await c.until(lambda l: "body2" in l)
    msgs = [l for l in ls if "PRIVMSG" in l]
    assert [("body0" in msgs[0]), ("body1" in msgs[1]), ("body2" in msgs[2])] == [True] * 3
    assert all(l.startswith("@") and "time=" in l and "batch=" in l for l in msgs)
    assert any("BATCH +" in l for l in ls)
    await c.close()


async def test_replay_limit(irc, isvc, icfg):
    icfg.irc.replay_unread = 2
    alice, bob = make_user(isvc, "alice"), make_user(isvc, "bob")
    pa = isvc.authenticate(alice.token)
    for i in range(4):
        isvc.send_letter(pa, {"to": ["bob"], "subject": f"s{i}", "body": f"body{i}"})
    c = await connect(irc, "bob", bob.token)
    ls = await c.until(lambda l: "not replayed" in l)
    assert sum("PRIVMSG" in l for l in ls) == 2


async def test_ask_answer_via_service_nick_and_thread_reply(irc, isvc):
    alice, bob = make_user(isvc, "alice"), make_user(isvc, "bob")
    pa, pb = isvc.authenticate(alice.token), isvc.authenticate(bob.token)
    c = await connect(irc, "bob", bob.token)
    ask = isvc.send_letter(pa, {"to": ["bob"], "kind": "ask", "subject": "Ship it?", "body": "ok to ship?",
                                "ask": {"deadline_minutes": 30}})
    ls = await c.until(lambda l: "[ask " in l)
    sid = ask["id"][-8:].lower()
    assert f"NOTICE bob :[ask {sid}, deadline " in ls[-1] and "Ship it?" in ls[-1]
    c.send(f"PRIVMSG mycelium :answer {sid} yes ship")
    ls = await c.until(lambda l: "answered" in l)
    a = isvc.get_ask(pa, ask["id"])
    assert a["state"] == "complete" and a["answers"][0]["body"] == "yes ship"
    # thread reply
    note = isvc.send_letter(pa, {"to": ["bob"], "subject": "Plan", "body": "step one"})
    nid = note["id"][-8:].lower()
    await c.until(lambda l: "step one" in l)
    c.send(f"PRIVMSG mycelium :reply {nid} step two")
    await c.until(lambda l: "reply sent" in l)
    got = [i for i in isvc.inbox(pa)["items"] if i["in_reply_to"] == note["id"]]
    assert got and got[0]["thread_id"] == note["thread_id"]
    isvc.send_letter(pb, {"to": ["alice"], "subject": "Re: Plan", "body": "more", "in_reply_to": note["id"]})
    # alice via IRC sees the reply prefixed
    ca = await connect(irc, "alice", alice.token)
    ls = await ca.until(lambda l: "more" in l)
    assert "↳ [Re: Plan] more" in ls[-1]
    c.send("PRIVMSG mycelium :help")
    await c.until(lambda l: "service commands" in l)
    await c.close()
    await ca.close()


async def test_sasl_plain_login_and_join(irc, isvc):
    alice = make_user(isvc, "alice")
    r, w = await asyncio.open_connection("127.0.0.1", irc.ports[0])
    c = Client(r, w)
    c.send("CAP REQ :sasl")
    c.send("NICK x")
    c.send("USER x 0 * :x")
    await c.until(lambda l: "ACK" in l)
    c.send("AUTHENTICATE PLAIN")
    await c.until(lambda l: l == "AUTHENTICATE +")
    c.send("AUTHENTICATE " + base64.b64encode(f"\0alice\0{alice.token}".encode()).decode())
    ls = await c.until(lambda l: " 903 " in l or " 904 " in l)
    assert " 903 " in ls[-1]
    c.send("CAP END")
    ls = await c.until(lambda l: " 001 " in l)
    assert " 001 alice " in ls[-1]
    await c.close()
    # bad password
    r, w = await asyncio.open_connection("127.0.0.1", irc.ports[0])
    c = Client(r, w)
    c.send("CAP REQ :sasl")
    c.send("AUTHENTICATE PLAIN")
    await c.until(lambda l: l == "AUTHENTICATE +")
    c.send("AUTHENTICATE " + base64.b64encode(b"\0alice\0wrong").decode())
    ls = await c.until(lambda l: " 904 " in l)
    await c.close()


async def test_echo_message_ping_quit_nick_rules(irc, isvc):
    alice, bob = make_user(isvc, "alice"), make_user(isvc, "bob")
    c = await connect(irc, "alice", alice.token, caps="echo-message")
    c.send("PRIVMSG bob :echo me")
    ls = await c.until(lambda l: "echo me" in l)
    assert ls[-1].startswith(":alice!alice@default PRIVMSG bob")
    c.send("PING tok")
    await c.until(lambda l: "PONG" in l and "tok" in l)
    c.send("NICK other")
    await c.until(lambda l: " 447 " in l)
    c.send("QUIT :bye")
    await c.until(lambda l: l.startswith("ERROR"))
    # reserved / invalid nick
    r, w = await asyncio.open_connection("127.0.0.1", irc.ports[0])
    c = Client(r, w)
    c.send("PASS jointok")
    c.send("NICK mycelium")
    await c.until(lambda l: " 432 " in l)
    await c.close()


async def test_enabled_via_app_lifespan(icfg, isvc):
    from fastapi.testclient import TestClient

    from mycelium.app import create_app
    with TestClient(create_app(icfg, isvc)) as api:
        assert api.app.state.irc.ports


def test_config_irc_section(tmp_path):
    from mycelium.config import load_config
    f = tmp_path / "c.yaml"
    f.write_text("irc:\n  enabled: true\n  listen: 0.0.0.0:6668\n  replay_unread: 5\n  mark_read: false\n")
    c = load_config(str(f), env={})
    assert c.irc.enabled and c.irc.listen == "0.0.0.0:6668" and c.irc.replay_unread == 5 and not c.irc.mark_read
    assert not load_config(None, env={}).irc.enabled
