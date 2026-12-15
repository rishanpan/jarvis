// V8.2 §2.2: the Jarvis Desktop / PC widget.
//
// The window shows this PC's screen, captured by the shell (`capture_screen`), and
// can drive it through the operator: every click and every typed block asks the
// policy for a one-shot approval first, and the refusal is shown as the policy
// worded it. Nothing here fakes a stream: the shell offline, a stalled capture and
// native control missing are three different, stated states.

import { captureScreen } from './tauri.js';

const STYLE_ID = 'jr-pc-widget-style';
const WINDOW_ID = 'w-pc';
const POLL_MS = 900;
const STALL_MS = 3000;

const CSS = `
#w-pc .winbody { display:flex; flex-direction:column; min-height:0; overflow:hidden; padding:0; }
.jr-pc { display:flex; flex-direction:column; flex:1; min-height:0; min-width:0; color:var(--ink); font:12px/1.5 'Poppins','Segoe UI',sans-serif; }
.jr-pc-head { display:flex; align-items:center; gap:8px; flex-wrap:wrap; padding:8px 12px; border-bottom:1px solid var(--line); font:10px var(--mono); letter-spacing:1.2px; color:var(--muted); text-transform:uppercase; }
.jr-pc-dot { width:6px; height:6px; border:1px solid currentColor; background:transparent; }
.jr-pc-head[data-state='live'] { color:var(--accent); }
.jr-pc-head[data-state='live'] .jr-pc-dot { background:var(--accent); box-shadow:0 0 6px var(--accent); }
.jr-pc-head[data-state='stalled'] { color:#ffc861; }
.jr-pc-head[data-state='stalled'] .jr-pc-dot { background:#ffc861; }
.jr-pc-head[data-state='offline'], .jr-pc-head[data-state='error'] { color:#ff8fa3; }
.jr-pc-head[data-state='offline'] .jr-pc-dot, .jr-pc-head[data-state='error'] .jr-pc-dot { background:#ff8fa3; }
.jr-pc-meta { margin-left:auto; letter-spacing:.6px; }
.jr-pc-stage { position:relative; flex:1; min-height:0; display:grid; place-items:center; background:#03090f; border-bottom:1px solid var(--line); overflow:hidden; }
.jr-pc-stage img { width:100%; height:100%; object-fit:contain; display:block; }
.jr-pc-stage[data-input='on'] img { cursor:crosshair; }
.jr-pc-empty { position:absolute; inset:0; display:grid; place-items:center; padding:16px; text-align:center; color:var(--muted); font:10px var(--mono); letter-spacing:1px; text-transform:uppercase; }
.jr-pc-stage.has-frame .jr-pc-empty { display:none; }
.jr-pc-hud { position:absolute; inset:0; pointer-events:none; box-shadow:inset 0 0 40px #0006; }
.jr-pc-foot { display:flex; flex-direction:column; gap:8px; padding:10px 12px; }
.jr-pc-row { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.jr-pc-status { font:10px/1.5 var(--mono); color:var(--muted); min-height:15px; overflow-wrap:anywhere; }
.jr-pc-status[data-state='error'] { color:#ff8fa3; }
.jr-pc-status[data-state='busy'] { color:var(--accent); }
.jr-pc button { min-height:28px; padding:4px 9px; border:1px solid var(--line); background:transparent; color:var(--ink); font:600 10px/1.4 var(--mono); letter-spacing:.8px; cursor:pointer; }
.jr-pc button:hover:not(:disabled) { color:var(--accent); border-color:var(--accent); }
.jr-pc button[aria-pressed='true'] { border-color:var(--accent); color:var(--accent); }
.jr-pc button:disabled { opacity:.4; cursor:not-allowed; }
.jr-pc :focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
.jr-pc input[type='text'] { flex:1; min-width:120px; padding:6px 8px; border:1px solid var(--line); background:#071522; color:var(--ink); font:12px var(--mono); }
.jr-pc-note { font:10px/1.5 var(--mono); color:var(--muted); }
`;

function style() {
  if (document.getElementById(STYLE_ID)) return;
  const node = document.createElement('style');
  node.id = STYLE_ID;
  node.textContent = CSS;
  document.head.append(node);
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = String(text);
  return node;
}

function nativeInvoke(name, args) {
  const api = window.__TAURI_INTERNALS__ || window.__TAURI__ || {};
  const fn = api.invoke || api.core?.invoke;
  if (typeof fn !== 'function') throw new Error('native control unavailable: the desktop shell is not present');
  return fn.call(api.core || api, name, args || {});
}

/** The visible rectangle of an `object-fit: contain` image inside its box. */
function contentRect(image) {
  const box = image.getBoundingClientRect();
  const iw = image.naturalWidth || box.width;
  const ih = image.naturalHeight || box.height;
  if (!iw || !ih) return null;
  const scale = Math.min(box.width / iw, box.height / ih);
  const width = iw * scale;
  const height = ih * scale;
  return {
    left: box.left + (box.width - width) / 2,
    top: box.top + (box.height - height) / 2,
    width,
    height,
  };
}

