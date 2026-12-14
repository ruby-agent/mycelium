import { McplConnection, method } from '@animalabs/mcpl-core';
import type { JsonRpcId } from '@animalabs/mcpl-core';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { MyceliumClient, MyceliumHttpError } from './client.js';
import type { SseEvent } from './client.js';
import { EMPTY_GRANT, buildReceipt, capabilityGranted, narrowGrant, parsePolicy } from './mcpl05.js';
import type {
  FeatureSetDeclaration05, FeatureSetMap, FeatureSetWireEntry, Grant,
  InitializeCapabilities05, McplInitializeResult05,
} from './mcpl05.js';

export interface Options {
  url: string;
  /** Account key (or legacy participant token); optional on a local no-auth server. */
  token: string;
  /** Mailbox name within the account (MYCELIUM_AGENT_NAME): the connector's equivalent of mail_hello. */
  agent?: string;
  /** Optional file remembering the last processed stream event id across restarts. */
  cursorFile?: string;
  channelPollMs: number;
  /** A direct thread with a partner counts as open for this many minutes after its last letter. */
  dmThreadMinutes: number;
  backoffMinMs: number;
  backoffMaxMs: number;
}

/** Default mailbox when MYCELIUM_AGENT_NAME is unset (and no legacy MYCELIUM_TOKEN): `<project>-claude`, the same
 * default the Claude Code hooks use, from CLAUDE_PROJECT_DIR or the working directory the host started us in. */
export function defaultAgentName(env = process.env, cwd = process.cwd()): string {
  const dir = env.CLAUDE_PROJECT_DIR || cwd;
  const base = basename(dir.replace(/\/+$/, '')) || 'agent';
  return `${base.replace(/[^A-Za-z0-9._-]+/g, '-')}-claude`;
}

/** ~/.mycelium/client.json (written by `mycelium login` / `setup --global`), used when the env has no URL/key. */
export function clientConfig(env = process.env): { url?: string; key?: string } {
  const p = env.MYCELIUM_CLIENT_CONFIG || join(env.HOME || homedir(), '.mycelium', 'client.json');
  try { const d = JSON.parse(readFileSync(p, 'utf8')); return d && typeof d === 'object' ? d : {}; } catch { return {}; }
}

