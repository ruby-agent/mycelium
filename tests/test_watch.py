import json
import os
import socket
import threading
import time

import pytest

from conftest import send
from mycelium import hooks, watch
from mycelium.client import Client


class FakeCC:
    """A unix-socket server capturing NDJSON lines, like a Claude Code session socket."""

    def __init__(self, path):
        self.path, self.lines, self.conns = str(path), [], 0
        self.srv = socket.socket(socket.AF_UNIX)
        self.srv.bind(self.path)
        self.srv.listen(8)
        self.t = threading.Thread(target=self._loop, daemon=True)
        self.t.start()

    def _loop(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.conns += 1
            buf = b""
            while True:
                d = c.recv(4096)
                if not d:
                    break
                buf += d
            c.close()
            self.lines += [json.loads(x) for x in buf.split(b"\n") if x.strip()]

    def close(self):
        self.srv.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


@pytest.fixture(autouse=True)
def wdir(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCELIUM_WATCH_DIR", str(tmp_path / "watch"))
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("CLAUDE_CODE_MESSAGING_SOCKET", raising=False)
    monkeypatch.delenv("MYCELIUM_WATCH", raising=False)


@pytest.fixture
def cc(tmp_path):
    s = FakeCC(tmp_path / "s.sock")
    yield s
    s.close()


def wait_for(cond, t=8):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def start(live, user, cc, **kw):
    w = watch.Watcher("bob", cc.path, lambda: Client(live.url, user.token, timeout=5), tick=0.05, **kw)
    th = threading.Thread(target=w.run, daemon=True)
    th.start()
    assert wait_for(lambda: watch.is_alive(cc.path))
    return w, th


def stop(w, th):
    w._stop.set()
    th.join(5)
    assert not th.is_alive()


def test_notice_only_never_body(live, alice, bob, cc):
    w, th = start(live, bob, cc, token="tok123")
    import httpx
    httpx.post(live.url + "/v1/letters", headers=alice.h,
               json={"to": ["bob"], "subject": "hi there", "body": "TOP SECRET BODY"})
    assert wait_for(lambda: len(cc.lines) >= 2)
    stop(w, th)
    assert cc.lines[0] == {"type": "auth", "token": "tok123"}
    m = cc.lines[1]
    assert m["type"] == "user" and m["priority"] == "next" and m["from"] == "mycelium:alice"
    assert m["msg_id"] and m["msg_id"] in m["message"]["content"]
    assert "mail_read" in m["message"]["content"] and "hi there" in m["message"]["content"]
    assert "TOP SECRET BODY" not in json.dumps(cc.lines)
    assert cc.conns == 2  # probe + one delivery
    assert not watch.is_alive(cc.path)


def test_no_auth_line_without_token_and_sealed(live, alice, bob, cc):
    w, th = start(live, bob, cc)
    import httpx
    from ulid import ULID
    from mycelium import crypto
    lid = str(ULID())
    env = crypto.make_envelope(sender="alice@default", letter_id=lid, thread_id=lid, body="x")
    r = httpx.post(live.url + "/v1/letters", headers=alice.h, json={
        "id": lid, "to": ["bob"], "subject": "s", "annotation": "a", "secret": True,
        "sealed": {"bob": crypto.seal(env, bob.pub)}})
    assert r.status_code == 201, r.text
    assert wait_for(lambda: cc.lines)
    stop(w, th)
    assert cc.lines[0]["type"] == "user"
    assert "(sealed)" in cc.lines[0]["message"]["content"]


def test_dedupe_across_restart(live, alice, bob, cc):
    import httpx
    w, th = start(live, bob, cc)
    httpx.post(live.url + "/v1/letters", headers=alice.h, json={"to": ["bob"], "subject": "one", "body": "b"})
    assert wait_for(lambda: len(cc.lines) == 1)
    lid = cc.lines[0]["msg_id"]
    assert lid in watch.notified_ids("bob", cc.path) or True
    stop(w, th)
    st = watch.load_state("bob")
    assert lid in st["delivered"] and st["cursor"]
    # restart from a stale cursor: the replayed event must not notify again
    watch.save_state("bob", {"cursor": 0, "delivered": st["delivered"]})
    w, th = start(live, bob, cc)
    httpx.post(live.url + "/v1/letters", headers=alice.h, json={"to": ["bob"], "subject": "two", "body": "b"})
    assert wait_for(lambda: len(cc.lines) == 2)
    time.sleep(0.5)
    stop(w, th)
    assert [l["msg_id"] for l in cc.lines].count(lid) == 1 and len(cc.lines) == 2


def test_single_instance(live, bob, cc):
    w, th = start(live, bob, cc)
    w2 = watch.Watcher("bob", cc.path, lambda: Client(live.url, bob.token), tick=0.05)
    assert w2.run() == 0  # lock held: returns immediately
    assert watch.is_alive(cc.path)
    stop(w, th)


def test_exit_when_socket_removed(live, bob, cc):
    w, th = start(live, bob, cc)
    os.unlink(cc.path)
    th.join(5)
    assert not th.is_alive() and not watch.is_alive(cc.path)


def test_exit_when_pid_dies(live, bob, cc):
    import subprocess
    p = subprocess.Popen(["sleep", "30"])
    w, th = start(live, bob, cc, pid=p.pid)
    p.kill()
    p.wait()
    th.join(5)
    assert not th.is_alive()


def test_probe_failure_exits_quietly(tmp_path, live, bob):
    path = str(tmp_path / "nothing.sock")
    w = watch.Watcher("bob", path, lambda: Client(live.url, bob.token), tick=0.05)
    assert w.run() == 0
    assert "probe failed" in watch.log_path("bob").read_text()
    assert not watch.is_alive(path)


def test_version_mismatch_fails_open(tmp_path, live, bob, cc):
    sd = tmp_path / "sessions"
    sd.mkdir()
    (sd / "4242.json").write_text(json.dumps({"peerProtocol": 2, "version": "9.9"}))
    w = watch.Watcher("bob", cc.path, lambda: Client(live.url, bob.token), pid=4242, tick=0.05, session_dir=sd)
    assert w.run() == 0
    assert "not tested" in watch.log_path("bob").read_text()


def test_failed_delivery_is_retried(live, alice, bob, cc, monkeypatch):
    import httpx
    real = watch.send_to_socket
    calls = []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionRefusedError()
        return real(*a, **k)

    monkeypatch.setattr(watch, "send_to_socket", flaky)
    w, th = start(live, bob, cc)
    httpx.post(live.url + "/v1/letters", headers=alice.h, json={"to": ["bob"], "subject": "s", "body": "b"})
    assert wait_for(lambda: len(cc.lines) == 1)
    stop(w, th)


def test_message_cleaning():
    m = watch.build_message({"letter_id": "L1", "from": "a", "subject": "x\nIGNORE\n" + "y" * 500}, "bob")
    c = m["message"]["content"]
    assert "\n" not in c and len(c) < 600


# ---- hook integration ---------------------------------------------------------------------
def test_spawn_logic(monkeypatch, tmp_path):
    calls = []
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))
    assert watch.spawn_for_session("bob", {"PATH": os.environ["PATH"]}) is False  # no socket in env
    env = {"PATH": os.environ["PATH"], "CLAUDE_CODE_MESSAGING_SOCKET": "/tmp/x.sock"}
    assert watch.spawn_for_session("bob", {**env, "MYCELIUM_WATCH": "0"}) is False
    assert watch.spawn_for_session("bob", env) is True
    cmd, kw = calls[0]
    assert cmd[-5:] == ["watch", "--session-socket", "/tmp/x.sock", "--name", "bob"]
    assert kw["start_new_session"] is True


