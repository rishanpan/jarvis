// V8.1 W2/W4: the widgets the view registry declared in Wave 1.
//
// Contract: CONTRACTS-v81 §6 (view lifecycle) and §6.2 ids. Three rules hold here:
//   * a widget is a real `.window` or a real full-bleed surface, so `closeView`
//     finds it and the store reports what exists;
//   * missing provider data is stated, never filled with a placeholder (A20);
//   * polling runs only while the widget is on screen, and stops when it is not.
//
// Chat uses the same `ask()` path as voice, so the conversation context is shared;
// Spotify and cloud desktop talk to the provider routes and report `unconfigured`
// until those exist.

import { request } from './api.js';

const STYLE_ID = 'jr-widgets-style';
const CSS = `
.jr-chat, .jr-spotify { display: flex; flex-direction: column; height: 100%; min-height: 0; gap: 8px; }
.jr-chat-log { flex: 1; overflow: auto; display: flex; flex-direction: column; gap: 8px; padding-right: 4px; }
.jr-msg { max-width: 92%; padding: 8px 10px; border-radius: 6px; font: 13px/1.45 'Poppins','Segoe UI',sans-serif; white-space: pre-wrap; overflow-wrap: anywhere; }
.jr-msg.you { align-self: flex-end; background: rgba(85,199,255,.14); border: 1px solid rgba(85,199,255,.32); }
.jr-msg.jarvis { align-self: flex-start; background: rgba(255,255,255,.045); border: 1px solid rgba(255,255,255,.10); }
.jr-msg.error { align-self: stretch; color: #ffb2bd; border: 1px solid rgba(255,110,130,.45); background: rgba(60,12,20,.35); }
.jr-msg pre { margin: 6px 0 0; padding: 8px; overflow: auto; background: #050d16; border: 1px solid #1d3345; font: 12px/1.45 Consolas,monospace; }
.jr-msg .jr-msg-meta { display: block; margin-top: 5px; font: 9px var(--mono); color: #8fb0c6; text-transform: uppercase; }
.jr-chat-tools { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
.jr-chat-tools textarea { flex: 1; min-height: 42px; max-height: 120px; resize: vertical; background: #071522; color: var(--ink); border: 1px solid var(--line); padding: 7px 9px; font: inherit; }
.jr-chat-status, .jr-spotify-status { font: 11px/1.5 var(--mono); color: var(--muted); min-height: 16px; }
.jr-chat-status[data-state='busy'], .jr-spotify-status[data-state='busy'] { color: var(--accent); }
.jr-chat-status[data-state='error'], .jr-spotify-status[data-state='error'] { color: #ffb2bd; }
.jr-chat-file { font: 10px var(--mono); color: #a9c8dc; }
.jr-spotify-card { display: grid; grid-template-columns: 84px 1fr; gap: 12px; align-items: center; }
.jr-spotify-cover { width: 84px; height: 84px; border: 1px solid #264052; background: #0a1a28; object-fit: cover; }
.jr-spotify-title { font: 600 15px/1.3 'Poppins',sans-serif; overflow-wrap: anywhere; }
.jr-spotify-artist { font: 12px/1.4 'Poppins',sans-serif; color: #a9c8dc; }
.jr-spotify-line { font: 10px var(--mono); color: var(--muted); }
.jr-spotify-bar { height: 3px; background: #22384a; margin: 10px 0 4px; }
.jr-spotify-bar i { display: block; height: 100%; background: var(--accent); }
.jr-spotify-controls { display: flex; gap: 6px; margin-top: 8px; }
.jr-spotify-controls button[aria-pressed='true'] { border-color: var(--accent); color: var(--accent); }
.cloud-desktop { position: absolute; inset: 0; z-index: 3; display: grid; place-items: center; background: radial-gradient(ellipse at 50% 40%, #0d2233, #040a12 70%); }
.cloud-desktop[hidden] { display: none; }
.cloud-frame { width: min(1100px, 92%); border: 1px solid #2f516a; background: #071420; box-shadow: 0 24px 80px #0009; }
.cloud-head { display: flex; justify-content: space-between; align-items: center; padding: 10px 14px; border-bottom: 1px solid #244054; font: 10px var(--mono); letter-spacing: 1px; color: #b8d6e8; }
.cloud-body { padding: 18px; display: grid; gap: 10px; }
.cloud-status { font: 12px/1.55 'Poppins','Segoe UI',sans-serif; color: #cfe3f3; }
.cloud-status[data-state='error'], .cloud-status[data-state='unconfigured'] { color: #ffb2bd; }
.cloud-stage { min-height: 240px; display: grid; place-items: center; border: 1px dashed #2a465b; color: #7fa2b8; font: 10px var(--mono); text-transform: uppercase; letter-spacing: 1px; }
`;

