import assert from 'node:assert/strict';
import { after, before, describe, it } from 'node:test';
import { randomBytes } from 'node:crypto';
import { FULL_POLICY as FULL, Api, TestServer, connectorWithHost, until, type Host } from './harness.js';

const LIMITED = { effectiveCapabilities: ['tools'], deniedCapabilities: [], enabled: ['mycelium'], disabled: [] };
let server: TestServer;
const hosts: Host[] = [];
let n = 0;
const uniq = (p: string) => `${p}${++n}`;

before(async () => { server = await TestServer.start(); });
after(async () => { for (const h of hosts) h.close(); await server.destroy(); });

const unreadLetters = (inbox: any): any[] => inbox.letters ?? inbox.items;
async function pair() {
  const alice = await server.participant(uniq('alice'));
  const bob = await server.participant(uniq('bob'));
  return { alice, bob };
}
async function hostFor(p: Api, opts: Parameters<typeof connectorWithHost>[2] = {}) {
  const wait = opts.mcpl !== false && (opts.policy === undefined || opts.policy === FULL);
  const h = await connectorWithHost(server, p.token, opts);
  hosts.push(h);
  if (wait) {
    await until('registration', () => h.registers.length > 0);
    await until('stream connected', async () => (await h.call('mycelium_status')).streamConnected);
  }
  return h;
}

