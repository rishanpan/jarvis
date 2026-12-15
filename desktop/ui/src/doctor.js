// Connection Doctor (7.2.0, B-03 UI half).
//
// The shell owns the deep checks (DNS, TCP, TLS/Schannel, HTTP, auth, WS ticket,
// bridge, aircraft feed) in Rust's `connection_doctor`. This panel renders **every
// step the shell sends**, whatever its id, and then adds the checks the page can
// make for itself. The earlier version matched shell steps against a fixed row list,
// so six of eight were silently dropped — including TLS, the check this release is
// about. A panel that can look green without running a step is worse than a red one.
//
// Copy uses the shell's `copy_connection_report()` when present, so the clipboard
// text is the same text the Rust side considers safe.

import * as api from './api.js';
import { bridgeBase, invoke, isTauri } from './tauri.js';

const MAX_SECRET = /\b(sk-[A-Za-z0-9_-]{8,}|tvly-[A-Za-z0-9_-]{8,}|dev_[A-Za-z0-9]{8,})\b|Bearer\s+[A-Za-z0-9._-]{10,}|(ticket|access_token|device_token|token)=[^&\s]+/i;

function rowEl(id) {
  return document.querySelector(`#jr-doctor [data-row="${CSS.escape(id)}"]`);
}

function addRow({ id, label, state = 'waiting', detail = '', page = false }) {
  const list = document.querySelector('#jr-doctor [data-rows]');
  if (!list) return null;
  let el = rowEl(id);
  if (!el) {
    el = document.createElement('div');
    el.className = 'jrd-row';
    el.dataset.row = id;
    el.dataset.state = state;
    if (page) el.dataset.page = '1';
    el.innerHTML = '<i></i><b></b><span data-detail></span>';
    el.querySelector('b').textContent = label || id;
    // Shell rows belong above the page-side ones, whatever order they arrive in.
    const firstPage = list.querySelector('[data-page="1"]');
    if (page || !firstPage) list.append(el);
    else list.insertBefore(el, firstPage);
  }
  el.dataset.state = state;
  el.querySelector('[data-detail]').textContent = detail;
  return el;
}

// These are this window's own checks. They are created up front — not after their
// promise resolves — because a reader that waits for "no row is still waiting" then
// snapshots the list would otherwise miss a row that was appended late. That is how
// the `health` row went missing in CI while the shell's eight shots of it were fine.
const PAGE_ROWS = [
  { id: 'health', label: 'API health' },
  { id: 'socket', label: 'Realtime socket' },
  { id: 'audio', label: 'Voice audio' },
];

function currentReport() {
  return [...document.querySelectorAll('#jr-doctor .jrd-row')].map((el) => ({
    id: el.dataset.row,
    label: el.querySelector('b').textContent,
    state: el.dataset.state,
    detail: el.querySelector('[data-detail]').textContent,
  }));
}

function localReport() {
  const lines = [`Jarvis connection report · ${new Date().toISOString()}`, `page: ${location.href.split('?')[0]}`, ''];
  for (const item of currentReport()) lines.push(`${item.state.toUpperCase().padEnd(6)} ${item.label}: ${item.detail}`);
  return lines.join('\n');
}

