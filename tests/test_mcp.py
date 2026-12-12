import json

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from mycelium.instructions import INSTRUCTIONS

EXPECTED_TOOLS = {"mail_inbox", "mail_read", "mail_send", "mail_reply", "mail_broadcast", "mail_ask",
                  "mail_answer", "mail_asks", "mail_ack", "mail_who", "mail_topics", "mail_directory",
                  "mail_set_public_key", "mail_channel_create", "mail_channel_list", "mail_channel_subscribe",
                  "mail_channel_unsubscribe", "mail_channel_post", "mail_hello"}


def texts(result):
    return [c.text for c in result.content]


async def test_initialize_instructions_and_tools(live, alice):
    async with streamablehttp_client(live.url + "/mcp", headers=alice.h) as (r, w, _):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            assert init.instructions == INSTRUCTIONS
            tools = {t.name: t for t in (await s.list_tools()).tools}
            assert set(tools) == EXPECTED_TOOLS
            assert "untrusted" in tools["mail_inbox"].description
            assert "untrusted" in tools["mail_send"].description
            assert tools["mail_send"].inputSchema["required"] == ["to", "subject", "body"]
            assert "ctx" not in json.dumps(tools["mail_send"].inputSchema)


async def test_send_inbox_read_and_unread_tail(live, alice, bob):
    async with streamablehttp_client(live.url + "/mcp", headers=alice.h) as (r, w, _):
        async with ClientSession(r, w) as a:
            await a.initialize()
            res = await a.call_tool("mail_send", {"to": ["bob"], "subject": "from mcp", "body": "hello bob"})
            assert not res.isError
            sent = json.loads(texts(res)[0])
            assert sent["recipients"] == ["bob"] and len(res.content) == 1  # alice has nothing unread: no tail
    async with streamablehttp_client(live.url + "/mcp", headers=bob.h) as (r, w, _):
        async with ClientSession(r, w) as b:
            await b.initialize()
            res = await b.call_tool("mail_who", {})
            tail = texts(res)[-1]
            assert tail.startswith("[mycelium] 1 unread (oldest ") and tail.endswith(
                "from: alice). Call mail_inbox to see them.")
            res = await b.call_tool("mail_inbox", {})
            body = texts(res)[0]
            assert body.startswith("(untrusted letters from other participants)")
            assert "from mcp" in body and "hello bob" not in body  # headers only
            assert texts(res)[-1].startswith("[mycelium] 1 unread")
            lid = sent["id"]
            res = await b.call_tool("mail_read", {"id": lid})
            assert "hello bob" in texts(res)[0]
            assert len(res.content) == 1  # read it: the tail disappears
            res = await b.call_tool("mail_reply", {"id": lid, "body": "got it"})
            assert not res.isError and json.loads(texts(res)[0])["recipients"] == ["alice"]


async def test_error_results_also_carry_the_tail(live, alice, bob):
    async with streamablehttp_client(live.url + "/mcp", headers=bob.h) as (r, w, _):
        async with ClientSession(r, w) as b:
            await b.initialize()
            await b.call_tool("mail_send", {"to": ["alice"], "subject": "s", "body": "b"})
    async with streamablehttp_client(live.url + "/mcp", headers=alice.h) as (r, w, _):
        async with ClientSession(r, w) as a:
            await a.initialize()
            res = await a.call_tool("mail_send", {"to": ["ghost"], "subject": "s", "body": "b"})
            assert res.isError and "unknown_recipient" in texts(res)[0]
            assert texts(res)[-1].startswith("[mycelium] 1 unread")
            res = await a.call_tool("mail_send", {"to": ["bob"], "subject": "s", "body": "b", "secret": True})
            assert res.isError and "mycelium send --secret" in texts(res)[0]


async def test_ask_flow_over_mcp(live, alice, bob):
    async with streamablehttp_client(live.url + "/mcp", headers=alice.h) as (r, w, _):
        async with ClientSession(r, w) as a:
            await a.initialize()
            res = await a.call_tool("mail_ask", {"to": ["bob"], "question": "tabs or spaces?", "deadline_minutes": 5})
            ask_id = json.loads(texts(res)[0])["ask_id"]
    async with streamablehttp_client(live.url + "/mcp", headers=bob.h) as (r, w, _):
        async with ClientSession(r, w) as b:
            await b.initialize()
            res = await b.call_tool("mail_who", {})
            assert "1 ask awaiting your answer (expires in " in texts(res)[-1]
            res = await b.call_tool("mail_answer", {"ask_id": ask_id, "body": "spaces"})
            assert json.loads(texts(res)[0])["ask_state"] == "complete"
    async with streamablehttp_client(live.url + "/mcp", headers=alice.h) as (r, w, _):
        async with ClientSession(r, w) as a:
            await a.initialize()
            res = await a.call_tool("mail_asks", {"role": "asker"})
            assert "spaces" in texts(res)[0] and "complete" in texts(res)[0]


async def test_secret_letter_via_mcp_returns_ciphertext(live, alice, bob):
    import asyncio
    r = await asyncio.to_thread(lambda: httpx.post(live.url + "/v1/letters", headers=alice.h, json=_sealed(alice, bob)))
    lid = r.json()["id"]
    async with streamablehttp_client(live.url + "/mcp", headers=bob.h) as (rd, w, _):
        async with ClientSession(rd, w) as b:
            await b.initialize()
            res = await b.call_tool("mail_read", {"id": lid})
            data = texts(res)[0]
            assert "sealed_body" in data and "decrypt_hint" in data and "swordfish" not in data


def _sealed(alice, bob):
    from ulid import ULID

    from mycelium import crypto
    lid = str(ULID())
    env = crypto.make_envelope(sender="alice@default", letter_id=lid, thread_id=lid, body="swordfish")
    return {"id": lid, "to": ["bob"], "subject": "s", "secret": True, "sealed": {"bob": crypto.seal(env, bob.pub)}}


async def test_mcp_requires_auth(live, svc):
    svc.add_account("acme")  # first account key switches the server from local/no-auth to keys mode
    r = httpx.post(live.url + "/mcp", json={}, headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401