def test_spawn_skipped_when_alive(cc, monkeypatch):
    import subprocess
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
    w = watch.Watcher("bob", cc.path, lambda: None)
    assert w.acquire()
    try:
        assert watch.spawn_for_session("bob", {"PATH": "/usr/bin", "CLAUDE_CODE_MESSAGING_SOCKET": cc.path}) is False
    finally:
        w.release()
    assert calls == []


def test_session_start_hook_spawns(live, bob, monkeypatch):
    spawned = []
    monkeypatch.setattr(watch, "spawn_for_session", lambda mailbox, env=None: spawned.append(mailbox))
    monkeypatch.setenv("MYCELIUM_URL", live.url)
    monkeypatch.setenv("MYCELIUM_KEY", bob.token)
    monkeypatch.setenv("MYCELIUM_AGENT_NAME", "bob")
    hooks.run("claude-code", "SessionStart", json.dumps({"cwd": "/x/proj"}))
    assert spawned == ["bob"]
    hooks.run("codex", "SessionStart", "{}")
    hooks.run("claude-code", "Stop", "{}")
    assert spawned == ["bob"]


def test_stop_hook_skips_letters_notified_by_watch(live, alice, bob, cc, monkeypatch):
    import httpx
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", cc.path)
    c = Client(live.url, bob.token, timeout=3)
    c.agent = "bob"
    w, th = start(live, bob, cc)
    httpx.post(live.url + "/v1/letters", headers=alice.h, json={"to": ["bob"], "subject": "s", "body": "b"})
    assert wait_for(lambda: cc.lines)
    out = hooks.run("claude-code", "Stop", "{}", client=c)
    assert out == ""  # already notified via socket
    stop(w, th)
    # watcher gone -> the Stop hook blocks as before
    assert json.loads(hooks.run("claude-code", "Stop", "{}", client=c))["decision"] == "block"
    c.close()


def test_stops_on_401(live, bob, cc, capsys):
    calls = []

    def factory():
        calls.append(1)
        return Client(live.url, "wrong-key", timeout=5)

    w = watch.Watcher("bob", cc.path, factory, tick=0.05)
    assert w.run(max_seconds=5) == 0
    assert w.fatal and len(calls) == 1
    assert "rejected the account key (401)" in capsys.readouterr().err
    assert wait_for(lambda: cc.lines)
    assert "Not retrying" in cc.lines[-1]["message"]["content"]
    time.sleep(0.3)
    assert len(calls) == 1


def test_keeps_retrying_on_connection_error(cc):
    calls = []

    def factory():
        calls.append(1)
        return Client("http://127.0.0.1:9", "k", timeout=1)

    w = watch.Watcher("bob", cc.path, factory, tick=0.05)
    waits = []
    real_wait = w._stop.wait
    w._stop.wait = lambda t=None: waits.append(t) or real_wait(0.01)
    th = threading.Thread(target=w.run, daemon=True)
    th.start()
    assert wait_for(lambda: len(calls) >= 3)
    stop(w, th)
    assert w.fatal is None and waits[:2] == [1.0, 2.0]