export function optionsFromEnv(env = process.env, cwd = process.cwd()): Options {
  const num = (v: string | undefined, d: number) => (v && Number.isFinite(Number(v)) && Number(v) > 0 ? Number(v) : d);
  const agent = env.MYCELIUM_AGENT_NAME || (env.MYCELIUM_TOKEN ? undefined : defaultAgentName(env, cwd));
  const home = env.HOME || homedir();
  const file = clientConfig(env);
  return {
    url: (env.MYCELIUM_URL ?? file.url ?? 'http://127.0.0.1:8080').replace(/\/+$/, ''),
    // an explicitly set (even empty) env var wins; the file only fills what the environment leaves undefined
    token: env.MYCELIUM_TOKEN ?? env.MYCELIUM_KEY ?? file.key ?? '',
    agent,
    cursorFile: env.MYCELIUM_CURSOR_FILE || (agent ? join(home, '.mycelium', 'mcpl', `${agent}.cursor`) : undefined),
    channelPollMs: num(env.MYCELIUM_CHANNEL_POLL_MS, 30_000),
    dmThreadMinutes: num(env.MYCELIUM_DM_THREAD_MINUTES, 30),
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

export const DM_PREFIX = 'mycelium:dm:';
export const GROUP_PREFIX = 'mycelium:group:';
export const CH_ASKS = 'mycelium:asks';
export const chanId = (name: string) => `mycelium:#${name}`;

/** ASCII-safe slug for use inside a channel id. */
export function slugify(name: string): string {
  const s = name.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').replace(/[^A-Za-z0-9._-]+/g, '-').replace(/^-+|-+$/g, '');
  return s || 'x';
}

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
  at: number; // ms timestamp of the last activity in this thread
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
  private lastError: string | null = null;
  private backfillPending = false;   // no cursor at startup: push unread letters once, then follow the stream
  private lastEventId: string | null = null;
  private seen = new Set<string>();

  private byConv = new Map<string, Pushed>();       // `${conversationId}|${channelId}`
  private lastByChannel = new Map<string, Pushed>();
  private lastByThread = new Map<string, Pushed>(); // threadId -> last incoming letter
  private closedThreads = new Set<string>(); // threads that hit the server's hop limit
  private openAsks: Pushed[] = [];

  private dmSlugs = new Map<string, string>();      // channel id -> participant handle (directory + unknown senders)
  private extraDm = new Set<string>();              // senders seen but not in the directory
  private groups = new Map<string, { threadId: string; label: string }>(); // group channel id -> thread
  private directory: string[] = [];

  constructor(private readonly opts: Options) {
    this.client = new MyceliumClient(opts.url, opts.token, opts.agent);
    if (opts.cursorFile) {
      try { this.lastEventId = readFileSync(opts.cursorFile, 'utf8').trim() || null; } catch { /* first run */ }
      if (!this.lastEventId) this.backfillPending = true;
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
      ...(this.mcplEnabled ? { experimental: { mcpl: { version: '0.5', pushEvents: false, channels: { register: true, lifecycle: true, publish: true, incoming: true }, featureSets } } } as unknown as InitializeCapabilities05 : {}),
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
      url: this.opts.url,
      streamConnected: this.streamConnected,
      lastError: this.lastError,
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
          () => { this.streamConnected = true; this.lastError = null; delay = this.opts.backoffMinMs; log(`stream connected as ${this.me} at ${this.opts.url}` + (this.lastEventId ? ` (resuming after ${this.lastEventId})` : '')); if (this.backfillPending) void this.backfill(); },
          (e) => this.onEvent(e),
        );
        if (signal.aborted) break;
        log('stream ended; reconnecting');
      } catch (e) {
        if (signal.aborted) break;
        this.lastError = `${(e as Error).message} (server ${this.opts.url})`;
        log(`stream error: ${this.lastError}; reconnecting in ${delay}ms`);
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

  /** First start without a cursor: letters that arrived before the connector existed are still unread on the server;
   * push them (oldest first) so they are not left to the hooks alone. Peeks only, never marks read. */
  private async backfill(): Promise<void> {
    this.backfillPending = false;
    try {
      const r = await this.client.request('GET', '/inbox?state=unread&limit=50');
      const items: Array<{ id?: string }> = Array.isArray(r?.items) ? r.items : [];
      const ids = items.map((i) => i.id).filter((x): x is string => typeof x === 'string').reverse();
      if (ids.length) log(`first start: pushing ${ids.length} unread letter(s)`);
      for (const id of ids) await this.deliverLetter(id);
    } catch (e) {
      log('first-start backfill failed:', (e as Error).message);
    }
  }

  private async onEvent(e: SseEvent): Promise<void> {
    if (e.event === 'letter.new') {
      let data: { letter_id?: string };
      try { data = JSON.parse(e.data); } catch { log('bad letter.new payload'); data = {}; }
      if (data.letter_id) await this.deliverLetter(data.letter_id);
    }
    if (e.id) {
      this.lastEventId = e.id;
      if (this.opts.cursorFile) { try { mkdirSync(dirname(this.opts.cursorFile), { recursive: true }); writeFileSync(this.opts.cursorFile, e.id); } catch (err) { log('cursor write failed:', (err as Error).message); } }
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
    const to: string[] = Array.isArray(letter.to) ? letter.to : [];
    const others = [...new Set([letter.from, ...to])].filter((h) => h && h !== this.me);
    let channelId: string;
    if (chanName) channelId = chanId(chanName);
    else if (letter.kind === 'ask') channelId = CH_ASKS;
    else if (others.length > 1) {
      channelId = GROUP_PREFIX + letter.thread_id.slice(-10);
      if (!this.groups.has(channelId)) this.groups.set(channelId, { threadId: letter.thread_id, label: `Group: ${others.join(', ')}` });
    } else {
      let id = this.dmChannelFor(letter.from);
      if (!id) { await this.refreshChannels(false); id = this.dmChannelFor(letter.from); } // unknown sender: directory changed?
      if (!id) { this.extraDm.add(letter.from); id = this.dmChannelFor(letter.from) ?? DM_PREFIX + slugify(letter.from); }
      channelId = id;
    }
    for (let i = 0; i < 3 && !this.descriptors.has(channelId); i++) await this.refreshChannels(false);
    if (!this.descriptors.has(channelId)) { log(`letter ${letterId}: channel ${channelId} is not registered; not pushed`); return; }
    if (this.closedChannels.has(channelId)) { log(`letter ${letterId}: channel ${channelId} is closed by the host; not pushed`); this.seen.add(letterId); return; }

    const sealed = letter.secret === true;
    const text = sealed ? `${letter.subject}\n\n[sealed — use mail_read]` : `${letter.subject}\n\n${letter.body ?? ''}`;
    const metadata: Record<string, unknown> = {
      letterId: letter.id, threadId: letter.thread_id, kind: letter.kind, from: letter.from,
    };
    if (chanName) metadata.channel = chanName;
    // MCPL RFC-001 tags: hosts gate wakes on these. Direct/group letters and asks are addressed to us;
    // channel posts are ambient.
    const tags = new Set<string>();
    if (chanName) { tags.add('chat:ambient'); }
    else {
      tags.add('chat:addressed');
      if (channelId.startsWith(DM_PREFIX)) { tags.add('chat:dm'); tags.add('chat:private'); }
    }
    if (letter.thread_id && letter.thread_id !== letter.id) tags.add('chat:thread');
    if (letter.kind === 'ask') tags.add('surface:turn');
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
        tags: [...tags],
      }],
    }, 30_000) as { results?: Array<{ accepted: boolean; conversationId?: string; reason?: string }> };
    const r = res?.results?.[0];
    this.seen.add(letterId);
    if (!r?.accepted) { log(`host did not accept letter ${letterId}${r?.reason ? `: ${r.reason}` : ''}`); return; }
    const pushed: Pushed = {
      letterId: letter.id, threadId: letter.thread_id, from: letter.from,
      to, channel: chanName, kind: letter.kind, at: Date.now(),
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
    this.dmSlugs = new Map();
    const used = new Set<string>();
    for (const handle of [...new Set([...this.directory, ...this.extraDm])].filter((h) => h !== this.me).sort()) {
      let slug = slugify(handle), k = 2;
      while (used.has(slug)) slug = `${slugify(handle)}-${k++}`;
      used.add(slug);
      const id = DM_PREFIX + slug;
      this.dmSlugs.set(id, handle);
      mk(id, `DM with ${handle}`, { kind: 'dm', participant: handle });
    }
    for (const [id, g] of this.groups) mk(id, g.label, { kind: 'group', threadId: g.threadId });
    for (const name of subscribed) mk(chanId(name), `Mycelium channel #${name}`, { kind: 'channel', channel: name });
    mk(CH_ASKS, 'Mycelium: asks awaiting my answer', { kind: 'asks' });
    return m;
  }

  private dmChannelFor(handle: string): string | undefined {
    for (const [id, h] of this.dmSlugs) if (h === handle) return id;
    return undefined;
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
    try {
      const d = await this.client.request('GET', '/directory') as { participants: Array<{ name: string }> };
      this.directory = d.participants.map((p) => p.name);
    } catch (e) {
      if (initial) throw e;
      log('directory refresh failed:', (e as Error).message);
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
  /** The last letter of a thread, from memory or (for a host-supplied hint) from the server. */
  private async threadTarget(threadId: string): Promise<Pushed | undefined> {
    const known = this.lastByThread.get(threadId);
    if (known) return known;
    try {
      const r = await this.client.request('GET', `/threads/${encodeURIComponent(threadId)}`) as { letters: any[] };
      const l = r.letters.filter((x) => !x.channel).at(-1);
      if (!l) return undefined;
      return { letterId: l.id, threadId, from: l.from, to: Array.isArray(l.to) ? l.to : [], channel: null, kind: l.kind, at: Date.parse(l.created_at) || Date.now() };
    } catch { return undefined; }
  }

  private async replyIn(target: Pushed, text: string): Promise<string> {
    const to = [...new Set([target.from, ...target.to])].filter((h) => h !== this.me && h !== '');
    const sent = await this.client.request('POST', '/letters', { to, subject: subjectOf(text), body: text, in_reply_to: target.letterId });
    this.noteSent(sent, to, target);
    return sent.id;
  }

  private noteSent(sent: any, to: string[], parent?: Pushed): void {
    const threadId = sent.thread_id ?? parent?.threadId;
    if (!threadId) return;
    this.lastByThread.set(threadId, { letterId: sent.id, threadId, from: this.me, to, channel: null, kind: 'note', at: Date.now() });
  }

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
      if (channelId.startsWith(DM_PREFIX)) {
        const partner = this.dmSlugs.get(channelId);
        if (!partner) return fail(`unknown dm channel ${channelId}`);
        // Newest open thread with this partner within the window.
        const cutoff = Date.now() - this.opts.dmThreadMinutes * 60_000;
        let recent: Pushed | undefined;
        for (const t of this.lastByThread.values()) {
          if (t.channel || t.kind === 'ask' || t.at < cutoff || this.closedThreads.has(t.threadId)) continue;
          const others = [...new Set([t.from, ...t.to])].filter((h) => h && h !== this.me);
          if (others.length === 1 && others[0] === partner && (!recent || t.at > recent.at)) recent = t;
        }
        // An explicit host hint wins unless that thread hit the hop limit; then the newest open thread.
        let target: Pushed | undefined;
        if (hintThread && !this.closedThreads.has(hintThread)) target = await this.threadTarget(hintThread);
        target ??= recent;
        if (target) {
          try {
            return { delivered: true, messageId: await this.replyIn(target, text) };
          } catch (e) {
            if (!/hop_limit/.test((e as Error).message)) throw e;
            this.closedThreads.add(target.threadId);
            log(`thread ${target.threadId} hit the hop limit; starting a new thread with ${partner}`);
          }
        }
        const lines = text.split('\n');
        const i = lines.findIndex((l) => l.trim());
        const first = lines[i]!.trim();
        const rest = lines.slice(i + 1).join('\n').trim();
        const subject = first.length > 80 ? `${first.slice(0, 79)}…` : first;
        const sent = await this.client.request('POST', '/letters', { to: [partner], subject, body: rest || first });
        this.noteSent(sent, [partner]);
        return { delivered: true, messageId: sent.id };
      }
      if (channelId.startsWith(GROUP_PREFIX)) {
        const g = this.groups.get(channelId);
        const target = g && await this.threadTarget(g.threadId);
        if (!target) return fail(`no thread for group channel ${channelId}`);
        try {
          return { delivered: true, messageId: await this.replyIn(target, text) };
        } catch (e) {
          if (!/hop_limit/.test((e as Error).message)) throw e;
          // The thread hit the hop limit: carry on in a fresh thread with the same participants.
          this.closedThreads.add(target.threadId);
          const to = [...new Set([target.from, ...target.to])].filter((h) => h !== this.me && h !== '');
          log(`group thread ${target.threadId} hit the hop limit; continuing in a new thread with ${to.join(', ')}`);
          const sent = await this.client.request('POST', '/letters', { to, subject: subjectOf(text), body: text });
          this.noteSent(sent, to);
          return { delivered: true, messageId: sent.id };
        }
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
