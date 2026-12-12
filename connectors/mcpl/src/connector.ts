import { McplConnection, method } from '@animalabs/mcpl-core';
import type { JsonRpcId } from '@animalabs/mcpl-core';
import { readFileSync, writeFileSync } from 'node:fs';
import { MyceliumClient, MyceliumHttpError } from './client.js';
import type { SseEvent } from './client.js';
import { EMPTY_GRANT, buildReceipt, capabilityGranted, narrowGrant, parsePolicy } from './mcpl05.js';
import type {
  FeatureSetDeclaration05, FeatureSetMap, FeatureSetWireEntry, Grant,
  InitializeCapabilities05, McplInitializeResult05,
} from './mcpl05.js';

export interface Options {
  url: string;
  token: string;
  /** Optional file remembering the last processed stream event id across restarts. */
  cursorFile?: string;
  channelPollMs: number;
  backoffMinMs: number;
  backoffMaxMs: number;
}

export function optionsFromEnv(env = process.env): Options {
  const num = (v: string | undefined, d: number) => (v && Number.isFinite(Number(v)) && Number(v) > 0 ? Number(v) : d);
  return {
    url: env.MYCELIUM_URL ?? 'http://127.0.0.1:8080',
    token: env.MYCELIUM_TOKEN ?? '',
    cursorFile: env.MYCELIUM_CURSOR_FILE || undefined,
    channelPollMs: num(env.MYCELIUM_CHANNEL_POLL_MS, 30_000),
    backoffMinMs: num(env.MYCELIUM_BACKOFF_MIN_MS, 500),
    backoffMaxMs: num(env.MYCELIUM_BACKOFF_MAX_MS, 15_000),
  };
}

function log(...a: unknown[]): void { console.error('[mycelium-mcpl]', ...a); }

const FS_NAME = 'mycelium';
const featureSetDecl: FeatureSetDeclaration05 = {
  description: 'Mycelium letters pushed in as channel messages (direct/group letters, subscribed channels, asks); publish replies',
  uses: ['tools', 'channels.register', 'channels.incoming', 'channels.publish', 'channels.lifecycle'],
  rollback: false,
};
const declaredFeatureSets: FeatureSetMap = { [FS_NAME]: featureSetDecl };
const featureSets: FeatureSetWireEntry[] = [{ name: FS_NAME, ...featureSetDecl }];

const TOOLS = [{
  name: 'mycelium_status',
  description: 'Show the state of the Mycelium push connector: who you are, whether the stream is connected, and which channels are registered.',
  inputSchema: { type: 'object', properties: {} },
}];

export const CH_DM = 'mycelium:dm';
export const CH_ASKS = 'mycelium:asks';
export const chanId = (name: string) => `mycelium:#${name}`;

interface ChannelDescriptor {
  id: string; type: string; label: string; direction: 'bidirectional';
  address: Record<string, unknown>; initiallyOpen: boolean;
}

/** What we remember about a letter we pushed, to route replies. */
interface Pushed {
  letterId: string;
  threadId: string;
  from: string;
  to: string[];
  channel: string | null; // mycelium channel name
  kind: string;
}

interface ReqMsg { id: JsonRpcId; method: string; params?: unknown; }
interface NotifMsg { method: string; params?: unknown; }
type Block = { type?: string; text?: string };

const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

export class MyceliumConnector {
  private conn: McplConnection | null = null;
  private readonly client: MyceliumClient;
  private me = '';
  private mcplEnabled = false;
  private grant: Grant = EMPTY_GRANT;
  private policyReady = false;

  private descriptors = new Map<string, ChannelDescriptor>();
  private registered = false;
  private closedChannels = new Set<string>();
  private channelTimer: NodeJS.Timeout | null = null;

  private streamCtl: AbortController | null = null;
  private streamConnected = false;
  private lastEventId: string | null = null;
  private seen = new Set<string>();

  private byConv = new Map<string, Pushed>();       // `${conversationId}|${channelId}`
  private lastByChannel = new Map<string, Pushed>();
  private lastByThread = new Map<string, Pushed>(); // threadId -> last incoming letter
  private openAsks: Pushed[] = [];

  constructor(private readonly opts: Options) {
    this.client = new MyceliumClient(opts.url, opts.token);
    if (opts.cursorFile) {
      try { this.lastEventId = readFileSync(opts.cursorFile, 'utf8').trim() || null; } catch { /* first run */ }
    }
  }

