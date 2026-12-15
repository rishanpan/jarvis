// REST client for jarvis-v6. Access tokens are 15 minutes; the device token is
// the long-lived one and is only exchanged here, never sent on ordinary calls.

import { config } from './config.js';
import { invoke, isTauri } from './tauri.js';

let accessToken = '';
let accessExpiry = 0; // epoch ms, with a safety margin
let inflight = null;

export class ApiError extends Error {
  constructor(status, body) {
    super(typeof body === 'string' ? body : body?.detail || body?.message || `HTTP ${status}`);
    this.status = status;
    this.body = body;
  }
}

function url(path) {
  return config.apiBase + path;
}

export function setDeviceToken(token) {
  config.deviceToken = token;
  accessToken = '';
  accessExpiry = 0;
}

// In the desktop shell the device token never reaches JS: Rust holds it in the
// sealed resource / Credential Manager and performs the exchange itself. When an
// RPC is present we go through it, which also sidesteps CORS entirely.
// Every REST call inside the shell goes through one Rust invoke:
// jarvis_http -> {status, body_b64, content_type}.
// It attaches the access token itself, so JS never sees the device token, and it
// removes CORS from the picture entirely because the request is not made by the
// webview. Transport failures reject; a 4xx/5xx comes back as data.
//
// The shell's command is `jarvis_http(req: HttpRequest)`: one named argument called
// `req` that holds the struct. Passing the fields at the top level made every call
// fail with "invalid args `req` … missing required key req", which took the whole
// app OFFLINE on Windows while the Rust-side Doctor (which does not use this path)
// showed auth and the bridge healthy.
function shellHttp() {
  if (!isTauri()) return null;
  return (request) => invoke('jarvis_http', { req: request });
}

function base64ToBytes(b64) {
  const binary = atob(b64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

function shellRpc() {
  // Only an explicitly attached RPC is used: guessing a command name that does
  // not exist would make every request fail in a way that looks like the network.
  // The confirmed surface today is `session_token`, so the default path is a
  // Bearer access token from the shell; if he later adds a Rust RPC, attaching
  // `window.__JARVIS_INTERNALS__.rpc` switches every call to it with no other change.
  const attached = window.__JARVIS_INTERNALS__?.rpc;
  return typeof attached === 'function' ? attached : null;
}

export async function ensureAccessToken(force = false) {
  if (!force && accessToken && Date.now() < accessExpiry) return accessToken;
  if (shellRpc()) return ''; // the shell attaches the token to every request
  if (isTauri()) {
    // The Tauri shell keeps the device token in Windows Credential Manager and performs the
    // exchange in Rust; JS only ever sees a 15-minute access token.
    if (inflight) return inflight;
    inflight = (async () => {
      const issued = await invoke('session_token', {});
      accessToken = issued.access_token;
      accessExpiry = Date.now() + Math.max(30, (Number(issued.expires_in) || 900) - 60) * 1000;
      return accessToken;
    })().finally(() => {
      inflight = null;
    });
    return inflight;
  }
  if (inflight) return inflight;
  if (!config.deviceToken) throw new ApiError(401, 'this app has no device token yet');
  inflight = (async () => {
    const response = await fetch(url('/v1/auth/token'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ device_token: config.deviceToken }),
    });
    if (!response.ok) {
      accessToken = '';
      accessExpiry = 0;
      throw new ApiError(response.status, await response.json().catch(() => 'token exchange failed'));
    }
    const body = await response.json();
    accessToken = body.access_token;
    const ttl = Number(body.expires_in || 900);
    accessExpiry = Date.now() + Math.max(30, ttl - 60) * 1000;
    return accessToken;
  })().finally(() => {
    inflight = null;
  });
  return inflight;
}

// Avoid passing an entire recording as function arguments: WebView2/V8
// rejects typical 4+ second WAVs long before the request reaches Rust.
export function bytesToBase64(bytes) {
  const parts = [];
  for (let i = 0; i < bytes.length; i += 0x4000) {
    parts.push(String.fromCharCode(...bytes.subarray(i, i + 0x4000)));
  }
  return btoa(parts.join(''));
}