function style() {
  if (document.getElementById(STYLE_ID)) return;
  const node = document.createElement('style');
  node.id = STYLE_ID;
  node.textContent = CSS;
  document.head.append(node);
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = String(text);
  return node;
}

function rect(x, y, w, h) {
  return typeof window.rect === 'function' ? window.rect(x, y, w, h) : { left: `${x}%`, top: `${y}%`, width: `${w}%`, height: `${h}%` };
}

// --------------------------------------------------------------------- chat

const CHAT_KEY = 'jarvis.chat.v1';

function loadChat() {
  try {
    const rows = JSON.parse(localStorage.getItem(CHAT_KEY) || '[]');
    return Array.isArray(rows) ? rows.slice(-200) : [];
  } catch {
    return [];
  }
}

function saveChat(rows) {
  try { localStorage.setItem(CHAT_KEY, JSON.stringify(rows.slice(-200))); } catch { /* private mode */ }
}

/** Markdown-lite, safely: no HTML from the model is ever parsed. Fenced code
 *  becomes <pre>, everything else stays text nodes. */
function renderRich(container, text) {
  container.replaceChildren();
  const parts = String(text || '').split(/```/);
  parts.forEach((part, index) => {
    if (index % 2 === 1) {
      const pre = element('pre', null, part.replace(/^[a-zA-Z0-9_-]*\n/, ''));
      container.append(pre);
    } else if (part) {
      container.append(document.createTextNode(part.replace(/^\\s+|\\s+$/g, '')));
    }
  });
}

export function openChat() {
  style();
  const existing = document.getElementById('w-chat');
  if (existing) { existing.style.zIndex = String(Number(existing.style.zIndex || 1) + 1); return existing; }
  const box = window.windowBox?.('chat', 'Chat', rect(30, 12, 42, 72), '', 'LOCAL / SHARED SESSION');
  if (!box) return null;
  const body = box.querySelector('.winbody');
  body.replaceChildren();
  const root = element('div', 'jr-chat');
  const log = element('div', 'jr-chat-log');
  const status = element('div', 'jr-chat-status');
  status.setAttribute('role', 'status');
  const toolsRow = element('div', 'jr-chat-tools');
  const input = document.createElement('textarea');
  input.placeholder = 'Type a message…  Enter sends, Shift+Enter adds a line';
  input.setAttribute('aria-label', 'Chat message');
  const fileInput = document.createElement('input');
  fileInput.type = 'file';
  fileInput.multiple = true;
  fileInput.hidden = true;
  const attach = element('button', 'techbtn', 'Attach');
  attach.type = 'button';
  const send = element('button', 'techbtn', 'Send');
  send.type = 'button';
  const stop = element('button', 'techbtn', 'Stop');
  stop.type = 'button';
  stop.hidden = true;
  const retry = element('button', 'techbtn', 'Retry');
  retry.type = 'button';
  retry.hidden = true;
  toolsRow.append(attach, fileInput, send, stop, retry);
  root.append(log, status, toolsRow, input);
  body.append(root);

  let rows = loadChat();
  let attachments = [];
  let lastSent = '';
  let busy = false;
  let controller = null;

  const setStatus = (text, stateName = '') => {
    status.textContent = text;
    status.dataset.state = stateName;
  };

  const renderLog = () => {
    log.replaceChildren();
    for (const row of rows.slice(-120)) {
      const msg = element('div', `jr-msg ${row.role}`);
      renderRich(msg, row.text);
      if (row.meta) msg.append(element('span', 'jr-msg-meta', row.meta));
      log.append(msg);
    }
    log.scrollTop = log.scrollHeight;
  };

  const add = (role, text, meta) => {
    rows.push({ role, text: String(text || '').slice(0, 8000), meta: meta || '', at: Date.now() });
    rows = rows.slice(-200);
    saveChat(rows);
    renderLog();
  };

  const setBusy = (on) => {
    busy = on;
    send.disabled = on;
    stop.hidden = !on;
    retry.hidden = on || !lastSent;
    input.setAttribute('aria-busy', String(on));
  };

  const sendText = async (text) => {
    const question = String(text || '').trim();
    if (!question || busy) return;
    lastSent = question;
    const full = attachments.length
      ? `${question}\n\n${attachments.map((a) => `--- ${a.name} ---\n${a.text}`).join('\n\n')}`
      : question;
    add('you', question, attachments.length ? attachments.map((a) => a.name).join(', ') : '');
    attachments = [];
    renderAttachments();
    input.value = '';
    setStatus('Thinking…', 'busy');
    setBusy(true);
    controller = new AbortController();
    try {
      const bridge = window.JarvisBridge;
      if (!bridge?.ask) throw new Error('assistant bridge is not ready');
      const reply = await bridge.ask(full, { logged: true, voiceSignal: controller.signal });
      const spoken = (reply && (reply.spoken || reply.text || reply.reply)) || '';
      const names = (bridge.notebook?.tools || []).slice(-4).map((t) => t.name || t).filter(Boolean);
      if (spoken) add('jarvis', spoken, names.length ? `tool: ${names.join(', ')}` : '');
      else add('jarvis', 'The turn finished without text.', 'no reply body');
      setStatus(reply?.firstAudioMs ? `replied · first audio ${Math.round(reply.firstAudioMs)} ms` : 'ready');
    } catch (error) {
      const aborted = controller?.signal?.aborted || /abort/i.test(String(error?.message || ''));
      add('error', aborted ? 'Stopped. The turn was interrupted.' : `Turn failed: ${String(error?.message || error)}`);
      setStatus(aborted ? 'stopped' : 'turn failed', aborted ? '' : 'error');
    } finally {
      controller = null;
      setBusy(false);
    }
  };

  const renderAttachments = () => {
    toolsRow.querySelectorAll('.jr-chat-file').forEach((node) => node.remove());
    for (const item of attachments) {
      toolsRow.append(element('span', 'jr-chat-file', `${item.name} (${Math.round(item.text.length / 1024)} KB)`));
    }
  };

  attach.onclick = () => fileInput.click();
  fileInput.onchange = async () => {
    for (const file of [...fileInput.files].slice(0, 4)) {
      if (file.size > 200_000) { setStatus(`${file.name} is over 200 KB; the text broker has no chunking yet`, 'error'); continue; }
      try {
        const text = await file.text();
        attachments.push({ name: file.name, text: text.slice(0, 200_000) });
      } catch (error) {
        setStatus(`${file.name}: ${String(error?.message || error)}`, 'error');
      }
    }
    fileInput.value = '';
    renderAttachments();
  };
  send.onclick = () => sendText(input.value);
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); sendText(input.value); }
  });
  stop.onclick = () => {
    controller?.abort();
    try { window.JarvisBridge?.realtime?.emitCmd?.('interrupt'); } catch { /* socket optional */ }
    setStatus('stopping…', 'busy');
  };
  retry.onclick = () => lastSent && sendText(lastSent);

  renderLog();
  setStatus(rows.length ? `${rows.length} messages in this conversation` : 'same session as voice; history is local');
  setTimeout(() => input.focus(), 30);
  return box;
}

// ------------------------------------------------------------------ spotify

const spotify = { timer: 0, backoffUntil: 0, playing: false };

function spotifyUnconfigured(node, reason, title = 'Spotify is not connected') {
  node.replaceChildren();
  node.append(
    element('div', 'jr-spotify-title', title),
    element('div', 'jr-spotify-artist', reason || 'The provider is not configured on this server yet (W6).'),
  );
}

/** A working Spotify that simply has nothing to play is not "not connected". */
function spotifyUnavailableCopy(availability) {
  switch (availability?.status) {
    case 'no_active_device':
      return ['No active device', availability.message || 'Open Spotify somewhere, then ask again.'];
    case 'premium_required':
      return ['Spotify Premium needed', availability.message || 'Playback control needs Premium.'];
    case 'unconfigured':
    case 'not_configured':
      return ['Spotify is not connected', availability.message || 'Connect Spotify from the app first.'];
    default:
      return ['Spotify is not available', availability?.message || 'The provider gave no reason.'];
  }
}

export function openSpotify() {
  style();
  const existing = document.getElementById('w-spotify');
  if (existing) { existing.style.zIndex = String(Number(existing.style.zIndex || 1) + 1); return existing; }
  const box = window.windowBox?.('spotify', 'Spotify', rect(6, 14, 30, 52), '', 'SPOTIFY / PROVIDER STATE');
  if (!box) return null;
  const body = box.querySelector('.winbody');
  body.replaceChildren();
  const root = element('div', 'jr-spotify');
  const card = element('div', 'jr-spotify-card');
  const status = element('div', 'jr-spotify-status');
  status.setAttribute('role', 'status');
  const bar = element('div', 'jr-spotify-bar');
  const fill = document.createElement('i');
  bar.append(fill);
  const controls = element('div', 'jr-spotify-controls');
  const buttons = {};
  for (const [action, label] of [['previous', 'Prev'], ['play', 'Play'], ['pause', 'Pause'], ['next', 'Next']]) {
    const button = element('button', 'techbtn', label);
    button.type = 'button';
    button.dataset.action = action;
    controls.append(button);
    buttons[action] = button;
  }
  root.append(card, bar, controls, status);
  body.append(root);

  const setStatus = (text, stateName = '') => { status.textContent = text; status.dataset.state = stateName; };

  const render = (data) => {
    const availability = data?.availability || {};
    if (data?.error || (availability.status && availability.status !== 'ready')) {
      const [title, reason] = spotifyUnavailableCopy(data?.error
        ? { status: data.error.code, message: data.error.message }
        : availability);
      spotifyUnconfigured(card, reason, title);
      controls.hidden = true;
      return;
    }
    const track = data?.track;
    if (!track) {
      card.replaceChildren(element('div', 'jr-spotify-title', 'Nothing playing'),
        element('div', 'jr-spotify-artist', availability.message || 'no active device'));
      controls.hidden = true;
      fill.style.width = '0%';
      bar.title = '';
      return;
    }
    controls.hidden = false;
    card.replaceChildren();
    const meta = element('div');
    const artists = Array.isArray(track.artists) ? track.artists.join(', ') : (track.artist || '');
    meta.append(
      element('div', 'jr-spotify-title', track.name || track.title || 'Nothing playing'),
      element('div', 'jr-spotify-artist', artists),
      element('div', 'jr-spotify-line', data.device?.name ? `device: ${data.device.name}` : 'no active device'),
    );
    card.append(meta);
    const elapsed = Number(track.progress_ms ?? data.progress_ms) || 0;
    const total = Number(track.duration_ms ?? data.duration_ms) || 0;
    fill.style.width = total ? `${Math.min(100, (elapsed / total) * 100)}%` : '0%';
    bar.title = total ? `${Math.round(elapsed / 1000)} s / ${Math.round(total / 1000)} s` : '';
    buttons.play.setAttribute('aria-pressed', String(Boolean(data.playing)));
  };

  // The providers are tools, not REST routes: `/v1/tools/{name}` is the one
  // audited door (CONTRACTS §5). Calling a made-up `/v1/spotify/state` would have
  // been a 404 that looked like an outage.
  const tool = async (name, args = {}) => {
    const out = await request(`/v1/tools/${name}`, { method: 'POST', body: { args } });
    if (!out?.ok) {
      const error = new Error(out?.error?.message || 'Spotify provider refused the call');
      error.code = out?.error?.code || 'provider_error';
      throw error;
    }
    return out.data || {};
  };

  const refresh = async () => {
    if (!box.isConnected) return stopSpotify();
    if (Date.now() < spotify.backoffUntil) return;
    try {
      const state = await tool('spotify.state');
      spotify.backoffUntil = 0;
      render(state);
      const availability = state.availability || {};
      setStatus(availability.status === 'ready' ? 'live' : availability.status || 'live');
    } catch (error) {
      const status409 = Number(error?.status);
      if (error?.code === 'not_configured' || status409 === 404 || status409 === 501) {
        spotifyUnconfigured(card, error?.message || 'Spotify provider not configured on this server.');
        setStatus('unconfigured', 'unconfigured');
      } else if (status409 === 429) {
        spotify.backoffUntil = Date.now() + 30_000;
        setStatus('rate limited · backing off 30 s', 'error');
      } else {
        spotifyUnconfigured(card, String(error?.message || error));
        setStatus(`unavailable · ${String(error?.message || error)}`, 'error');
      }
    }
    schedule();
  };

  const schedule = () => {
    clearTimeout(spotify.timer);
    if (!box.isConnected) return;
    if (document.visibilityState !== 'visible') return; // no polling while hidden
    spotify.timer = setTimeout(refresh, 5000);
  };

  const control = async (action) => {
    try {
      setStatus(`${action}…`, 'busy');
      const after = await tool('spotify.control', { action });
      render(after);
      // `applied` may be null when Spotify accepted the command (202/204) but the
      // player state has not caught up; that is "sent", not "failed".
      setStatus(after.applied === true ? 'live'
        : after.applied === null && after.accepted
          ? `command sent · ${after.applied_reason || 'waiting for the player'}`
          : (after.availability?.status || 'not applied'));
      schedule();
    } catch (error) {
      setStatus(`${action} failed: ${String(error?.message || error)}`, 'error');
    }
  };

  for (const [action, button] of Object.entries(buttons)) button.onclick = () => control(action);
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') refresh(); });
  refresh();
  return box;
}

function stopSpotify() {
  clearTimeout(spotify.timer);
  spotify.timer = 0;
}

// ------------------------------------------------------------ cloud desktop

const cloud = { session: null };

export function openCloudDesktop() {
  style();
  if (document.querySelector('.cloud-desktop')) return document.querySelector('.cloud-desktop');
  const surface = element('div', 'cloud-desktop');
  const frame = element('div', 'cloud-frame');
  const head = element('div', 'cloud-head');
  head.append(element('span', null, 'CLOUD DESKTOP / REMOTE SESSION'));
  const close = element('button', 'techbtn', 'Close');
  close.type = 'button';
  head.append(close);
  const body = element('div', 'cloud-body');
  const status = element('div', 'cloud-status');
  status.dataset.state = 'idle';
  status.textContent = 'Checking whether this server offers a cloud desktop…';
  const connect = element('button', 'techbtn', 'Connect');
  connect.type = 'button';
  const stage = element('div', 'cloud-stage', 'remote pixels are not shown without a real session');
  body.append(status, connect, stage);
  frame.append(head, body);
  surface.append(frame);
  document.querySelector('.workspace')?.append(surface);
  document.body.classList.add('jr-cloud-open');
  if (typeof window.engaged === 'function') window.engaged();

  let socket = null;
  const dispose = () => {
    try { socket?.close(); } catch { /* already closed */ }
    socket = null;
    cloud.session = null;
    surface.remove();
    document.body.classList.remove('jr-cloud-open');
    if (typeof window.engaged === 'function') window.engaged();
  };
  close.onclick = dispose;

  // CONTRACTS §4.2 names the provider `desktop.cloud`, and /v1/capabilities is
  // where the server says whether it exists. There is no session route in the
  // contract yet, so the honest client reports the provider state and refuses to
  // invent a stream; a made-up `/v1/cloud/session` would be a 404 dressed as W5.
  const checkProvider = async () => {
    status.dataset.state = 'busy';
    status.textContent = 'Checking whether this server offers a cloud desktop…';
    connect.disabled = true;
    try {
      const caps = await request('/v1/capabilities');
      const provider = (caps?.providers || []).find((row) => row.id === 'desktop.cloud');
      cloud.provider = provider || null;
      if (!provider || provider.status === 'unconfigured') {
        status.dataset.state = 'unconfigured';
        status.textContent = provider?.reason
          ? `Cloud desktop is not configured: ${provider.reason}`
          : 'Cloud desktop is not configured on this server (no desktop.cloud provider).';
        stage.textContent = 'no remote pixels without a configured provider';
        return;
      }
      if (provider.status !== 'ready') {
        status.dataset.state = 'unavailable';
        status.textContent = `Cloud desktop unavailable: ${provider.reason || provider.status}.`;
        return;
      }
      // The provider is ready, but no session endpoint is published in CONTRACTS
      // §6 for it yet; say exactly that instead of connecting to a guess.
      status.dataset.state = 'ready-provider';
      status.textContent = 'desktop.cloud is advertised as ready, but no session endpoint is in the contract yet.';
      stage.textContent = 'waiting for the W5 session route; no pixels are shown until it exists';
    } catch (error) {
      status.dataset.state = 'error';
      status.textContent = `Could not read capabilities: ${String(error?.message || error)}`;
    } finally {
      connect.disabled = false;
    }
  };
  connect.onclick = checkProvider;
  checkProvider();

  window.__jarvisCloud = { close: dispose, get session() { return cloud.session; } };
  return surface;
}