  // ------------------------------------------------------------------ lifecycle
  async serve(conn: McplConnection): Promise<void> {
    this.conn = conn;
    conn.on('error', (e: Error) => log('connection error:', e.message));
    await this.handleInitialize();
    try {
      while (!conn.isClosed) {
        const msg = await conn.nextMessage();
        if (msg.type === 'request') void this.handleRequest(msg.request as ReqMsg);
        else this.handleNotification(msg.notification as NotifMsg);
      }
    } catch (e) {
      if ((e as Error).name !== 'ConnectionClosedError') log('connection error:', e);
    }
    this.stopAll();
    this.conn = null;
  }

  private stopAll(): void {
    this.streamCtl?.abort();
    this.streamCtl = null;
    if (this.channelTimer) clearInterval(this.channelTimer);
    this.channelTimer = null;
  }

  private async handleInitialize(): Promise<void> {
    const conn = this.conn!;
    const msg = await conn.nextMessage();
    if (msg.type !== 'request' || msg.request.method !== 'initialize') { log('expected initialize'); conn.close(); return; }
    const params = msg.request.params as { capabilities?: { experimental?: { mcpl?: unknown } } } | undefined;
    this.mcplEnabled = params?.capabilities?.experimental?.mcpl !== undefined;
    const capabilities: InitializeCapabilities05 = {
      tools: {},
      ...(this.mcplEnabled ? { experimental: { mcpl: { version: '0.5', pushEvents: false, featureSets } } } : {}),
    };
    const result: McplInitializeResult05 = {
      protocolVersion: '2024-11-05', capabilities, serverInfo: { name: 'mycelium-mcpl', version: '0.1.0' },
    };
    conn.sendResponse(msg.request.id, result);
    if (!this.mcplEnabled) {
      log('initialize answered (plain MCP mode): push is unavailable; only mycelium_status is served. Use the Mycelium /mcp endpoint for mail tools.');
      return;
    }
    log('initialize answered (MCPL mode; awaiting featureSets/update policy)');
  }

  // ------------------------------------------------------------------ requests
  private async handleRequest(req: ReqMsg): Promise<void> {
    const conn = this.conn;
    if (!conn || conn.isClosed) return;
    const params = (req.params ?? {}) as Record<string, any>;
    try {
      switch (req.method) {
        case 'tools/list': conn.sendResponse(req.id, { tools: TOOLS }); break;
        case 'tools/call': conn.sendResponse(req.id, await this.toolCall(params.name)); break;
        case method.FEATURE_SETS_UPDATE: this.onPolicyRequest(req); break;
        case 'channels/list': conn.sendResponse(req.id, { channels: [...this.descriptors.values()] }); break;
        case 'channels/open': {
          const id = String(params.channelId ?? '');
          const d = this.descriptors.get(id);
          if (!d) { conn.sendError(req.id, -32602, `unknown channel ${id}`); break; }
          this.closedChannels.delete(id);
          conn.sendResponse(req.id, { channel: d });
          break;
        }
        case 'channels/close': {
          const id = String(params.channelId ?? '');
          if (!this.descriptors.has(id)) { conn.sendResponse(req.id, { closed: false }); break; }
          this.closedChannels.add(id);
          conn.sendResponse(req.id, { closed: true });
          break;
        }
        case 'channels/publish': conn.sendResponse(req.id, await this.publish(params)); break;
        default: conn.sendError(req.id, -32601, `Method not found: ${req.method}`);
      }
    } catch (e) {
      log(`${req.method} threw:`, (e as Error).message);
      if (req.method === 'channels/publish') conn.sendResponse(req.id, { delivered: false });
      else conn.sendError(req.id, -32000, (e as Error).message);
    }
  }

  private handleNotification(n: NotifMsg): void {
    switch (n.method) {
      case 'notifications/initialized': log('initialized' + (this.mcplEnabled ? ' (MCPL mode)' : ' (MCP mode)')); break;
      case method.FEATURE_SETS_UPDATE: {
        const parsed = parsePolicy(n.params);
        if (!parsed.ok) { log(`featureSets/update (Notification) malformed: ${parsed.error}; ignored`); break; }
        this.grant = narrowGrant(this.grant, parsed.grant, parsed.hadEffectiveCapabilities);
        log(`featureSets/update (Notification) applied as reduction only: grant=[${this.grant.patterns.join(', ')}]`);
        void this.syncStream();
        break;
      }
      case 'channels/publish':
        void this.publish((n.params ?? {}) as Record<string, any>).then(
          (r) => { if (!r.delivered) log('publish (notification) not delivered'); },
          (e) => log('publish (notification) failed:', (e as Error).message));
        break;
      default: log(`ignored notification: ${n.method}`);
    }
  }

