// The one socket. Ticket-authenticated, sequence-aware, reconnect-safe.
//
// Server facts this depends on (server/jarvis_v6/api.py, hub.py):
//   * GET /v1/ws-ticket -> {ticket, expires_in:30}, single use, then ?ticket=
//   * the client must send hello within 10 s or the socket closes with 4400
//   * sys.hello carries {session_id, resumed:{replayed,reset}}
//   * every event has seq; sys.resume {session_id,last_seq} replays the gap and
//     answers sys.replayEnd, or sys.resetRequired when the gap is too old
//   * binary frames: 1 byte kind, 4 BE length, 8 BE ts, then payload
//   * tool.call {id,name,args,deadline_ms} must be answered with a tool.result
//     frame before the deadline or the server records client_unavailable
//   * sys.ping about every 20 s wants sys.pong

import { config } from './config.js';
import { ticket } from './api.js';

// The server's closed set (server/jarvis_v6/errors.py:CODES). This used to be five
// codes, and the missing one that mattered was `upstream_unavailable`: the flight
// tools answer a dead feed with it, and the client rewrote that to
// `invalid_arguments`, so the server could not tell "the feed is down" from "that
// callsign is wrong" and told the user a plane had been selected.
export const ALLOWED_CODES = new Set([
  'invalid_arguments', 'not_configured', 'upstream_unavailable', 'upstream_rate_limited',
  'timeout', 'client_unavailable', 'not_supported', 'permission_denied',
  'tool_limit_reached', 'conflict', 'internal',
]);

// What this client can do, declared to the server in `hello`. The server offers a
// client-class tool only when its capability is in this list, so the set is the
// contract: "ui" for the ui.* view tools, "vision" for a desk/screen frame,
// "system" for `system.stats` (this machine's CPU/memory). Exported so a test can
// assert the claim without a live socket.
export const CAPABILITIES = ['ui', 'vision', 'system'];

export const AUDIO_KIND = 0x01;
export const VIDEO_KIND = 0x02;

export function parseBinary(buffer) {
  if (buffer.byteLength < 13) return null;
  const view = new DataView(buffer);
  const kind = view.getUint8(0);
  const length = view.getUint32(1, false);
  if (length !== buffer.byteLength - 13) return null;
  const ts = view.getUint32(5, false) * 2 ** 32 + view.getUint32(9, false);
  const body = new Uint8Array(buffer, 13, length);
  return { kind, ts, body, length };
}

/** The shell's resolved socket URL, or null in a browser / older build. */
async function wsUrlFromShell() {
  try {
    const { invoke, isTauri } = await import('./tauri.js');
    if (!isTauri()) return null;
    const answer = await invoke('ws_url');
    const url = typeof answer === 'string' ? answer : answer?.url;
    return typeof url === 'string' && /^wss?:\/\//.test(url) ? url : null;
  } catch {
    // No such command (or the shell is mid-boot): fall back to apiBase.
    return null;
  }
}

export class Realtime {
  capabilities = CAPABILITIES;
  constructor(handlers = {}) {
    this.handlers = handlers; // {onEvent, onAudio, onVideo, onStatus, onHello}
    this.socket = null;
    this.sessionId = '';
    this.features = {};
    this.lastSeq = 0;
    this.attempt = 0;
    this.closedByUs = false;
    this.started = false;
    this.pendingToolCalls = new Map();
  }

  emit(type, payload = {}) {
    if (this.socket?.readyState !== WebSocket.OPEN) return false;
    // Events are {v,type,payload}; commands are flat ({v,type,id,name,args}) —
    // api.py reads message["name"] at the top level, and a nested payload
    // arrives as an empty command name (found the hard way).
    const frame = type === 'cmd'
      ? { v: 1, type: 'cmd', ...payload }
      : { v: 1, type, payload };
    this.socket.send(JSON.stringify(frame));
    return true;
  }

  emitCmd(name, args = {}, id = `ui-${Date.now()}`) {
    return this.emit('cmd', { id, name, args });
  }

  async start() {
    if (this.started) return;
    this.started = true;
    this.closedByUs = false;
    await this.connect();
  }

  stop() {
    this.closedByUs = true;
    this.started = false;
    try {
      this.socket?.close(1000, 'client closed');
    } catch {
      /* already gone */
    }
    this.socket = null;
    this.features = {};
  }

