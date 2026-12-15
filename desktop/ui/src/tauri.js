// The one place that knows the desktop shell exists.
//
// Everything here is guarded: under a plain static server (file://, python
// -m http.server, the Playwright suites) there is no `__TAURI_INTERNALS__`, and
// every helper falls back to `null` so the same files run unchanged in a browser.
// The command and event names are treated as a contract: if a name changes,
// this file is the only one that needs to change.

export const isTauri = () => Boolean(window.__TAURI_INTERNALS__ || window.__TAURI__);

function invoke(name, args) {
  const internals = window.__TAURI_INTERNALS__;
  if (!internals?.invoke) return Promise.reject(new Error('not running in the desktop shell'));
  return internals.invoke(name, args);
}

export async function appConfig() {
  if (!isTauri()) return null;
  try {
    // { apiBase, hasDeviceToken, version } — never the token itself.
    return await invoke('app_config');
  } catch {
    return null;
  }
}

export async function bridgeBase() {
  if (!isTauri()) return ''; // same-origin in a browser; the flight bridge is Tauri-only
  try {
    return await invoke('bridge_base');
  } catch {
    return '';
  }
}

// The flight layer asks for '/api/flights' and friends. Inside the app the page
// origin is tauri://localhost, so those relative paths would 404; point them at
// the Rust bridge instead. One shim, documented, rather than editing twelve
// literals inside the minified baseline.
export async function installBridgeShim(base) {
  if (!base) return false;
  const nativeFetch = window.fetch.bind(window);
  window.fetch = (input, init) => {
    if (typeof input === 'string' && input.startsWith('/api/')) {
      return nativeFetch(base.replace(/\/+$/, '') + input, init);
    }
    return nativeFetch(input, init);
  };
  return true;
}

// The exact crop of this window: { path, jpegBase64, width, height }.
// Falls back to the full-screen capture when the shell cannot see the window.
export async function captureAppWindow() {
  if (!isTauri()) return null;
  try {
    const shot = await invoke('capture_app_window');
    const base64 = shot?.jpegBase64 || shot?.pngBase64;
    return base64 ? { base64, width: shot.width, height: shot.height } : null;
  } catch {
    return null;
  }
}

export async function captureScreen(monitor) {
  // Returns JPEG bytes, downscaled to <=1600 px.
  const result = await invoke('capture_screen', monitor === undefined ? {} : { monitor });
  return result; // { pngBase64 | jpegBase64, width, height }
}

export async function notifyNative(title, body) {
  try {
    await invoke('notify', { title, body });
    return true;
  } catch {
    return false;
  }
}

export async function openExternal(url) {
  try {
    await invoke('open_external', { url });
    return true;
  } catch {
    return false;
  }
}

export async function setAlwaysOnTop(on) {
  try {
    await invoke('set_always_on_top', { bool: Boolean(on) });
    return true;
  } catch {
    return false;
  }
}

export async function micPermission() {
  try {
    return await invoke('mic_permission_state');
  } catch {
    return 'unknown';
  }
}

// Shell events. Returns a list of unsubscribe functions; empty in a browser.
export async function listenShell(handlers = {}) {
  const unlisten = [];
  const event = window.__TAURI__?.event;
  if (!event?.listen) return unlisten;
  const map = {
    'hotkey://ptt-down': handlers.pttDown,
    'hotkey://ptt-up': handlers.pttUp,
    'tray://toggle-mic': handlers.toggleMic,
    'tray://toggle-screen-share': handlers.toggleScreenShare,
    'tray://open': handlers.open,
    'window://sized': handlers.sized,
  };
  for (const [name, handler] of Object.entries(map)) {
    if (typeof handler !== 'function') continue;
    try {
      unlisten.push(await event.listen(name, (payload) => handler(payload?.payload ?? payload)));
    } catch {
      // An unknown event name must not break the others.
    }
  }
  return unlisten;
}

/**
 * One request to the vault's admin shim, sealed and signed in the shell.
 *
 * the vault design notes. The JS half of this app may hold the secret for one
 * synchronous moment, and may never hold a key, so the sealing and the signature happen
 * on this side of the bridge:
 *
 *   CSS  invoke('vault_request', { req }) ->
 *   Rust { op, handle, value, policy, label }                 (value in, ciphertext out)
 *        - crypto_box_seal(value, broker_public_key)  -> sealed_value   (48-byte overhead)
 *        - nonce (32-64 hex, single use), ts (unix seconds, ±120 s on the other side)
 *        - mac = HMAC-SHA256 over canonical JSON of the object without `mac`
 *                (sorted keys, no whitespace, UTF-8: vault/appauth.py canonicalisation)
 *        - POST to the local TLS endpoint that proxies bytes to admin.sock
 *   Rust -> { ok, handle, meta } or an error with a status and no value in it
 *
 * Invariants the shell must keep, because they are the whole reason this exists:
 *   1. the pairing key lives in the OS keychain, is read per request, and is never
 *      logged, returned, or put in an error string;
 *   2. `value` is never logged, never in a panic message, and never in the reply —
 *      it is sealed on the first line of the handler and dropped;
 *   3. the shell returns the shim's reply with `sealed_value` stripped, so the
 *      ciphertext does not travel back into JS either.
 *
 * Until that command exists this rejects with a `not-wired` status, which the dialog shows
 * as "the vault link is not installed yet" rather than as a vault refusal.
 */
export async function vaultRequest(req) {
  if (!isTauri()) {
    const error = new Error('vault entry needs the desktop app: the secret is sealed in the shell');
    error.status = 'no-shell';
    throw error;
  }
  try {
    return await invoke('vault_request', { req });
  } catch (failure) {
    const text = String(failure?.message || failure || '');
    if (/not found|unknown command|does not exist/i.test(text)) {
      const error = new Error('vault_request is not installed in this build');
      error.status = 'not-wired';
      throw error;
    }
    const error = new Error(text.slice(0, 200));
    error.status = Number(failure?.status) || 0;
    throw error;
  }
}

/**
 * Pairing: import the one-off bundle, then confirm the fingerprint.
 *
 * the vault design notes. Phase A pairs by hand on purpose: a script builds
 * one 0400 file holding the pairing key and the broker's sealing key plus a SHA-256
 * fingerprint, Rishan imports it once, compares the fingerprint the app shows with the
 * line the script printed, and both copies are deleted. There is no pairing mode and no
 * route that hands out keys, so the model cannot fetch what it would need to forge.
 *
 * The keys never enter JS. `vault_import_bundle` reads the file, validates it, stores both
 * keys in the OS keychain and returns `{ fingerprint, broker_key_fingerprint }`. The
 * dialog shows the fingerprint; `vault_pairing_result` receives the human's verdict so the
 * shell can delete the bundle and roll the keychain back on a mismatch.
 */
export async function vaultImportBundle({ path } = {}) {
  if (!isTauri()) {
    const error = new Error('pairing needs the desktop app');
    error.status = 'no-shell';
    throw error;
  }
  return invoke('vault_import_bundle', { path: path || null });
}

export async function vaultPairingResult({ ok }) {
  if (!isTauri()) return null;
  return invoke('vault_pairing_result', { ok: Boolean(ok) });
}

export { invoke };