  private onPolicyRequest(req: ReqMsg): void {
    const conn = this.conn!;
    const parsed = parsePolicy(req.params);
    if (!parsed.ok) {
      this.grant = EMPTY_GRANT;
      this.policyReady = false;
      log(`featureSets/update rejected as malformed: ${parsed.error}; grant cleared`);
      conn.sendError(req.id, -32602, `Invalid featureSets/update: ${parsed.error}`);
      void this.syncStream();
      return;
    }
    this.grant = parsed.grant;
    this.policyReady = true;
    const receipt = buildReceipt(declaredFeatureSets, this.grant);
    log(`featureSets/update applied: grant=[${this.grant.patterns.join(', ')}] mode=${receipt.mode}`);
    for (const note of receipt.notes ?? []) log(`receipt note: ${note}`);
    conn.sendResponse(req.id, receipt);
    void this.syncStream();
  }

  private async toolCall(name: unknown) {
    if (name !== 'mycelium_status') return { content: [{ type: 'text', text: `unknown tool ${String(name)}` }], isError: true };
    const status = {
      me: this.me || null,
      mcpl: this.mcplEnabled,
      streamConnected: this.streamConnected,
      lastEventId: this.lastEventId,
      channelsRegistered: this.registered ? [...this.descriptors.keys()] : [],
      closedChannels: [...this.closedChannels],
    };
    return { content: [{ type: 'text', text: JSON.stringify(status) }] };
  }

  // ------------------------------------------------------------------ push side
  private canPush(): boolean {
    return this.mcplEnabled && this.policyReady
      && capabilityGranted(this.grant, 'channels.register') && capabilityGranted(this.grant, 'channels.incoming');
  }

  /** Start or stop registration + the stream to match the current grant. */
  private async syncStream(): Promise<void> {
    if (!this.canPush()) {
      if (this.streamCtl) log('channels.register/channels.incoming not granted; stopping the stream');
      this.stopAll();
      this.registered = false;
      return;
    }
    if (this.streamCtl) return;
    const ctl = new AbortController();
    this.streamCtl = ctl;
    try {
      this.me = (await this.client.request('GET', '/me')).handle;
      await this.refreshChannels(true);
    } catch (e) {
      log('startup failed (will retry through the stream loop):', (e as Error).message);
    }
    if (ctl.signal.aborted) return;
    this.channelTimer = setInterval(() => { void this.refreshChannels(false); }, this.opts.channelPollMs);
    void this.streamLoop(ctl.signal);
  }

  private async streamLoop(signal: AbortSignal): Promise<void> {
    let delay = this.opts.backoffMinMs;
    while (!signal.aborted) {
      try {
        if (!this.me) { this.me = (await this.client.request('GET', '/me')).handle; }
        if (!this.registered) await this.refreshChannels(true);
        await this.client.stream(
          this.lastEventId, signal,
          () => { this.streamConnected = true; delay = this.opts.backoffMinMs; log(`stream connected as ${this.me}` + (this.lastEventId ? ` (resuming after ${this.lastEventId})` : '')); },
          (e) => this.onEvent(e),
        );
        if (signal.aborted) break;
        log('stream ended; reconnecting');
      } catch (e) {
        if (signal.aborted) break;
        log(`stream error: ${(e as Error).message}; reconnecting in ${delay}ms`);
        if (e instanceof MyceliumHttpError && (e.status === 401 || e.status === 403)) delay = this.opts.backoffMaxMs;
      }
      this.streamConnected = false;
      await sleep(delay);
      delay = Math.min(delay * 2, this.opts.backoffMaxMs);
      // A server restart or long outage may have changed our subscriptions.
      void this.refreshChannels(false);
    }
    this.streamConnected = false;
  }

  private async onEvent(e: SseEvent): Promise<void> {
    if (e.event === 'letter.new') {
      let data: { letter_id?: string };
      try { data = JSON.parse(e.data); } catch { log('bad letter.new payload'); data = {}; }
      if (data.letter_id) await this.deliverLetter(data.letter_id);
    }
    if (e.id) {
      this.lastEventId = e.id;
      if (this.opts.cursorFile) { try { writeFileSync(this.opts.cursorFile, e.id); } catch (err) { log('cursor write failed:', (err as Error).message); } }
    }
  }