describe('mycelium-mcpl', () => {
  it('local no-auth mode: MYCELIUM_AGENT_NAME alone identifies the mailbox', async () => {
    const name = uniq('agentx');
    const h = await connectorWithHost(server, '', { env: { MYCELIUM_AGENT_NAME: name } });
    hosts.push(h);
    await until('registration', () => h.registers.length > 0);
    await until('stream connected', async () => (await h.call('mycelium_status')).streamConnected);
    const dir = await fetch(`${server.url}/v1/directory`, { headers: { 'X-Mycelium-Agent': 'viewer' } }).then((r) => r.json()) as any;
    assert.ok(dir.participants.some((x: any) => x.name.endsWith(`/${name}`)));
  });

  it('registers dm, asks and one channel per subscription', async () => {
    const { alice, bob } = await pair();
    const ch = uniq('lab');
    await bob.req('POST', '/channels', { name: ch });
    await alice.req('POST', '/channels', { name: uniq('other') }); // alice is not bob; bob is not in it
    const h = await hostFor(bob);
    assert.equal((h.receipt as any).accepted, true);
    assert.ok((h.init.capabilities.experimental.mcpl.featureSets as any[]).length > 0);
    const reg = h.registers[0]!;
    const ids = reg.map((c) => c.id);
    assert.ok(ids.includes('mycelium:asks') && ids.includes(`mycelium:#${ch}`));
    assert.ok(ids.includes(`mycelium:dm:${alice.handle}`));
    assert.ok(!ids.includes(`mycelium:dm:${bob.handle}`), 'no dm channel to myself');
    assert.ok(!ids.includes('mycelium:dm'), 'old single dm channel is gone');
    assert.equal(reg.find((c) => c.id === `mycelium:dm:${alice.handle}`)!.label, `DM with ${alice.handle}`);
    for (const c of reg) {
      assert.equal(c.direction, 'bidirectional');
      assert.equal(c.initiallyOpen, true);
    }
  });

  it('pushes a new letter as channels/incoming and marks nothing read', async () => {
    const { alice, bob } = await pair();
    const h = await hostFor(bob);
    const sent = await alice.send({ to: [bob.handle], subject: 'Hello Bob', body: 'the body text' });
    const m = await until('incoming', () => h.incoming[0]);
    assert.equal(m.channelId, `mycelium:dm:${alice.handle}`);
    assert.equal(m.messageId, sent.id);
    assert.equal(m.threadId, sent.thread_id);
    assert.equal(m.author.id, alice.handle);
    assert.equal(m.content[0]!.text, 'Hello Bob\n\nthe body text');
    assert.equal(m.metadata.letterId, sent.id);
    assert.equal(m.metadata.threadId, sent.thread_id);
    assert.equal(m.metadata.kind, 'note');
    const inbox = await bob.inbox('unread');
    assert.equal(inbox.letters?.length ?? inbox.items?.length ?? inbox.count, 1, JSON.stringify(inbox));
  });

  it('shows sealed placeholder for secret letters', async () => {
    const { alice, bob } = await pair();
    const h = await hostFor(bob);
    await alice.send({ to: [bob.handle], subject: 'Top secret', secret: true, sealed: { [bob.handle]: randomBytes(80).toString('base64') } });
    const m = await until('incoming', () => h.incoming[0]);
    assert.equal(m.content[0]!.text, 'Top secret\n\n[sealed — use mail_read]');
    assert.equal(m.metadata.kind, 'note');
  });

  it('publishes a dm reply into the right thread', async () => {
    const { alice, bob } = await pair();
    const h = await hostFor(bob);
    const t1 = await alice.send({ to: [bob.handle], subject: 'First thread', body: 'one' });
    const t2 = await alice.send({ to: [bob.handle], subject: 'Second thread', body: 'two' });
    await until('two incoming', () => h.incoming.length === 2);
    const dm = `mycelium:dm:${alice.handle}`;
    const res = await h.publish(dm, h.conversationFor(dm, t1.thread_id), 'reply to the first\nmore', { metadata: { threadId: t1.thread_id } });
    assert.equal(res.delivered, true);
    assert.ok(res.messageId);
    const inbox = (await alice.inbox('unread')) as any;
    const letters = inbox.letters ?? inbox.items;
    const reply = letters.find((l: any) => l.id === res.messageId);
    assert.ok(reply, JSON.stringify(inbox));
    assert.equal(reply.thread_id, t1.thread_id);
    assert.notEqual(reply.thread_id, t2.thread_id);
    assert.equal(reply.subject, 'reply to the first');
    // no hint: the most recently active open thread with that partner (t1, just replied in)
    const res2 = await h.publish(dm, 'whatever', 'no hint here');
    const l2 = unreadLetters(await alice.inbox('unread')).find((l: any) => l.id === res2.messageId);
    assert.equal(l2.thread_id, t1.thread_id);
    // unknown dm channel: refused
    assert.equal((await h.publish('mycelium:dm:nobody-here', 'c', 'x')).delivered, false);
  });

  it('starts a new direct letter from the host when no thread is open', async () => {
    const { alice, bob } = await pair();
    const h = await hostFor(bob, { env: { MYCELIUM_DM_THREAD_MINUTES: '30' } });
    const long = 'x'.repeat(100);
    const res = await h.publish(`mycelium:dm:${alice.handle}`, 'c-new', `${long}\nline two\nline three`);
    assert.equal(res.delivered, true);
    const l = unreadLetters(await alice.inbox('unread')).find((x: any) => x.id === res.messageId);
    assert.ok(l, 'lands at the right recipient');
    assert.equal(l.from, bob.handle);
    assert.equal(l.subject.length, 80);
    const full = await alice.req('GET', `/letters/${res.messageId}`);
    assert.equal(full.body, 'line two\nline three');
    // a follow-up inside the window continues that thread
    const res2 = await h.publish(`mycelium:dm:${alice.handle}`, 'c-new', 'second message');
    const l2 = unreadLetters(await alice.inbox('unread')).find((x: any) => x.id === res2.messageId);
    assert.equal(l2.thread_id, l.thread_id);
  });

  it('starts a new thread when the open thread is older than the window', async () => {
    const { alice, bob } = await pair();
    const h = await hostFor(bob, { env: { MYCELIUM_DM_THREAD_MINUTES: '0.0005' } }); // 30 ms
    const t = await alice.send({ to: [bob.handle], subject: 'old', body: 'b' });
    await until('incoming', () => h.incoming[0]);
    await new Promise((r) => setTimeout(r, 200));
    const res = await h.publish(`mycelium:dm:${alice.handle}`, 'c', 'fresh start\nbody');
    const l = unreadLetters(await alice.inbox('unread')).find((x: any) => x.id === res.messageId);
    assert.notEqual(l.thread_id, t.thread_id);
  });

  it('routes group letters to a group channel and replies to all', async () => {
    const { alice, bob } = await pair();
    const carol = await server.participant(uniq('carol'));
    const h = await hostFor(bob);
    const sent = await alice.send({ to: [bob.handle, carol.handle], subject: 'Trio', body: 'hi both' });
    const m = await until('group incoming', () => h.incoming[0]);
    assert.ok(m.channelId.startsWith('mycelium:group:'), m.channelId);
    const reg = await until('group registered', () => h.changes.find((x) => x.added?.some((d) => d.id === m.channelId)));
    assert.match(String((reg.added![0] as any).label), new RegExp(`${alice.handle}.*${carol.handle}|${carol.handle}.*${alice.handle}`));
    const res = await h.publish(m.channelId, h.conversationFor(m.channelId, sent.thread_id), 'reply all\nbody');
    assert.equal(res.delivered, true);
    for (const p of [alice, carol]) {
      const l = unreadLetters(await p.inbox('unread')).find((x: any) => x.id === res.messageId);
      assert.ok(l, `${p.handle} got the reply`);
      assert.equal(l.thread_id, sent.thread_id);
    }
  });

  it('registers a dm channel when a new participant joins the directory', async () => {
    const { bob } = await pair();
    const h = await hostFor(bob);
    const dave = await server.participant(uniq('dave'));
    const c = await until('dm channels/changed', () => h.changes.find((x) => x.added?.some((d) => d.id === `mycelium:dm:${dave.handle}`)));
    assert.ok(c);
  });

  it('pushes channel posts and posts to a channel (with thread hint)', async () => {
    const { alice, bob } = await pair();
    const ch = uniq('room');
    await alice.req('POST', '/channels', { name: ch });
    await bob.req('PUT', `/channels/${ch}/subscription`);
    const h = await hostFor(bob);
    const id = `mycelium:#${ch}`;
    assert.ok(h.registers[0]!.some((c) => c.id === id));
    const post = await alice.req('POST', `/channels/${ch}/posts`, { subject: 'News', body: 'channel body' });
    const m = await until('channel incoming', () => h.incoming.find((x) => x.channelId === id));
    assert.equal(m.messageId, post.id);
    assert.equal(m.metadata.channel, ch);
    // plain post from the host
    const out = await h.publish(id, 'whatever', 'hello channel\nbody here');
    assert.equal(out.delivered, true);
    const aliceInbox: any = await alice.inbox('unread');
    const got = (aliceInbox.letters ?? aliceInbox.items).find((l: any) => l.id === out.messageId);
    assert.ok(got);
    assert.equal(got.channel, ch);
    assert.notEqual(got.thread_id, post.thread_id);
    // threadId hint replies into the incoming thread
    const rep = await h.publish(id, 'whatever', 'threaded reply', { metadata: { threadId: post.thread_id } });
    assert.equal(rep.delivered, true);
    const th = await bob.req('GET', `/threads/${post.thread_id}`);
    assert.ok(th.letters.some((l: any) => l.id === rep.messageId));
  });

  it('pushes asks with askId/deadline and answers the most recent ask', async () => {
    const { alice, bob } = await pair();
    const h = await hostFor(bob);
    const ask = await alice.send({ to: [bob.handle], subject: 'Which colour?', body: 'red or blue', ask: { deadline_minutes: 30 } });
    const m = await until('ask incoming', () => h.incoming[0]);
    assert.equal(m.channelId, 'mycelium:asks');
    assert.equal(m.metadata.kind, 'ask');
    assert.equal(m.metadata.askId, ask.id);
    assert.ok(Date.parse(m.metadata.deadline) > Date.now());
    const res = await h.publish('mycelium:asks', h.conversationFor('mycelium:asks', ask.thread_id), 'blue');
    assert.equal(res.delivered, true);
    const a = await alice.req('GET', `/asks/${ask.id}`);
    assert.equal(a.answers.length, 1);
    assert.equal(a.answers[0].from, bob.handle);
    assert.equal(a.answers[0].body, 'blue');
    assert.equal((await h.publish('mycelium:asks', 'c', 'again')).delivered, false);
  });

  it('announces subscription changes with channels/changed', async () => {
    const { alice, bob } = await pair();
    const ch = uniq('late');
    await alice.req('POST', '/channels', { name: ch });
    const h = await hostFor(bob);
    assert.ok(!h.registers[0]!.some((c) => c.id === `mycelium:#${ch}`));
    await bob.req('PUT', `/channels/${ch}/subscription`);
    const c = await until('channels/changed', () => h.changes.find((x) => x.added?.some((d) => d.id === `mycelium:#${ch}`)));
    assert.ok(c);
    await bob.req('DELETE', `/channels/${ch}/subscription`);
    await until('removal', () => h.changes.find((x) => x.removed?.includes(`mycelium:#${ch}`)));
  });

  it('plain MCP mode logs that push is unavailable', async () => {
    const { bob } = await pair();
    const h = await hostFor(bob, { mcpl: false });
    await until('log', () => /push is unavailable/.test(h.stderr()));
    assert.equal(h.init.capabilities.experimental, undefined);
    const tools: any = await h.request('tools/list', {});
    assert.deepEqual(tools.tools.map((t: any) => t.name), ['mycelium_status']);
    assert.equal((await h.call('mycelium_status')).streamConnected, false);
  });

  it('does not push without the channel grants', async () => {
    const { alice, bob } = await pair();
    const h = await hostFor(bob, { policy: LIMITED as typeof FULL });
    await alice.send({ to: [bob.handle], subject: 'quiet', body: 'x' });
    await new Promise((r) => setTimeout(r, 800));
    assert.equal(h.registers.length, 0);
    assert.equal(h.incoming.length, 0);
  });

  it('reconnects after a server restart and loses nothing', async () => {
    const { alice, bob } = await pair();
    const h = await hostFor(bob);
    await alice.send({ to: [bob.handle], subject: 'before', body: '1' });
    await until('first', () => h.incoming.length === 1);
    await server.stop();
    await until('stream down', async () => !(await h.call('mycelium_status')).streamConnected);
    await server.spawn();
    await alice.send({ to: [bob.handle], subject: 'after', body: '2' });
    await until('second', () => h.incoming.length === 2, 15_000);
    assert.deepEqual(h.incoming.map((m) => m.content[0]!.text.split('\n')[0]), ['before', 'after']);
    await new Promise((r) => setTimeout(r, 500));
    assert.equal(h.incoming.length, 2, 'no duplicates after reconnect');
    assert.equal(h.registers.length, 1, 'no re-registration needed');
  });

  it('starts a new thread when the hinted dm thread hits the hop limit', async () => {
    const { alice, bob } = await pair();
    const h = await hostFor(bob);
    const t = await alice.send({ to: [bob.handle], subject: 'Long chat', body: 'hop 1' });
    await until('incoming', () => h.incoming.length === 1);
    const dm = `mycelium:dm:${alice.handle}`;
    let last: any;
    for (let i = 0; i < 5; i++) {  // each round: bob replies (hop+1), alice answers (hop+1); max_hop is 6
      last = await h.publish(dm, h.conversationFor(dm, t.thread_id), `reply ${i}`, { metadata: { threadId: t.thread_id } });
      assert.equal(last.delivered, true, JSON.stringify(last));
      const mine = await alice.fetch(last.messageId);
      if (mine.thread_id !== t.thread_id) break;
      await alice.send({ to: [bob.handle], subject: `Re ${i}`, body: `answer ${i}`, in_reply_to: last.messageId });
      await until(`incoming ${i}`, () => h.incoming.length === i + 2);
    }
    const final = await alice.fetch(last.messageId);
    assert.ok(final);
    assert.notEqual(final.thread_id, t.thread_id, 'moved to a new thread after the hop limit');
  });

  it('continues a group thread that hits the hop limit in a new thread with the same participants', async () => {
    const { alice, bob } = await pair();
    const carol = await server.participant(uniq('carol'));
    const h = await hostFor(bob);
    const t = await alice.send({ to: [bob.handle, carol.handle], subject: 'Long trio', body: 'hop 1' });
    const m = await until('group incoming', () => h.incoming[0]);
    let last: any;
    for (let i = 0; i < 5; i++) {
      last = await h.publish(m.channelId, h.conversationFor(m.channelId, t.thread_id), `reply ${i}`);
      assert.equal(last.delivered, true, JSON.stringify(last));
      const mine = await alice.fetch(last.messageId);
      if (mine.thread_id !== t.thread_id) break;
      await alice.send({ to: [bob.handle, carol.handle], subject: `Re ${i}`, body: `answer ${i}`, in_reply_to: last.messageId });
      await until(`group incoming ${i}`, () => h.incoming.length === i + 2);
    }
    const final = await alice.fetch(last.messageId);
    assert.notEqual(final.thread_id, t.thread_id, 'moved to a new thread after the hop limit');
    const c = unreadLetters(await carol.inbox('unread')).find((x: any) => x.id === last.messageId);
    assert.ok(c, 'carol still gets the continuation');
  });
});
