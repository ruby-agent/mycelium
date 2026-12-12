/** Minimal Mycelium HTTP + SSE client (Node 22 fetch). */

export class MyceliumHttpError extends Error {
  constructor(readonly status: number, readonly code: string, message: string) {
    super(`${code}: ${message}`);
  }
}

export interface SseEvent { id: string | null; event: string; data: string; }

export class MyceliumClient {
  readonly url: string;
  constructor(url: string, private readonly token: string, private readonly agent?: string) {
    this.url = url.replace(/\/+$/, '');
  }

  private headers(extra: Record<string, string> = {}): Record<string, string> {
    return {
      ...(this.token ? { Authorization: `Bearer ${this.token}` } : {}),
      ...(this.agent ? { 'X-Mycelium-Agent': this.agent } : {}),
      ...extra,
    };
  }

  async request<T = any>(method: string, path: string, body?: unknown): Promise<T> {
    let res: Response;
    try {
      res = await fetch(`${this.url}/v1${path}`, {
        method,
        headers: this.headers(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: AbortSignal.timeout(15_000),
      });
    } catch (e) {
      throw new MyceliumHttpError(0, 'unreachable', (e as Error).message);
    }
    const text = await res.text();
    if (!res.ok) {
      let code = 'http_error', message = text.slice(0, 200);
      try { const err = JSON.parse(text).error; code = err.code; message = err.message; } catch { /* keep defaults */ }
      throw new MyceliumHttpError(res.status, code, message);
    }
    return (text ? JSON.parse(text) : {}) as T;
  }

  /**
   * Open the SSE stream and call onEvent for each event until the stream ends, errors,
   * goes idle for idleMs, or the signal aborts. Resolves on a clean end; rejects otherwise.
   */
  async stream(
    lastEventId: string | null,
    signal: AbortSignal,
    onOpen: () => void,
    onEvent: (e: SseEvent) => Promise<void>,
    idleMs = 45_000,
  ): Promise<void> {
    const ctl = new AbortController();
    const onAbort = () => ctl.abort();
    signal.addEventListener('abort', onAbort, { once: true });
    let idle: NodeJS.Timeout | undefined;
    const touch = () => { clearTimeout(idle); idle = setTimeout(() => ctl.abort(new Error('stream idle')), idleMs); };
    try {
      touch();
      let res: Response;
      try {
        res = await fetch(`${this.url}/v1/stream`, {
          headers: this.headers({ Accept: 'text/event-stream', ...(lastEventId ? { 'Last-Event-ID': lastEventId } : {}) }),
          signal: ctl.signal,
        });
      } catch (e) {
        throw new MyceliumHttpError(0, 'unreachable', (e as Error).message);
      }
      if (!res.ok || !res.body) {
        throw new MyceliumHttpError(res.status, 'stream_refused', `stream answered ${res.status}`);
      }
      onOpen();
      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = '';
      for (;;) {
        const { value, done } = await reader.read();
        if (done) return;
        touch();
        buf += dec.decode(value, { stream: true }).replace(/\r\n/g, '\n');
        let i: number;
        while ((i = buf.indexOf('\n\n')) >= 0) {
          const block = buf.slice(0, i);
          buf = buf.slice(i + 2);
          const ev = parseBlock(block);
          if (ev) await onEvent(ev);
        }
      }
    } catch (e) {
      if (signal.aborted) return;
      throw e instanceof MyceliumHttpError ? e : new MyceliumHttpError(0, 'stream_error', (e as Error).message);
    } finally {
      clearTimeout(idle);
      signal.removeEventListener('abort', onAbort);
      ctl.abort();
    }
  }
}

function parseBlock(block: string): SseEvent | null {
  let id: string | null = null, event = 'message';
  const data: string[] = [];
  for (const line of block.split('\n')) {
    if (!line || line.startsWith(':')) continue;
    const c = line.indexOf(':');
    const field = c < 0 ? line : line.slice(0, c);
    const value = c < 0 ? '' : line.slice(c + 1).replace(/^ /, '');
    if (field === 'id') id = value;
    else if (field === 'event') event = value;
    else if (field === 'data') data.push(value);
  }
  return data.length || id ? { id, event, data: data.join('\n') } : null;
}