  private async deliverLetter(letterId: string): Promise<void> {
    if (this.seen.has(letterId)) return; // at-least-once stream; be idempotent
    let letter: any;
    try {
      letter = await this.client.request('GET', `/letters/${letterId}?peek=1`); // peek: never marks read
    } catch (e) {
      if (e instanceof MyceliumHttpError && e.status >= 400 && e.status < 500 && e.status !== 429) {
        log(`skipping letter ${letterId}: ${e.message}`);
        return;
      }
      throw e; // server trouble: leave the cursor where it is and reconnect
    }
    if (letter.from === this.me) return;
    const chanName: string | null = letter.channel ?? null;
    let channelId = chanName ? chanId(chanName) : letter.kind === 'ask' ? CH_ASKS : CH_DM;
    if (!this.descriptors.has(channelId)) await this.refreshChannels(false);
    if (!this.descriptors.has(channelId)) { log(`letter ${letterId}: channel ${channelId} is not registered; not pushed`); return; }
    if (this.closedChannels.has(channelId)) { log(`letter ${letterId}: channel ${channelId} is closed by the host; not pushed`); this.seen.add(letterId); return; }

    const sealed = letter.secret === true;
    const text = sealed ? `${letter.subject}\n\n[sealed — use mail_read]` : `${letter.subject}\n\n${letter.body ?? ''}`;
    const metadata: Record<string, unknown> = {
      letterId: letter.id, threadId: letter.thread_id, kind: letter.kind, from: letter.from,
    };
    if (chanName) metadata.channel = chanName;
    if (letter.in_reply_to) metadata.inReplyTo = letter.in_reply_to;
    if (letter.kind === 'ask') {
      metadata.askId = letter.id;
      try { metadata.deadline = (await this.client.request('GET', `/asks/${letter.id}`)).deadline; }
      catch (e) { log(`ask ${letter.id}: deadline unavailable: ${(e as Error).message}`); }
    }
    const conn = this.conn;
    if (!conn || conn.isClosed) return;
    const res = await conn.sendRequest('channels/incoming', {
      messages: [{
        channelId, messageId: letter.id, threadId: letter.thread_id,
        author: { id: letter.from, name: letter.from },
        timestamp: letter.created_at,
        content: [{ type: 'text', text }],
        metadata,
      }],
    }, 30_000) as { results?: Array<{ accepted: boolean; conversationId?: string; reason?: string }> };
    const r = res?.results?.[0];
    this.seen.add(letterId);
    if (!r?.accepted) { log(`host did not accept letter ${letterId}${r?.reason ? `: ${r.reason}` : ''}`); return; }
    const pushed: Pushed = {
      letterId: letter.id, threadId: letter.thread_id, from: letter.from,
      to: Array.isArray(letter.to) ? letter.to : [], channel: chanName, kind: letter.kind,
    };
    if (r.conversationId) this.byConv.set(`${r.conversationId}|${channelId}`, pushed);
    this.lastByChannel.set(channelId, pushed);
    this.lastByThread.set(pushed.threadId, pushed);
    if (letter.kind === 'ask') this.openAsks.push(pushed);
    log(`pushed ${letter.kind} ${letter.id} from ${letter.from} on ${channelId}`);
  }

  // ------------------------------------------------------------------ channels
  private buildDescriptors(subscribed: string[]): Map<string, ChannelDescriptor> {
    const m = new Map<string, ChannelDescriptor>();
    const mk = (id: string, label: string, address: Record<string, unknown>) =>
      m.set(id, { id, type: 'mycelium', label, direction: 'bidirectional', address, initiallyOpen: true });
    mk(CH_DM, 'Mycelium: direct and group letters to me', { kind: 'dm' });
    for (const name of subscribed) mk(chanId(name), `Mycelium channel #${name}`, { kind: 'channel', channel: name });
    mk(CH_ASKS, 'Mycelium: asks awaiting my answer', { kind: 'asks' });
    return m;
  }

  private refreshing: Promise<void> | null = null;
  /** Fetch my subscriptions; register on first success, then announce diffs with channels/changed. */
  private refreshChannels(initial: boolean): Promise<void> {
    if (this.refreshing) return this.refreshing;
    this.refreshing = this.doRefresh(initial).finally(() => { this.refreshing = null; });
    return this.refreshing;
  }

