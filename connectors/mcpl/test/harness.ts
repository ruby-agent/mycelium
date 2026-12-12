import assert from 'node:assert/strict';
import { spawn, spawnSync, type ChildProcess } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import net from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { McplConnection } from '@animalabs/mcpl-core';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const REPO = join(ROOT, '..', '..');

export const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

export async function until<T>(what: string, fn: () => T | undefined | false | Promise<T | undefined | false>, within = 10_000): Promise<T> {
  const deadline = Date.now() + within;
  for (;;) {
    const v = await fn();
    if (v) return v;
    assert.ok(Date.now() < deadline, `timed out waiting for ${what}`);
    await sleep(50);
  }
}

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.listen(0, '127.0.0.1', () => { const p = (s.address() as net.AddressInfo).port; s.close(() => resolve(p)); });
    s.on('error', reject);
  });
}

/** A real Mycelium server (uv run mycelium serve) on a temp db and port. */
export class TestServer {
  child: ChildProcess | null = null;
  adminToken = '';
  private constructor(readonly dir: string, readonly port: number) {}
  get url() { return `http://127.0.0.1:${this.port}`; }

  static async start(): Promise<TestServer> {
    const s = new TestServer(mkdtempSync(join(tmpdir(), 'myc-mcpl-')), await freePort());
    await s.spawn();
    return s;
  }

  async spawn(): Promise<void> {
    const child = spawn('uv', ['run', 'mycelium', 'serve', '--db', join(this.dir, 'test.db'), '--listen', `127.0.0.1:${this.port}`], {
      cwd: REPO, stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env }, detached: true,
    });
    this.child = child;
    child.stdout!.on('data', () => {});
    child.stderr!.on('data', () => {});
    await until('server healthy', async () => {
      try { return (await fetch(`${this.url}/healthz`)).ok; } catch { return false; }
    }, 30_000);
    if (!this.adminToken) {  // legacy admin participant (the server no longer creates one on first start)
      const r = spawnSync('uv', ['run', 'mycelium', 'admin', '--db', join(this.dir, 'test.db'), 'add-participant', 'admin',
        '--kind', 'human', '--scopes', 'mail,journal,admin', '--no-key', '--json'], { cwd: REPO, encoding: 'utf8' });
      this.adminToken = JSON.parse(r.stdout).token;
    }
  }

  async stop(): Promise<void> {
    const c = this.child;
    if (!c) return;
    this.child = null;
    const exited = new Promise<void>((r) => c.once('exit', () => r()));
    // uv runs the server as a child: signal the whole process group.
    const sig = (s: NodeJS.Signals) => { try { process.kill(-c.pid!, s); } catch { /* gone */ } };
    sig('SIGKILL');
    await exited;
  }

  async destroy(): Promise<void> { await this.stop(); rmSync(this.dir, { recursive: true, force: true }); }

  /** Create a participant through the admin API; returns an API handle bound to its token. */
  async participant(handle: string): Promise<Api> {
    const pub = randomBytes(32).toString('base64');
    const r = await new Api(this.url, this.adminToken).req('POST', '/admin/participants', { handle, kind: 'agent', public_key: pub });
    return new Api(this.url, r.token, handle);
  }
}