  async connect() {
    this.handlers.onStatus?.('connecting');
    let wsUrl;
    try {
      const { ticket: value } = await ticket();
      // The shell owns host choice: it is the only place that knows whether the
      // fallback host (the bare IP) answered, because the HTTP fallback happens in
      // Rust. Deriving the socket host from config.apiBase meant a blackholed DNS
      // name took HTTP down the fallback and left the socket pointing at the name.
      // `ws_url` is cheap and re-asked on every connect, so a switch is picked up.
      const fromShell = await wsUrlFromShell();
      if (fromShell) {
        wsUrl = `${fromShell}${fromShell.includes('?') ? '&' : '?'}ticket=${encodeURIComponent(value)}`;
      } else {
        // Empty apiBase means "same origin": the app is served by the proxy or by
        // the Tauri custom protocol, so derive host and scheme from location.
        const base = config.apiBase || window.location.origin;
        const scheme = base.startsWith('https') ? 'wss' : 'ws';
        const host = base.replace(/^https?:\/\//, '');
        wsUrl = `${scheme}://${host}${config.wsPath}?ticket=${encodeURIComponent(value)}`;
      }
    } catch (error) {
      this.handlers.onStatus?.('offline', String(error.message || error));
      this.scheduleReconnect();
      return;
    }

    let socket;
    try {
      socket = new WebSocket(wsUrl);
      socket.binaryType = 'arraybuffer';
    } catch (error) {
      this.handlers.onStatus?.('offline', String(error.message || error));
      this.scheduleReconnect();
      return;
    }
    this.socket = socket;

    socket.onopen = () => {
      this.attempt = 0;
      // Hello first, always: the server closes a silent socket after 10 s.
      socket.send(
        JSON.stringify({
          v: 1,
          type: 'hello',
          client_type: 'desktop',
          client_version: '7.0.0',
          // "ui" is what makes the server offer the ten ui.* tools (UI-TOOLS.md);
          // "vision" is what lets the server ask this client for a desk/screen frame
          // (UI-TOOLS.md §vision.frame). The set is closed (CONTRACTS-v81.md §4.1),
          // and audio.playback already covers speaking, so the old `voice.pcm` name
          // is gone: nothing ever gated on it, and it made /v1/capabilities invalid.
          // "system" is what lets the server delegate `system.stats` to this machine
          // (5.2: "how busy is my PC"). Without it the tool is client_unavailable.
          capabilities: CAPABILITIES,
          session_id: this.sessionId || undefined,
          last_seq: this.lastSeq || undefined,
        }),
      );
      this.handlers.onStatus?.('online');
    };

    socket.onmessage = (event) => {
      if (event.data instanceof ArrayBuffer) {
        const frame = parseBinary(event.data);
        if (!frame) return;
        if (frame.kind === AUDIO_KIND) this.handlers.onAudio?.(frame);
        else if (frame.kind === VIDEO_KIND) this.handlers.onVideo?.(frame);
        return;
      }
      let message;
      try {
        message = JSON.parse(event.data);
      } catch {
        return;
      }
      this.dispatch(message);
    };

    socket.onclose = (event) => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.features = {};
      if (this.closedByUs) return;
      // Cleared here because nothing else did: the banner's Reconnect button calls
      // start(), which returns early while `started` is true, so the click did
      // nothing and recovery waited for the backoff timer (up to 8 s) instead.
      this.started = false;
      this.handlers.onStatus?.('offline', `closed ${event.code}`);
      if (event.code === 4403 || event.code === 4400) {
        // Bad ticket or no hello: reconnecting immediately would loop, and a
        // 4403 means this device was revoked — say so instead of retrying.
        this.handlers.onStatus?.('blocked', `socket refused (${event.code})`);
        return;
      }
      this.scheduleReconnect();
    };

    socket.onerror = () => {
      // onclose follows and owns the retry; nothing to do here.
    };
  }

  scheduleReconnect() {
    if (this.closedByUs) return;
    this.attempt += 1;
    const base = Math.min(8000, 500 * 2 ** (this.attempt - 1));
    const jitter = base * (0.7 + Math.random() * 0.6);
    setTimeout(() => {
      // A socket means someone else already reconnected (the banner's button, or a
      // fresh start()); opening a second one would double every event the server
      // sends and leave one of them orphaned.
      if (!this.closedByUs && !this.socket) this.connect();
    }, jitter);
  }

  dispatch(message) {
    const type = message.type;
    const payload = message.payload || {};
    if (Number.isFinite(message.seq)) {
      // Replayed events can arrive out of order after a resume; the ring is
      // ordered, so keeping the max is enough to resume correctly next time.
      if (message.seq <= this.lastSeq) return;
      this.lastSeq = message.seq;
    }
    switch (type) {
      case 'sys.hello':
        this.features = payload.features || {};
        this.sessionId = payload.session_id || this.sessionId;
        this.handlers.onHello?.(payload);
        break;
      case 'sys.ping':
        this.emit('sys.pong', { ts: Date.now() });
        break;
      case 'sys.resetRequired':
        // The replay window is gone: start clean rather than render a gap.
        this.lastSeq = 0;
        this.handlers.onReset?.(payload);
        break;
      case 'tool.call':
        this.runToolCall(payload);
        break;
      default:
        break;
    }
    this.handlers.onEvent?.(type, payload, message);
  }

  async runToolCall(payload) {
    const id = payload.id;
    const name = payload.name;
    const args = payload.args || {};
    const started = performance.now();
    let result;
    try {
      const data = await this.handlers.onTool?.({ name, args, deadlineMs: payload.deadline_ms });
      // `data` must be a flat object of primitives; `ms` is ours for debugging and
      // is allowed alongside it (the server ignores unknown keys).
      result = { ok: true, data: data ?? {}, ms: Math.round(performance.now() - started) };
    } catch (error) {
      result = {
        ok: false,
        error: {
          // Only the five contract codes are legal; anything else would be
          // coerced to client_unavailable and Jarvis would apologise for a tool
          // that actually worked.
          code: ALLOWED_CODES.has(error?.code) ? error.code : 'invalid_arguments',
          message: String(error?.message || error).slice(0, 200),
        },
        ms: Math.round(performance.now() - started),
      };
    }
    this.emit('tool.result', { id, ...result });
  }
}
