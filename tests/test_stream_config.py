import asyncio
import json

import httpx
import pytest

from mycelium.config import load_config


async def read_events(live, user, want, headers=None, params=None, timeout=8):
    """Collect SSE events from /v1/stream until `want` events (non-comment) arrived."""
    got = []
    async with httpx.AsyncClient(timeout=None) as c:
        async with c.stream("GET", live.url + "/v1/stream", headers={**user.h, **(headers or {})},
                            params=params) as r:
            assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
            cur = {}

            async def consume():
                async for line in r.aiter_lines():
                    if line.startswith(":"):
                        continue
                    if not line:
                        if cur:
                            got.append(dict(cur)); cur.clear()
                            if len(got) >= want:
                                return
                        continue
                    k, _, v = line.partition(": ")
                    cur[k] = v

            await asyncio.wait_for(consume(), timeout)
    return got


async def test_sse_pushes_headers_only(live, alice, bob):
    async def later():
        await asyncio.sleep(0.5)
        await asyncio.to_thread(httpx.post, live.url + "/v1/letters", headers=alice.h,
                                json={"to": ["bob"], "subject": "pushed", "body": "BODYTEXT"})
    t = asyncio.create_task(later())
    evs = await read_events(live, bob, 1)
    await t
    e = evs[0]
    assert e["event"] == "letter.new" and e["id"].isdigit()
    data = json.loads(e["data"])
    assert data["subject"] == "pushed" and data["from"] == "alice" and data["unread_total"] == 1
    assert data["secret"] is False and "BODYTEXT" not in e["data"]


async def test_sse_resume_with_last_event_id(live, alice, bob):
    base = httpx.get(live.url + "/v1/events?cursor=0&wait=0", headers=bob.h).json()["cursor"]
    for s in ("one", "two"):
        httpx.post(live.url + "/v1/letters", headers=alice.h, json={"to": ["bob"], "subject": s, "body": "b"})
    first = await read_events(live, bob, 2, params={"cursor": base})
    assert [json.loads(e["data"])["subject"] for e in first] == ["one", "two"]
    # reconnect with Last-Event-ID = first event: the server replays everything after it
    replay = await read_events(live, bob, 1, headers={"Last-Event-ID": first[0]["id"]})
    assert json.loads(replay[0]["data"])["subject"] == "two"
    httpx.post(live.url + "/v1/letters", headers=alice.h, json={"to": ["bob"], "subject": "three", "body": "b"})
    resumed = await read_events(live, bob, 1, headers={"Last-Event-ID": first[1]["id"]})
    assert json.loads(resumed[0]["data"])["subject"] == "three"


async def test_sse_requires_auth_and_origin(live, bob, svc):
    svc.add_account("acme")  # keys mode
    async with httpx.AsyncClient() as c:
        assert (await c.get(live.url + "/v1/stream")).status_code == 401
        r = await c.get(live.url + "/v1/stream", headers={**bob.h, "Origin": "https://evil.example"})
        assert r.status_code == 403


def test_config_defaults_file_and_env(tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text("db: /data/m.db\nlisten: 0.0.0.0:9000\njournal:\n  show_bodies: false\n"
                 "limits:\n  letters_per_hour: 5\n  max_hop: 3\nallowed_origins: ['https://app.example']\n")
    c = load_config(f, env={})
    assert (c.db, c.port, c.host, c.show_bodies) == ("/data/m.db", 9000, "0.0.0.0", False)
    assert c.limits.letters_per_hour == 5 and c.limits.max_hop == 3 and c.limits.asks_per_hour == 5
    c = load_config(f, env={"MYCELIUM_DB": "/x.db", "MYCELIUM_JOURNAL_SHOW_BODIES": "true"})
    assert c.db == "/x.db" and c.show_bodies is True
    d = load_config(None, env={})
    assert d.show_bodies is True and d.listen == "127.0.0.1:8080"
    f.write_text("limits:\n  bogus: 1\n")
    with pytest.raises(ValueError):
        load_config(f, env={})