export class Api {
  constructor(readonly url: string, readonly token: string, readonly handle = '') {}
  async req(method: string, path: string, body?: unknown): Promise<any> {
    const res = await fetch(`${this.url}/v1${path}`, {
      method, headers: { Authorization: `Bearer ${this.token}`, ...(body ? { 'Content-Type': 'application/json' } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    const j: any = await res.json();
    assert.ok(res.ok, `${method} ${path} -> ${res.status} ${JSON.stringify(j)}`);
    return j;
  }
  send(body: Record<string, unknown>) { return this.req('POST', '/letters', body); }
  inbox(state = 'unread') { return this.req('GET', `/inbox?state=${state}&limit=50`); }
  fetch(id: string) { return this.req('GET', `/letters/${id}`); }
}

export const FULL_POLICY = {
  effectiveCapabilities: ['tools', 'channels.register', 'channels.lifecycle', 'channels.publish', 'channels.incoming'],
  deniedCapabilities: [], enabled: ['mycelium'], disabled: [],
};

export interface Incoming { channelId: string; messageId: string; threadId?: string; author: { id: string; name: string }; content: Array<{ type: string; text: string }>; metadata: Record<string, any>; timestamp: string; }

/** A scripted MCPL host that drives the connector over stdio. */
export async function connectorWithHost(server: TestServer, token: string, opts: { mcpl?: boolean; policy?: typeof FULL_POLICY | null; env?: Record<string, string>; accept?: boolean } = {}) {
  const { mcpl = true, policy = FULL_POLICY, env = {}, accept = true } = opts;
  const child = spawn(process.execPath, ['--import', 'tsx', join(ROOT, 'src', 'index.ts'), '--stdio'], {
    cwd: ROOT, stdio: ['pipe', 'pipe', 'pipe'],
    env: { ...process.env, MYCELIUM_URL: server.url, MYCELIUM_TOKEN: token, MYCELIUM_CHANNEL_POLL_MS: '300',
      MYCELIUM_BACKOFF_MIN_MS: '100', MYCELIUM_BACKOFF_MAX_MS: '500', ...env },
  });
  let stderr = '';
  child.stderr.on('data', (b) => { stderr += String(b); });
  const conn = McplConnection.fromStreams(child.stdout, child.stdin);
  const registers: Array<Array<{ id: string; [k: string]: unknown }>> = [];
  const changes: Array<{ added?: Array<{ id: string }>; removed?: string[] }> = [];
  const incoming: Incoming[] = [];
  let convCounter = 0;
  const convs = new Map<string, string>(); // threadId -> conversationId
  void (async () => {
    try {
      for (;;) {
        const msg = await conn.nextMessage();
        if (msg.type !== 'request') continue;
        const { id, method, params } = msg.request as { id: any; method: string; params: any };
        if (method === 'channels/register') {
          registers.push(params.channels);
          conn.sendResponse(id, { registered: params.channels.map((c: any) => c.id), results: params.channels.map((c: any) => ({ id: c.id, accepted: true })) });
        } else if (method === 'channels/changed') {
          changes.push(params);
          conn.sendResponse(id, { results: [...(params.added ?? []), ...(params.updated ?? [])].map((c: any) => ({ id: c.id, accepted: true })) });
        } else if (method === 'channels/incoming') {
          const results = params.messages.map((m: Incoming) => {
            if (!accept) return { messageId: m.messageId, accepted: false, reason: 'no' };
            incoming.push(m);
            const key = `${m.channelId}|${m.threadId}`;
            if (!convs.has(key)) convs.set(key, `conv-${++convCounter}`);
            return { messageId: m.messageId, accepted: true, conversationId: convs.get(key) };
          });
          conn.sendResponse(id, { results });
        } else conn.sendError(id, -32601, 'nope');
      }
    } catch { /* closed */ }
  })();
  const init = await conn.sendRequest('initialize', {
    protocolVersion: '2024-11-05',
    capabilities: mcpl ? { experimental: { mcpl: { version: '0.5', channels: true } } } : {},
    clientInfo: { name: 'test-host', version: '0' },
  }, 10_000) as any;
  let receipt: unknown;
  if (mcpl && policy) receipt = await conn.sendRequest('featureSets/update', policy, 10_000);
  const publish = (channelId: string, conversationId: string, text: string, extra: Record<string, unknown> = {}) =>
    conn.sendRequest('channels/publish', { channelId, conversationId, content: [{ type: 'text', text }], ...extra }, 10_000) as Promise<{ delivered: boolean; messageId?: string }>;
  const call = async (name: string) => JSON.parse(((await conn.sendRequest('tools/call', { name, arguments: {} }, 10_000)) as any).content[0].text);
  return {
    init, receipt, registers, changes, incoming, publish, call, conn, stderr: () => stderr,
    conversationFor: (channelId: string, threadId: string) => convs.get(`${channelId}|${threadId}`)!,
    request: (m: string, p: unknown) => conn.sendRequest(m, p, 10_000),
    close: () => { conn.close(); child.kill(); },
  };
}
export type Host = Awaited<ReturnType<typeof connectorWithHost>>;