export async function request(path, { method = 'GET', body, raw = false, headers = {}, retry = true, signal, cache } = {}) {
  signal?.throwIfAborted();
  const token = await ensureAccessToken();
  signal?.throwIfAborted();
  const init = { method, headers: { ...headers }, signal };
  // A manual refresh must reach the server, not a WebView2 HTTP cache entry.
  if (cache) init.cache = cache;
  if (token) init.headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) {
    if (body instanceof Blob || body instanceof ArrayBuffer) {
      init.body = body;
      init.headers['Content-Type'] = 'application/octet-stream';
    } else {
      init.body = JSON.stringify(body);
      init.headers['Content-Type'] = 'application/json';
    }
  }
  const http = shellHttp();
  if (http && path.startsWith('/v1/')) {
    let payload = body;
    const headersOut = { ...headers };
    if (body instanceof Blob || body instanceof ArrayBuffer) {
      // The invoke takes a string body. Binary uploads (`/v1/utterance`) travel as
      // base64 with an explicit header so the shell can decode to raw bytes; JSON
      // bodies go as they are.
      const buffer = body instanceof Blob ? new Uint8Array(await body.arrayBuffer()) : new Uint8Array(body);
      payload = bytesToBase64(buffer);
      headersOut['X-Body-Encoding'] = 'base64';
    } else if (body !== undefined && typeof body !== 'string') {
      payload = JSON.stringify(body);
      headersOut['Content-Type'] = 'application/json';
    }
    signal?.throwIfAborted();
    const result = await http({
      method,
      path,
      body: payload ?? null,
      headers: headersOut,
      timeout_ms: raw ? 60000 : 30000,
    });
    signal?.throwIfAborted();
    // No retry here: Rust owns the token lifecycle inside the shell, so a 401 is a
    // real answer (device revoked), not an expired access token we could refresh.
    const bytes = result.body_b64 ? base64ToBytes(result.body_b64) : new Uint8Array();
    if (result.status >= 400) {
      let parsed = '';
      try {
        parsed = new TextDecoder().decode(bytes);
        parsed = JSON.parse(parsed);
      } catch {
        /* keep the text */
      }
      throw new ApiError(result.status, parsed || 'request failed');
    }
    if (raw) {
      return new Response(bytes, {
        status: result.status,
        headers: { 'Content-Type': result.content_type || 'application/octet-stream' },
      });
    }
    if (!bytes.length) return {};
    try {
      return JSON.parse(new TextDecoder().decode(bytes));
    } catch {
      return {};
    }
  }

  const rpc = shellRpc();
  if (rpc) {
    // { status, body } from Rust: same shape, no CORS, token attached there.
    const result = await rpc({ method, path, body: init.body ?? null, headers: init.headers });
    if (result.status === 401 && retry) return request(path, { method, body, raw, headers, retry: false, signal });
    if (result.status >= 400) throw new ApiError(result.status, result.body);
    return raw ? new Response(result.body, { status: result.status, headers: result.headers || {} }) : result.body;
  }
  const response = await fetch(url(path), init);
  if (response.status === 401 && retry) {
    // Access token aged out mid-session: exchange once and replay the request.
    accessToken = '';
    await ensureAccessToken(true);
    return request(path, { method, body, raw, headers, retry: false, signal });
  }
  if (!response.ok) {
    const detail = response.headers.get('content-type')?.includes('json')
      ? await response.json().catch(() => 'request failed')
      : await response.text().catch(() => 'request failed');
    throw new ApiError(response.status, detail);
  }
  if (raw) return response;
  return response.json();
}

// ------------------------------------------------------------------ endpoints

// Health is public, but it still belongs on the same transport as everything else
// inside the shell (jarvis_http), so it must not poke fetch() directly.
export async function health() {
  try {
    return await request('/v1/health');
  } catch {
    const response = await fetch(url('/v1/health'));
    return response.json();
  }
}

export const turn = (text, extra = {}, signal) =>
  request('/v1/turns', { method: 'POST', body: { text, ...extra }, signal });

export const utterance = (blob, { transcribeOnly = false, signal } = {}) =>
  request(transcribeOnly ? '/v1/utterance?transcribe_only=1' : '/v1/utterance',
    { method: 'POST', body: blob, signal });

export const speech = (text, { voice, signal } = {}) =>
  request('/v1/audio/speech', {
    method: 'POST',
    // F11: the selected persona's voice goes end-to-end. Omitted, the server
    // uses its configured default, which is the old behaviour.
    body: voice ? { text, voice } : { text },
    raw: true,
    signal,
  });

export const tools = () => request('/v1/tools');

export const usage = () => request('/v1/usage');

export const state = () => request('/v1/state');

export const command = (name, args = {}, id) =>
  request('/v1/commands', { method: 'POST', body: { name, args, ...(id ? { id } : {}) } });

// The route is /v1/auth/ws-ticket (api.py:300), not /v1/ws-ticket.
export const ticket = () => request('/v1/auth/ws-ticket', { method: 'POST', body: {} });

// Spotify's one-time connect (CONTRACTS §Spotify 8.2): the server answers where to
// sign in, or `configured:false` with what is missing. Nothing opens when it is
// not configured, so the button that calls this can never be a dead one.
export const spotifyConnect = () => request('/v1/spotify/connect');

export const callTool = (name, args = {}) =>
  request(`/v1/tools/${encodeURIComponent(name)}`, { method: 'POST', body: { args } });

export const pair = (code, deviceName, platform = 'desktop') =>
  request('/v1/pair', { method: 'POST', body: { code, device_name: deviceName, platform } });