export function openPCWidget() {
  style();
  const existing = document.getElementById(WINDOW_ID);
  if (existing) {
    existing.style.zIndex = String(Number(existing.style.zIndex || 1) + 1);
    const input = existing.querySelector('.jr-pc-input');
    if (input) input.focus({ preventScroll: true });
    return existing;
  }
  if (typeof window.windowBox !== 'function' || typeof window.rect !== 'function') return null;
  // `windowBox` prefixes the id itself, so it takes `pc` and the DOM id is `w-pc`.
  const box = window.windowBox(WINDOW_ID.replace(/^w-/, ''), 'Jarvis Desktop / PC', window.rect(32, 10, 50, 74), '', 'LOCAL PC / OPERATOR-GATED');
  if (!box) return null;
  const body = box.querySelector('.winbody');
  if (!body) return null;
  body.replaceChildren();

  const root = el('div', 'jr-pc');
  const head = el('div', 'jr-pc-head');
  const dot = el('i', 'jr-pc-dot');
  const state = el('span', null, 'CONNECTING');
  const meta = el('span', 'jr-pc-meta', '');
  head.append(dot, state, meta);

  const stage = el('div', 'jr-pc-stage');
  stage.dataset.input = 'off';
  const image = document.createElement('img');
  image.alt = 'Live view of this PC screen';
  image.draggable = false;
  const empty = el('div', 'jr-pc-empty', 'waiting for the first frame');
  const hud = el('div', 'jr-pc-hud');
  stage.append(image, empty, hud);

  const foot = el('div', 'jr-pc-foot');
  const status = el('div', 'jr-pc-status');
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');
  const rowA = el('div', 'jr-pc-row');
  const pause = el('button', null, 'PAUSE');
  pause.type = 'button';
  pause.setAttribute('aria-label', 'Pause or resume the live view');
  const inputToggle = el('button', null, 'ENABLE INPUT');
  inputToggle.type = 'button';
  inputToggle.setAttribute('aria-pressed', 'false');
  inputToggle.setAttribute('aria-label', 'Enable pointer and keyboard control');
  const note = el('div', 'jr-pc-note', 'Input is off. When it is on, every click and every typed block needs a one-shot approval from the operator policy.');
  rowA.append(pause, inputToggle);

  const rowB = el('div', 'jr-pc-row');
  const text = document.createElement('input');
  text.type = 'text';
  text.placeholder = 'Text to type on this PC';
  text.setAttribute('aria-label', 'Text to type on this PC');
  const typeButton = el('button', null, 'TYPE');
  typeButton.type = 'button';
  typeButton.setAttribute('aria-label', 'Type this text on the PC');
  rowB.append(text, typeButton);
  rowB.hidden = true;
  foot.append(status, rowA, note, rowB);
  root.append(head, stage, foot);
  body.append(root);

  let disposed = false;
  let paused = false;
  let inputOn = false;
  let failures = 0;
  let frames = 0;
  let lastFrameAt = 0;
  let timer = 0;
  let busy = false;
  let screen = null;
  let lastActionAt = 0;

  const alive = () => !disposed && box.isConnected;
  const setStatus = (line, stateName = '') => {
    if (!alive()) return;
    status.textContent = line;
    status.dataset.state = stateName;
  };
  const setState = (word, stateName) => {
    if (!alive()) return;
    state.textContent = word;
    head.dataset.state = stateName;
  };

  async function screenInfo() {
    if (screen) return screen;
    try {
      const info = await nativeInvoke('screen_info');
      if (Number(info?.width) > 0 && Number(info?.height) > 0) {
        screen = { width: Number(info.width), height: Number(info.height), scale: Number(info.scale) || 1 };
      }
    } catch {
      /* the view still works; only pointer mapping needs this */
    }
    return screen;
  }

  function paintAge() {
    if (!alive()) return;
    const age = lastFrameAt ? Math.round(performance.now() - lastFrameAt) : null;
    clearTimeout(paintAge.timer);
    paintAge.timer = setTimeout(paintAge, 500);
    if (paused) { setState('PAUSED', 'paused'); return; }
    if (failures >= 2) { setState('SHELL OFFLINE', 'offline'); return; }
    if (age !== null && age > STALL_MS) { setState('STALLED', 'stalled'); return; }
    if (frames) setState('LIVE', 'live');
    meta.textContent = age === null ? '' : `${Math.round(age)} MS · ${image.naturalWidth}×${image.naturalHeight}`;
  }

  async function grab() {
    if (!alive() || paused) return;
    try {
      const shot = await captureScreen();
      const base64 = shot?.jpegBase64 || shot?.pngBase64;
      if (!alive()) return;
      if (!base64) throw new Error('the shell returned no pixels');
      image.src = `data:image/jpeg;base64,${base64}`;
      stage.classList.add('has-frame');
      frames += 1;
      failures = 0;
      lastFrameAt = performance.now();
      // A frame is not news after the first one, and it must not erase a refusal that
      // the operator just returned: that is the line the user needs to read.
      if (frames === 1) setStatus('live view active · input is off');
      else if (status.dataset.state !== 'error' && performance.now() - lastActionAt > 4000) {
        setStatus(`live · ${shot.width || image.naturalWidth}×${shot.height || image.naturalHeight} capture`);
      }
    } catch (error) {
      if (!alive()) return;
      failures += 1;
      setStatus(`capture failed (${failures}): ${String(error?.message || error)}`, 'error');
      if (failures >= 2) setState('SHELL OFFLINE', 'offline');
    }
  }

  function loop() {
    clearTimeout(timer);
    if (!alive()) return;
    if (document.visibilityState === 'hidden') {
      setState('PAUSED', 'paused');
      timer = setTimeout(loop, POLL_MS);
      return;
    }
    grab().finally(() => {
      if (!alive()) return;
      timer = setTimeout(loop, POLL_MS);
    });
  }

  async function approve(command, target) {
    const answer = await nativeInvoke('op_approve', { command, target });
    const id = answer?.approval_id;
    if (!id) throw new Error('the operator returned no approval id');
    return id;
  }

  image.addEventListener('click', async (event) => {
    if (!alive() || !inputOn || busy) return;
    const rect = contentRect(image);
    if (!rect) { setStatus('no frame to click on yet', 'error'); return; }
    if (event.clientX < rect.left || event.clientX > rect.left + rect.width
      || event.clientY < rect.top || event.clientY > rect.top + rect.height) {
      setStatus('that click landed on the letterbox, not the screen', 'error');
      return;
    }
    const info = await screenInfo();
    if (!info) { setStatus('screen_info is unavailable, so a click cannot be placed honestly', 'error'); return; }
    const u = (event.clientX - rect.left) / rect.width;
    const v = (event.clientY - rect.top) / rect.height;
    const x = Math.round(u * info.width);
    const y = Math.round(v * info.height);
    busy = true;
    lastActionAt = performance.now();
    setStatus(`asking approval for a click at ${x},${y}…`, 'busy');
    try {
      const approvalId = await approve('op_pointer_click', `${x},${y},left`);
      await nativeInvoke('op_pointer_click', { x, y, button: 'left', approvalId });
      setStatus(`clicked ${x},${y}`);
    } catch (error) {
      setStatus(String(error?.message || error), 'error');
      lastActionAt = performance.now();
    } finally {
      busy = false;
    }
  });

  typeButton.addEventListener('click', async () => {
    if (!alive() || !inputOn || busy) return;
    const value = text.value;
    if (!value) { setStatus('nothing to type', 'error'); return; }
    busy = true;
    lastActionAt = performance.now();
    setStatus(`asking approval to type ${value.length} characters…`, 'busy');
    try {
      const approvalId = await approve('op_key_type', value);
      await nativeInvoke('op_key_type', { text: value, approvalId });
      setStatus(`typed ${value.length} characters`);
      text.value = '';
    } catch (error) {
      setStatus(String(error?.message || error), 'error');
      lastActionAt = performance.now();
    } finally {
      busy = false;
    }
  });

  pause.addEventListener('click', () => {
    if (!alive()) return;
    paused = !paused;
    pause.textContent = paused ? 'RESUME' : 'PAUSE';
    pause.setAttribute('aria-pressed', String(paused));
    setStatus(paused ? 'live view paused; no frames are captured' : 'live view resumed');
  });

  inputToggle.addEventListener('click', () => {
    if (!alive()) return;
    inputOn = !inputOn;
    inputToggle.setAttribute('aria-pressed', String(inputOn));
    inputToggle.textContent = inputOn ? 'DISABLE INPUT' : 'ENABLE INPUT';
    stage.dataset.input = inputOn ? 'on' : 'off';
    rowB.hidden = !inputOn;
    setStatus(inputOn
      ? 'input on: each action is approved once, by the operator policy'
      : 'input off: the view is read-only');
  });

  const onVisibility = () => {
    if (!alive()) return;
    if (document.visibilityState === 'visible') setState(frames ? 'LIVE' : 'CONNECTING', 'live');
  };
  document.addEventListener('visibilitychange', onVisibility);

  const observer = new MutationObserver(() => {
    if (!alive()) stop();
  });
  const stop = () => {
    if (disposed) return;
    disposed = true;
    clearTimeout(timer);
    clearTimeout(paintAge.timer);
    document.removeEventListener('visibilitychange', onVisibility);
    observer.disconnect();
  };
  observer.observe(document.documentElement, { childList: true, subtree: true });
  box.addEventListener('jarvis:window-close', stop, { once: true });

  paintAge();
  setStatus('requesting the first frame…', 'busy');
  loop();
  return box;
}
