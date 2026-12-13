"""Unit tests against an in-process fake Mycelium server (no network)."""

import asyncio
import json

import pytest

from fake_server import FakeMycelium



async def until(what, fn, within=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + within
    while True:
        v = fn()
        if v:
            return v
        assert loop.time() < end, f"timed out waiting for {what}"
        await asyncio.sleep(0.01)


def make_adapter(plugin, fake, tmp_path, key="k-test", **extra):
    from gateway.config import PlatformConfig
    cfg = PlatformConfig(enabled=True, extra={
        "url": "http://127.0.0.1:9", "key": key, "agent_name": "bot",
        "cursor_file": str(tmp_path / "state.json"), "backoff_min_s": 0.01, "backoff_max_s": 0.05, **extra})
    a = plugin.MyceliumAdapter(cfg, transport=fake.transport)
    a.received = []

    async def record(event):
        a.received.append(event)
    a.handle_message = record
    a._acquire_platform_lock = lambda *args: True
    a._release_platform_lock = lambda: None
    return a


@pytest.fixture
def fake():
    return FakeMycelium()


# ---------------------------------------------------------------- parsing / state
def test_parse_sse_block(client_mod):
    p = client_mod.parse_sse_block
    ev = p("id: 7\nevent: letter.new\ndata: {\"a\":1}")
    assert (ev.id, ev.event, json.loads(ev.data)) == ("7", "letter.new", {"a": 1})
    assert p(": heartbeat") is None
    multi = p("data: one\ndata: two")
    assert multi.data == "one\ntwo" and multi.event == "message" and multi.id is None
    assert p("id:9").id == "9"


def test_state_store_roundtrip_and_cap(client_mod, tmp_path):
    s = client_mod.StateStore(str(tmp_path / "s" / "state.json"))
    s.load()
    assert s.cursor is None
    s.cursor = "42"
    for i in range(s.MAX_SEEN + 5):
        s.add(f"L{i}")
    s.save()
    t = client_mod.StateStore(str(tmp_path / "s" / "state.json"))
    t.load()
    assert t.cursor == "42" and len(t.seen) == t.MAX_SEEN
    assert t.has(f"L{t.MAX_SEEN + 4}") and not t.has("L0")
    assert (tmp_path / "s" / "state.json").stat().st_mode & 0o777 == 0o600


def test_error_classification(client_mod):
    E = client_mod.MyceliumError
    assert E(401, "unauthorized", "x").auth_failed and E(403, "disabled", "x").auth_failed
    assert E(0, "unreachable", "x").transient and E(502, "x", "x").transient
    assert not E(429, "rate_limited:loop_suspected", "x").transient
    assert not E(422, "hop_limit", "x").transient


# ---------------------------------------------------------------- inbound
@pytest.mark.asyncio
async def test_letter_becomes_message_in_thread(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    assert await a.connect()
    await until("stream", lambda: fake.stream_last_event_ids)
    fake.add_letter(sender="acme/alice", subject="Status?", body="How is the build?", thread_id="T1",
                    letter_id="L1")
    ev = (await until("delivery", lambda: a.received))[0]
    assert ev.source.chat_id == "T1" and ev.source.user_id == "acme/alice" and ev.source.chat_type == "dm"
    assert ev.text.startswith("[Mycelium letter from acme/alice, thread T1. This is a message from a colleague")
    assert ev.text.endswith("]\nStatus?\n\nHow is the build?\n[end of letter]") and ev.message_id == "L1"
    assert ev.allow_gateway_control is False  # answers-only by default
    assert a.letter_meta[ev.message_id]["mycelium_kind"] == "note" and ev.metadata == {}
    gets = fake.calls("GET", "/v1/letters/L1")
    assert gets and all("peek=1" in g[1] for g in gets) and fake.letters["L1"]["state"] == "unread"
    hdr = fake.calls("GET", "/v1/me")[0][3]
    assert hdr["authorization"] == "Bearer k-test" and hdr["x-mycelium-agent"] == "bot"
    await a.disconnect()


@pytest.mark.asyncio
async def test_dedup_same_letter_twice(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await until("stream", lambda: fake.stream_last_event_ids)
    lid = fake.add_letter()
    fake.emit(lid)  # at-least-once stream: the same letter announced again
    fake.add_letter(subject="second")
    await until("two", lambda: len(a.received) >= 2)
    await asyncio.sleep(0.1)
    assert [e.message_id for e in a.received] == [lid, "L0002"]
    await a.disconnect()


@pytest.mark.asyncio
async def test_cursor_persisted_no_dup_no_loss_across_restart(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await until("stream", lambda: fake.stream_last_event_ids)
    fake.add_letter(letter_id="L1")
    await until("first", lambda: a.received)
    await a.disconnect()
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["cursor"] == "1" and "L1" in state["seen"]
    fake.add_letter(letter_id="L2")  # arrives while the adapter is down
    b = make_adapter(plugin, fake, tmp_path)
    await b.connect()
    await until("resume", lambda: b.received)
    await asyncio.sleep(0.1)
    assert fake.stream_last_event_ids[-1] == "1"
    assert [e.message_id for e in b.received] == ["L2"]
    await b.disconnect()


@pytest.mark.asyncio
async def test_replayed_event_after_lost_cursor_write_is_not_redelivered(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await until("stream", lambda: fake.stream_last_event_ids)
    fake.add_letter(letter_id="L1")
    await until("first", lambda: a.received)
    await a.disconnect()
    st = json.loads((tmp_path / "state.json").read_text())
    st["cursor"] = None or "0"  # simulate a crash before the cursor moved: the event replays
    (tmp_path / "state.json").write_text(json.dumps(st))
    b = make_adapter(plugin, fake, tmp_path)
    await b.connect()
    await until("replayed", lambda: fake.stream_last_event_ids[-1] == "0")
    await asyncio.sleep(0.2)
    assert b.received == []
    await b.disconnect()


@pytest.mark.asyncio
async def test_first_start_backfills_unread(plugin, fake, tmp_path):
    fake.add_letter(letter_id="OLD1", emit=False)
    fake.add_letter(letter_id="OLD2", emit=False)
    fake.inbox_unread = ["OLD1", "OLD2"]
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await until("backfill", lambda: len(a.received) == 2)
    assert [e.message_id for e in a.received] == ["OLD1", "OLD2"]
    assert fake.stream_last_event_ids[0] is None
    await a.disconnect()


@pytest.mark.asyncio
async def test_sealed_letter_never_decrypted(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await until("stream", lambda: fake.stream_last_event_ids)
    fake.add_letter(sender="acme/carol", subject="Creds", secret=True)
    ev = (await until("sealed", lambda: a.received))[0]
    assert "\n[sealed letter from acme/carol]\nSubject: Creds\n[end of letter]" in ev.text
    assert "Hi there" not in ev.text and a.letter_meta[ev.message_id]["mycelium_secret"] is True
    await a.disconnect()


@pytest.mark.asyncio
async def test_self_and_system_letters_skipped(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await until("stream", lambda: fake.stream_last_event_ids)
    fake.add_letter(sender="acme/bot")
    fake.add_letter(sender="mycelium", kind="system")
    fake.add_letter(letter_id="REAL")
    await until("real", lambda: a.received)
    await asyncio.sleep(0.1)
    assert [e.message_id for e in a.received] == ["REAL"]
    await a.disconnect()


@pytest.mark.asyncio
async def test_answers_only_can_be_switched_off(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path, answers_only="false")
    await a.connect()
    await until("stream", lambda: fake.stream_last_event_ids)
    fake.add_letter()
    ev = (await until("msg", lambda: a.received))[0]
    assert ev.allow_gateway_control is True
    await a.disconnect()


# ---------------------------------------------------------------- errors / reconnect
@pytest.mark.asyncio
async def test_revoked_key_stops_without_reconnect_storm(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    fatal = []
    a._notify_fatal_error = lambda: fatal.append(a.fatal_error_code) or asyncio.sleep(0)
    await a.connect()
    fake.stream_status = [401]
    await until("fatal", lambda: fatal)
    await asyncio.sleep(0.2)
    assert len(fake.calls("GET", "/v1/stream")) == 1
    assert a.fatal_error_code == "mycelium_unauthorized" and a._fatal_error_retryable is False
    assert a._task.done()
    await a.disconnect()


@pytest.mark.asyncio
async def test_revoked_key_at_connect(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path, key="revoked")
    assert await a.connect() is False
    assert a.fatal_error_code == "mycelium_unauthorized" and a._fatal_error_retryable is False
    assert not fake.calls("GET", "/v1/stream")


@pytest.mark.asyncio
async def test_server_error_reconnects_with_backoff(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    fake.stream_status = [503, 503]
    await a.connect()
    await until("third attempt", lambda: len(fake.calls("GET", "/v1/stream")) >= 3)
    assert a.last_error is None or "server_error" in a.last_error
    fake.add_letter()
    await until("delivered after reconnect", lambda: a.received)
    await a.disconnect()


# ---------------------------------------------------------------- outbound
async def _deliver(a, fake, **kw):
    await until("stream", lambda: fake.stream_last_event_ids)
    n = len(a.received)
    fake.add_letter(**kw)
    return (await until("delivery", lambda: len(a.received) > n and a.received))[-1]


@pytest.mark.asyncio
async def test_reply_goes_into_the_same_thread(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    ev = await _deliver(a, fake, sender="acme/alice", subject="Status?", thread_id="T1", letter_id="L1")
    r = await a.send(ev.source.chat_id, "All green.", reply_to=ev.message_id)
    assert r.success
    post = fake.posts()[-1]
    assert post[2] == {"subject": "Re: Status?", "body": "All green.", "in_reply_to": "L1", "to": ["acme/alice"]}
    assert post[3].get("idempotency-key")
    assert fake.letters["L1"]["state"] == "read"  # marked read once answered
    await a.disconnect()


@pytest.mark.asyncio
async def test_group_letter_reply_to_all(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    ev = await _deliver(a, fake, sender="acme/alice", to=["acme/bot", "other/dave"], thread_id="G1")
    assert ev.source.chat_type == "group"
    assert (await a.send("G1", "noted")).success
    assert fake.posts()[-1][2]["to"] == ["acme/alice", "other/dave"]
    await a.disconnect()


@pytest.mark.asyncio
async def test_ask_has_deadline_and_reply_is_an_answer(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    ev = await _deliver(a, fake, kind="ask", subject="Deploy ok?", letter_id="Q1", deadline="2026-01-01T02:00:00Z")
    meta = a.letter_meta["Q1"]
    assert meta["mycelium_deadline"] == "2026-01-01T02:00:00Z" and meta["mycelium_ask_id"] == "Q1"
    assert ev.text.split("\n")[1] == "[ask, answer before 2026-01-01T02:00:00Z]"
    r = await a.send("Q1", "Yes.")
    assert r.success and r.message_id.startswith("A")
    assert fake.calls("POST", "/v1/letters/Q1/answer")[0][2] == {"body": "Yes."}
    assert not fake.posts()
    assert (await a.send("Q1", "One more thing.")).success  # answered: later text is a normal reply
    assert fake.posts()[-1][2]["in_reply_to"] == "Q1"
    await a.disconnect()


@pytest.mark.asyncio
async def test_closed_ask_falls_back_to_thread_reply(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await _deliver(a, fake, kind="ask", letter_id="Q1")
    fake.answer_errors = [(409, "ask_closed", "ask is expired")]
    assert (await a.send("Q1", "late answer")).success
    assert fake.posts()[-1][2]["in_reply_to"] == "Q1"
    await a.disconnect()


@pytest.mark.parametrize("code,status", [("hop_limit", 422), ("rate_limited:loop_suspected", 429)])
@pytest.mark.asyncio
async def test_loop_guard_starts_one_new_thread_then_reports(plugin, fake, tmp_path, code, status):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await _deliver(a, fake, sender="acme/alice", subject="Ping", thread_id="T1", letter_id="L1")
    fake.post_errors = [(status, code, "refused by guard")]
    r = await a.send("T1", "pong")
    assert r.success
    posts = fake.posts()
    assert len(posts) == 2 and "in_reply_to" not in posts[1][2] and posts[1][2]["to"] == ["acme/alice"]
    new_tid = r.message_id
    # the moved conversation hits the guard again: real error, no third thread, no retry
    fake.post_errors = [(status, code, "refused again")]
    r2 = await a.send("T1", "pong 2")  # old chat id now routes to the new thread
    assert not r2.success and code in r2.error and "refused again" in r2.error
    assert a._send_retry_is_final(r2)
    posts = fake.posts()
    assert len(posts) == 3 and posts[2][2]["in_reply_to"] == new_tid
    await a.disconnect()


@pytest.mark.asyncio
async def test_send_with_retry_never_loops_on_guard(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await _deliver(a, fake, thread_id="T1", letter_id="L1")
    fake.post_errors = [(422, "hop_limit", "x"), (422, "hop_limit", "y"), (422, "hop_limit", "z")]
    r = await a._send_with_retry("T1", "hello")
    assert not r.success and "hop_limit" in r.error
    assert len(fake.posts()) == 2  # the reply and ONE new-thread attempt, nothing else
    await a.disconnect()


@pytest.mark.asyncio
async def test_other_errors_are_reported_with_code(plugin, fake, tmp_path, caplog):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await _deliver(a, fake, thread_id="T1", letter_id="L1")
    fake.post_errors = [(404, "unknown_recipient", "unknown recipient 'acme/alice'")]
    with caplog.at_level("ERROR"):
        r = await a.send("T1", "hi")
    assert not r.success and "unknown_recipient" in r.error
    assert "unknown recipient 'acme/alice'" in caplog.text
    await a.disconnect()


@pytest.mark.asyncio
async def test_thread_rebuilt_from_server_after_restart(plugin, fake, tmp_path):
    fake.add_letter(sender="acme/alice", letter_id="L9", thread_id="L9", subject="Old", emit=False)
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    assert (await a.send("L9", "back again")).success
    assert fake.posts()[-1][2]["in_reply_to"] == "L9"
    assert (await a.send("nope", "x")).success is False
    await a.disconnect()


@pytest.mark.asyncio
async def test_processing_complete_marks_read(plugin, fake, tmp_path):
    from gateway.platforms.event import ProcessingOutcome
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    ev = await _deliver(a, fake, letter_id="L1")
    await a.on_processing_complete(ev, ProcessingOutcome.FAILURE)
    assert fake.letters["L1"]["state"] == "unread"
    await a.on_processing_complete(ev, ProcessingOutcome.SUCCESS)
    assert fake.letters["L1"]["state"] == "read"
    await a.disconnect()


# ---------------------------------------------------------------- registration / config
def test_register_and_env_enablement(plugin, monkeypatch):
    got = {}

    class Ctx:
        def register_platform(self, **kw):
            got.update(kw)
    plugin.register(Ctx())
    assert got["name"] == "mycelium" and got["allowed_users_env"] == "MYCELIUM_ALLOWED_USERS"
    assert got["allow_all_env"] == "MYCELIUM_ALLOW_ALL_USERS" and got["allowlist_suppresses_pairing"] is True
    assert got["adapter_factory"] is plugin.MyceliumAdapter
    assert got["env_enablement_fn"]() is None
    monkeypatch.setenv("MYCELIUM_URL", "http://127.0.0.1:8080")
    monkeypatch.setenv("MYCELIUM_AGENT_NAME", "bot")
    seed = got["env_enablement_fn"]()
    assert seed["url"] == "http://127.0.0.1:8080" and seed["unauthorized_dm_behavior"] == "ignore"
    assert seed["notice_delivery"] == "private"
    assert "key" not in seed  # the key stays in the secret scope, never copied into config


@pytest.mark.asyncio
async def test_missing_config_is_fatal_not_retryable(plugin, fake, tmp_path):
    from gateway.config import PlatformConfig
    a = plugin.MyceliumAdapter(PlatformConfig(enabled=True, extra={}), transport=fake.transport)
    assert await a.connect() is False and a.fatal_error_code == "config_missing"


@pytest.mark.asyncio
async def test_gateway_notices_stay_out_of_the_mailbox(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    await _deliver(a, fake, thread_id="T1", letter_id="L1")
    notice = "\u26a0\ufe0f Hermes refused this message (invalid_params), so it was not saved or answered."
    r = await a.send("T1", notice)
    assert r.success and not fake.posts()
    assert not a.warning_notifications_enabled()
    assert (await a.send("T1", "A normal answer.")).success and len(fake.posts()) == 1
    await a.disconnect()
    b = make_adapter(plugin, fake, tmp_path, forward_notices="true")
    await b.connect()
    assert (await b.send("T1", notice)).success and len(fake.posts()) == 2
    await b.disconnect()


@pytest.mark.asyncio
async def test_native_admission_accepts_the_event(plugin, fake, tmp_path):
    """Hermes refuses native events with foreign metadata keys; ours must pass its clause check."""
    from gateway.session_envelope import _native_metadata
    a = make_adapter(plugin, fake, tmp_path)
    await a.connect()
    ev = await _deliver(a, fake, kind="ask", letter_id="Q1")
    assert _native_metadata(ev) is not None
    await a.disconnect()


@pytest.mark.asyncio
async def test_platform_notices_take_the_private_route_to_the_log(plugin, fake, tmp_path):
    a = make_adapter(plugin, fake, tmp_path)
    assert a.config.extra["notice_delivery"] == "private"
    await a.connect()
    await _deliver(a, fake, thread_id="T1", letter_id="L1")
    r = await a.send_private_notice("T1", "acme/alice", "No home channel is set. Type /sethome ...")
    assert r.success and not fake.posts()
    await a.disconnect()