  private async doRefresh(initial: boolean): Promise<void> {
    const conn = this.conn;
    if (!conn || conn.isClosed || !this.canPush()) return;
    let names: string[];
    try {
      const r = await this.client.request('GET', '/channels') as { channels: Array<{ name: string; subscribed: boolean }> };
      names = r.channels.filter((c) => c.subscribed).map((c) => c.name).sort();
    } catch (e) {
      if (initial) throw e;
      log('channel refresh failed:', (e as Error).message);
      return;
    }
    const next = this.buildDescriptors(names);
    if (!this.registered) {
      const res = await conn.sendRequest(method.CHANNELS_REGISTER, { channels: [...next.values()] }, 30_000) as
        { results?: Array<{ id: string; accepted: boolean; reason?: string }>; registered?: string[] };
      this.descriptors = next;
      this.registered = true;
      for (const r of res?.results ?? []) if (!r.accepted) log(`host refused channel ${r.id}${r.reason ? `: ${r.reason}` : ''}`);
      log(`registered channels: ${[...next.keys()].join(', ')}`);
      return;
    }
    const added = [...next.values()].filter((d) => !this.descriptors.has(d.id));
    const removed = [...this.descriptors.keys()].filter((id) => !next.has(id));
    if (!added.length && !removed.length) return;
    this.descriptors = next;
    for (const id of removed) this.closedChannels.delete(id);
    log(`channels changed: +[${added.map((d) => d.id).join(', ')}] -[${removed.join(', ')}]`);
    const params = { ...(added.length ? { added } : {}), ...(removed.length ? { removed } : {}) };
    try { await conn.sendRequest(method.CHANNELS_CHANGED, params, 10_000); }
    catch (e) { log('channels/changed not acknowledged:', (e as Error).message); }
  }

  // ------------------------------------------------------------------ publish side
  private async publish(params: Record<string, any>): Promise<{ delivered: boolean; messageId?: string; reason?: string }> {
    const channelId = String(params.channelId ?? '');
    const conversationId = String(params.conversationId ?? '');
    if (!this.me) this.me = (await this.client.request('GET', '/me')).handle;
    const content = (Array.isArray(params.content) ? params.content : []) as Block[];
    const text = content.filter((b) => b?.type === 'text' && typeof b.text === 'string').map((b) => b.text).join('\n').trim();
    if (!text) return { delivered: false, reason: 'no text content' };
    const hintThread = (params.metadata?.threadId ?? params.threadId) as string | undefined;
    const fail = (reason: string) => { log(`publish to ${channelId} refused: ${reason}`); return { delivered: false, reason }; };
    try {
      if (channelId === CH_DM) {
        const target = this.byConv.get(`${conversationId}|${channelId}`);
        if (!target) return fail(`no incoming letter in conversation ${conversationId} to reply to`);
        const to = [...new Set([target.from, ...target.to])].filter((h) => h !== this.me && h !== '');
        const sent = await this.client.request('POST', '/letters', {
          to, subject: subjectOf(text), body: text, in_reply_to: target.letterId,
        });
        return { delivered: true, messageId: sent.id };
      }
      if (channelId === CH_ASKS) {
        const target = this.openAsks.at(-1);
        if (!target) return fail('no ask awaiting an answer');
        const ans = await this.client.request('POST', `/letters/${target.letterId}/answer`, { body: text });
        this.openAsks = this.openAsks.filter((a) => a.letterId !== target.letterId);
        return { delivered: true, messageId: ans.answer_letter_id ?? target.letterId };
      }
      if (channelId.startsWith('mycelium:#')) {
        const name = channelId.slice('mycelium:#'.length);
        const body: Record<string, unknown> = { subject: subjectOf(text), body: text };
        const reply = hintThread ? this.lastByThread.get(hintThread) : undefined;
        if (reply && reply.channel === name) body.in_reply_to = reply.letterId;
        const sent = await this.client.request('POST', `/channels/${encodeURIComponent(name)}/posts`, body);
        return { delivered: true, messageId: sent.id };
      }
      return fail(`unknown channel ${channelId}`);
    } catch (e) {
      return fail((e as Error).message);
    }
  }
}

/** A letter needs a subject: the first line of the text, trimmed to fit. */
export function subjectOf(text: string): string {
  const first = (text.split('\n').find((l) => l.trim()) ?? 'message').trim().replace(/\s+/g, ' ');
  return first.length > 120 ? `${first.slice(0, 119)}…` : first;
}