export async function openDoctor({ status, reconnect, notify = () => {} } = {}) {
  let panel = document.querySelector('#jr-doctor');
  if (!panel) {
    panel = document.createElement('div');
    panel.id = 'jr-doctor';
    panel.innerHTML = `
      <header><b>Connection Doctor</b><button type="button" class="techbtn" data-close>Close</button></header>
      <p class="jrd-intro">Every step the app and the shell can check, with the exact result of each.</p>
      <div class="jrd-rows" data-rows></div>
      <div class="jrd-actions">
        <button type="button" class="techbtn" data-run>Run again</button>
        <button type="button" class="techbtn" data-copy>Copy report</button>
      </div>
      <p class="jrd-foot">A copy of this lives at Settings › Connection.</p>`;
    document.body.append(panel);
    panel.querySelector('[data-close]').onclick = () => panel.remove();
    panel.querySelector('[data-run]').onclick = () => run();
    panel.querySelector('[data-copy]').onclick = async (event) => {
      // The shell's own report is the one it has already checked for secrets.
      let text = '';
      try {
        text = (await invoke('copy_connection_report')) || '';
      } catch {
        text = '';
      }
      if (!text) text = localReport();
      if (MAX_SECRET.test(text)) {
        text = text.replace(new RegExp(MAX_SECRET.source, 'gi'), '[redacted]');
        notify('A secret was found in the report and redacted.');
      }
      try {
        await navigator.clipboard.writeText(text);
        event.currentTarget.textContent = 'Copied';
      } catch {
        window.prompt('Copy this report:', text);
      }
      setTimeout(() => { event.currentTarget.textContent = 'Copy report'; }, 1600);
    };
  }
  panel.hidden = false;

  async function run() {
    document.querySelector('#jr-doctor [data-rows]').replaceChildren();
    for (const spec of PAGE_ROWS) addRow({ ...spec, page: true });
    const started = performance.now();

    // 1. The shell's steps, all of them, in the order it sends them.
    if (!isTauri()) {
      addRow({ id: 'shell', label: 'Desktop shell', state: 'skip', detail: 'browser preview — the certificate and socket checks live in the app' });
    } else {
      try {
        const report = await invoke('connection_doctor');
        const steps = Array.isArray(report?.steps) ? report.steps : [];
        if (!steps.length) {
          addRow({ id: 'shell', label: 'Connection Doctor', state: 'fail', detail: 'the shell returned no steps' });
        }
        for (const step of steps) {
          addRow({
            id: step.id || step.name || `step-${steps.indexOf(step)}`,
            label: step.label || step.name || step.id,
            state: step.ok ? 'ok' : 'fail',
            detail: [step.detail, step.error].filter(Boolean).join(' — ') + (step.ms != null ? ` · ${step.ms} ms` : ''),
          });
        }
      } catch (error) {
        addRow({ id: 'shell', label: 'Connection Doctor', state: 'fail', detail: `the shell could not run it: ${error?.message || error}` });
      }
    }

    // 2. Bridge, only when the shell did not already answer for it.
    if (!rowEl('bridge')) {
      if (!isTauri()) {
        addRow({ id: 'bridge', label: 'Local bridge', state: 'skip', detail: 'no shell — /api/* is unavailable in a browser' });
      } else {
        try {
          const base = await bridgeBase();
          const res = await fetch(`${base}/api/system`, { signal: AbortSignal.timeout(6000) });
          addRow({ id: 'bridge', label: 'Local bridge', state: res.ok ? 'ok' : 'fail', detail: `${base} answered ${res.status}` });
        } catch (error) {
          addRow({ id: 'bridge', label: 'Local bridge', state: 'fail', detail: `${error?.name || 'error'}: ${error?.message || error}` });
        }
      }
    }

    // 3. Page-side checks: these are about this window, not the machine.
    try {
      const t0 = performance.now();
      const health = await api.health();
      addRow({ id: 'health', label: 'API health', state: 'ok', page: true,
        detail: `${Math.round(performance.now() - t0)} ms · build ${health?.build || '?'} · ${health?.model || 'model unknown'}` });
    } catch (error) {
      addRow({ id: 'health', label: 'API health', state: 'fail', page: true, detail: String(error?.message || error) });
    }

    if (!rowEl('auth')) {
      try {
        await api.ensureAccessToken(true);
        addRow({ id: 'auth', label: 'Device sign-in', state: 'ok', detail: 'access token exchanged' });
      } catch (error) {
        addRow({ id: 'auth', label: 'Device sign-in', state: 'fail', detail: String(error?.message || error) });
      }
    }

    const socket = window.JarvisBridge?.realtime?.socket;
    addRow({
      id: 'socket',
      page: true,
      label: 'Realtime socket',
      state: socket?.readyState === WebSocket.OPEN ? 'ok' : 'fail',
      detail: socket ? `readyState ${socket.readyState}${window.__lastHello?.session_id ? ` · ${window.__lastHello.session_id}` : ''}` : 'not connected',
    });

    if (!isTauri()) {
      addRow({ id: 'feeds', label: 'Live feeds', state: 'skip', detail: 'needs the desktop shell' });
    } else if (!rowEl('flights')) {
      try {
        const base = await bridgeBase();
        const res = await fetch(`${base}/api/flights?lat=52.07&lon=4.30&radius=25`, { signal: AbortSignal.timeout(12000) });
        addRow({ id: 'feeds', label: 'Live feeds', state: res.ok ? 'ok' : 'fail', detail: `flights answered ${res.status}` });
      } catch (error) {
        addRow({ id: 'feeds', label: 'Live feeds', state: 'fail', detail: `${error?.name || 'error'}: ${error?.message || error}` });
      }
    }

    const ctx = window.JarvisBridge?.speaker?.context;
    addRow({
      id: 'audio',
      page: true,
      label: 'Voice audio',
      state: ctx ? 'ok' : 'skip',
      detail: ctx ? `AudioContext ${ctx.state} · ${Math.round(ctx.sampleRate / 1000)} kHz` : 'opens with the first reply',
    });

    const rows = currentReport();
    const failed = rows.filter((r) => r.state === 'fail').length;
    panel.querySelector('.jrd-foot').textContent =
      `${rows.length} checks in ${Math.round(performance.now() - started)} ms · ` +
      `${failed ? `${failed} failed` : 'nothing failed'}` +
      (status?.phase ? ` · app state: ${status.phase}` : '');
    notify(failed ? `Doctor: ${failed} check${failed === 1 ? '' : 's'} failed` : 'Doctor: all checks passed');
  }

  await run();
  return panel;
}
