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
  it('registers dm, asks and one channel per subscription', async () => {
    const { alice, bob } = await pair();
    const ch = uniq('lab');
    await bob.req('POST', '/channels', { name: ch });
    await alice.req('POST', '/channels', { name: uniq('other') }); // alice is not bob; bob is not in it
    const h = await hostFor(bob);
    assert.equal((h.receipt as any).accepted, true);
    assert.ok((h.init.capabilities.experimental.mcpl.featureSets as any[]).length > 0);
    const reg = h.registers[0]!;
    assert.deepEqual(reg.map((c) => c.id).sort(), ['mycelium:asks', 'mycelium:dm', `mycelium:#${ch}`].sort());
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
    assert.equal(m.channelId, 'mycelium:dm');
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
    const res = await h.publish('mycelium:dm', h.conversationFor('mycelium:dm', t1.thread_id), 'reply to the first\nmore');
    assert.equal(res.delivered, true);
    assert.ok(res.messageId);
    const inbox = (await alice.inbox('unread')) as any;
    const letters = inbox.letters ?? inbox.items;
    const reply = letters.find((l: any) => l.id === res.messageId);
    assert.ok(reply, JSON.stringify(inbox));
    assert.equal(reply.thread_id, t1.thread_id);
    assert.notEqual(reply.thread_id, t2.thread_id);
    assert.equal(reply.subject, 'reply to the first');
    // unknown conversation: refused, not misdirected
    assert.equal((await h.publish('mycelium:dm', 'conv-unknown', 'x')).delivered, false);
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
});
