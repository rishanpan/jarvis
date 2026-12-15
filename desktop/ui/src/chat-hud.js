const ID = 'w-chat';
const KEY = 'jarvis.chat.v2';
const LEGACY_KEY = 'jarvis.chat.v1';
const MAX_ROWS = 200;
const MAX_FILE = 20 * 1024;

function el(tag, cls = '', text = '') {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text) node.textContent = text;
  return node;
}

function button(text, label, cls = '') {
  const node = el('button', `chat-btn ${cls}`, text);
  node.type = 'button';
  node.setAttribute('aria-label', label);
  return node;
}

function loadRows() {
  try {
    const current = localStorage.getItem(KEY);
    const legacy = current === null ? localStorage.getItem(LEGACY_KEY) : null;
    const parsed = JSON.parse(current ?? legacy ?? '[]');
    const rows = Array.isArray(parsed) ? parsed.filter(row =>
      row && ['you', 'jarvis', 'error'].includes(row.role) &&
      typeof row.text === 'string'
    ).slice(-MAX_ROWS) : [];

    if (current === null) {
      localStorage.setItem(KEY, JSON.stringify(rows));
      localStorage.removeItem(LEGACY_KEY);
    }
    return rows;
  } catch {
    return [];
  }
}

function saveRows(rows) {
  try {
    localStorage.setItem(KEY, JSON.stringify(rows.slice(-MAX_ROWS)));
    return true;
  } catch {
    return false;
  }
}

function renderText(target, text) {
  const fragment = document.createDocumentFragment();
  let fence = '', buffer = [];

  const flush = () => {
    if (buffer.length || fence) {
      fragment.append(el(fence ? 'pre' : 'div', '', buffer.join('\n')));
    }
    buffer = [];
  };

  for (const line of String(text).split(/\r?\n/)) {
    const marker = line.match(/^[ \t]*(`{3,}|~{3,})(.*)$/);
    if (!fence && marker) {
      flush();
      fence = marker[1];
    } else if (fence && marker && marker[1][0] === fence[0] &&
               marker[1].length >= fence.length && !marker[2].trim()) {
      flush();
      fence = '';
    } else {
      buffer.push(line);
    }
  }

  flush();
  target.replaceChildren(fragment);
}

function focusWindow(root) {
  if (!root?.isConnected) return;
  const target = root.querySelector(
    '.chat-input:not(:disabled), .chat-stop:not(:disabled)'
  ) || root;
  if (target === root && !root.hasAttribute('tabindex')) root.tabIndex = -1;
  target.focus({ preventScroll: true });
}

let styleNode = null;

function injectStyle() {
  if (styleNode?.isConnected) return;
  styleNode = document.getElementById('jr-chat-hud-style');
  if (styleNode) return;
  styleNode = document.createElement('style');
  styleNode.id = 'jr-chat-hud-style';
  styleNode.textContent = chatCss();
  document.head.append(styleNode);
}

export function openChat() {
  injectStyle();
  const existing = document.getElementById(ID);
  if (existing) {
    focusWindow(existing);
    return existing;
  }

  if (typeof window.windowBox !== 'function' ||
      typeof window.rect !== 'function') return null;

  // `windowBox` prefixes the id itself, so it takes `chat` and the DOM id is `w-chat`.
  const root = window.windowBox(
    ID.replace(/^w-/, ''), 'CHAT', window.rect(24, 12, 52, 76), '◈', 'chat'
  );
  const winbody = root?.querySelector('.winbody');
  if (!root?.isConnected || !winbody) return null;

  const life = new AbortController();
  const listen = (node, type, fn) =>
    node.addEventListener(type, fn, { signal: life.signal });

  let rows = loadRows(), attachments = [], lastUser = '';
  let active = null, disposed = false, reading = false, readVersion = 0;
  let clearTimer = 0, clearUntil = 0, connectionTimer = 0;
  let observer = null;

  const alive = () => !disposed && root.isConnected &&
    document.getElementById(ID) === root;

  const hud = el('section', 'chat-hud');
  const header = el('div', 'chat-header');
  const connection = el('div', 'chat-connection');
  const dot = el('span', 'chat-dot');
  const connectionText = el('span');
  connection.setAttribute('role', 'status');
  dot.setAttribute('aria-hidden', 'true');
  connection.append(dot, connectionText);

  const count = el('span', 'chat-count');
  const clear = button('CLEAR', 'Clear chat history');
  header.append(connection, count, clear);

  const log = el('div', 'chat-log');
  log.setAttribute('role', 'log');
  log.setAttribute('aria-label', 'Conversation history');
  log.setAttribute('aria-live', 'polite');
  log.setAttribute('aria-relevant', 'additions text');
  log.setAttribute('aria-busy', 'false');
  log.tabIndex = 0;

  const composer = el('div', 'chat-composer');
  const chips = el('div', 'chat-attachments');
  const status = el('div', 'chat-status');
  status.setAttribute('role', 'status');

  const input = el('textarea', 'chat-input');
  input.rows = 1;
  input.placeholder = 'Message Jarvis…';
  input.setAttribute('aria-label', 'Message Jarvis');

  const toolbar = el('div', 'chat-toolbar');
  const attach = button('＋ ATTACH', 'Attach text files');
  const hint = el('span', 'chat-hint', 'ENTER TO SEND · SHIFT+ENTER FOR NEW LINE');
  const send = button('SEND', 'Send message', 'chat-send');
  const stop = button('■ STOP', 'Stop response', 'chat-stop');

  const picker = el('input');
  picker.type = 'file';
  picker.multiple = true;
  picker.hidden = true;
  picker.setAttribute('aria-label', 'Choose text attachments');

  toolbar.append(attach, hint, send, stop);
  composer.append(chips, input, status, toolbar, picker);
  hud.append(header, log, composer);
  winbody.replaceChildren(hud);

  function nearBottom() {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 48;
  }

  function scrollEnd() {
    if (alive()) log.scrollTop = log.scrollHeight;
  }

  function resizeInput() {
    if (!alive()) return;
    input.style.height = 'auto';
    input.style.height = `${Math.min(140, Math.max(36, input.scrollHeight + 2))}px`;
  }

  function setStatus(text) {
    if (alive()) status.textContent = text;
  }

  function persist() {
    if (!saveRows(rows)) setStatus('LOCAL STORAGE UNAVAILABLE — HISTORY NOT SAVED');
  }

  function updateConnection() {
    if (!alive()) return;
    const online = Boolean(window.JarvisBridge);
    const value = online ? 'online' : 'offline';
    if (connection.dataset.state === value) return;
    connection.dataset.state = value;
    connectionText.textContent = online ? 'BRIDGE ONLINE' : 'BRIDGE OFFLINE';
  }

  function sync() {
    if (!alive()) return;
    const busy = Boolean(active);
    input.disabled = busy;
    attach.disabled = busy || reading;
    send.disabled = busy || reading || (!input.value.trim() && !attachments.length);
    stop.hidden = !busy;
    stop.disabled = !busy;
    clear.disabled = busy || !rows.length;
    log.setAttribute('aria-busy', String(busy));
    count.textContent = `${rows.length} ${rows.length === 1 ? 'MSG' : 'MSGS'}`;

    for (const node of hud.querySelectorAll('.chat-retry, .chat-remove')) {
      node.disabled = busy || reading;
    }
    updateConnection();
  }

  function makeRow(row, retryText = '') {
    const node = el('article', 'chat-msg');
    node.dataset.role = row.role;
    const label = el('div', 'chat-speaker', row.role === 'you' ? 'YOU' : 'JARVIS');
    const body = el('div', 'chat-text');
    renderText(body, row.text);
    node.append(label, body);

    if (row.meta || (row.role === 'error' && retryText)) {
      const meta = el('div', 'chat-meta');
      if (row.meta) {
        const value = typeof row.meta === 'object'
          ? JSON.stringify(row.meta) : String(row.meta);
        meta.append(el('span', 'chat-chip', value));
      }
      if (row.role === 'error' && retryText) {
        const retry = button('RETRY', 'Retry message', 'chat-retry');
        listen(retry, 'click', () => start(retryText));
        meta.append(retry);
      }
      node.append(meta);
    }
    return node;
  }

  function appendRow(role, text, meta = '') {
    if (!alive()) return;
    const follow = nearBottom();
    const row = { role, text, meta, at: Date.now() };
    if (role === 'you') lastUser = text;
    rows.push(row);
    log.append(makeRow(row, lastUser));

    while (rows.length > MAX_ROWS) {
      rows.shift();
      log.firstElementChild?.remove();
    }

    persist();
    if (follow || role === 'you') scrollEnd();
  }

  for (const row of rows) {
    if (row.role === 'you') lastUser = row.text;
    log.append(makeRow(row, lastUser));
  }

  function renderAttachments() {
    if (!alive()) return;
    chips.replaceChildren();
    attachments.forEach((file, index) => {
      const chip = el('span', 'chat-chip');
      const name = el('span', 'chat-filename', file.name);
      name.title = file.name;
      const remove = button('×', `Remove ${file.name}`, 'chat-remove');
      listen(remove, 'click', () => {
        if (!alive() || active || reading) return;
        attachments.splice(index, 1);
        renderAttachments();
      });
      chip.append(name, remove);
      chips.append(chip);
    });
    sync();
  }

  function resetComposer() {
    if (!alive()) return;
    readVersion++;
    reading = false;
    attachments = [];
    input.value = '';
    picker.value = '';
    setStatus('');
    renderAttachments();
    resizeInput();
  }

  listen(attach, 'click', () => {
    if (alive() && !active && !reading) picker.click();
  });

  listen(picker, 'change', async () => {
    if (!alive() || active || reading) return;
    const files = Array.from(picker.files || []);
    picker.value = '';
    if (!files.length) return;

    const version = ++readVersion;
    const errors = [];
    reading = true;
    setStatus('READING ATTACHMENTS…');
    sync();

    for (const file of files) {
      if (!alive() || version !== readVersion) return;
      if (file.size > MAX_FILE) {
        errors.push(`${file.name}: exceeds 20 KB`);
        continue;
      }

      try {
        const mime = file.type.toLowerCase();
        if (mime && !/^text\//.test(mime) &&
            !/(?:json|xml|javascript|yaml|toml)$/.test(mime) &&
            mime !== 'application/octet-stream') throw new Error('not text');

        const text = new TextDecoder('utf-8', { fatal: true })
          .decode(await file.arrayBuffer());

        if (/[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]/.test(text)) {
          throw new Error('binary content');
        }

        if (!alive() || version !== readVersion) return;
        attachments.push({ name: file.name.replace(/[\r\n]/g, ' '), text });
      } catch {
        errors.push(`${file.name}: unreadable UTF-8 text`);
      }
    }

    if (!alive() || version !== readVersion) return;
    reading = false;
    setStatus(errors.join(' · '));
    renderAttachments();
    input.focus();
  });

  function disarmClear() {
    clearTimeout(clearTimer);
    clearTimer = clearUntil = 0;
    if (!alive()) return;
    clear.textContent = 'CLEAR';
    clear.dataset.armed = 'false';
    clear.setAttribute('aria-label', 'Clear chat history');
  }

  listen(clear, 'click', () => {
    if (!alive() || active || !rows.length) return;
    if (clearUntil && performance.now() <= clearUntil) {
      disarmClear();
      rows = [];
      lastUser = '';
      log.replaceChildren();
      persist();
      sync();
      input.focus();
      return;
    }

    disarmClear();
    clearUntil = performance.now() + 3000;
    clear.textContent = 'CONFIRM CLEAR';
    clear.dataset.armed = 'true';
    clear.setAttribute('aria-label', 'Confirm clearing chat history');
    clearTimer = setTimeout(disarmClear, 3000);
  });

  function makePending() {
    const node = el('article', 'chat-msg chat-pending');
    node.dataset.role = 'jarvis';
    const body = el('div', 'chat-text');
    const dots = el('span', 'chat-typing');
    dots.setAttribute('aria-hidden', 'true');
    for (let i = 0; i < 3; i++) dots.append(el('i'));
    body.append(dots, el('span', 'chat-hint', 'PROCESSING'));
    node.append(el('div', 'chat-speaker', 'JARVIS'), body);
    log.append(node);
    scrollEnd();
    return { node, body };
  }

  function receiveToken(turn, token) {
    if (!alive() || active !== turn || turn.controller.signal.aborted ||
        typeof token !== 'string' || !token.length) return;

    if (!turn.stream.length) {
      turn.pending.body.replaceChildren();
      turn.pending.node.classList.remove('chat-pending');
    }

    turn.stream += token;
    if (turn.frame) return;
    turn.frame = requestAnimationFrame(() => {
      turn.frame = 0;
      if (!alive() || active !== turn || turn.controller.signal.aborted) return;
      const follow = nearBottom();
      turn.pending.body.textContent = turn.stream;
      if (follow) scrollEnd();
    });
  }

  function settle(turn, role, text, meta) {
    if (!alive() || active !== turn) return;
    cancelAnimationFrame(turn.frame);
    const follow = nearBottom();
    active = null;
    turn.pending.node.remove();
    appendRow(role, text, meta);
    sync();
    if (follow) scrollEnd();
    input.focus({ preventScroll: true });
  }

  async function start(payload, consumeDraft = false) {
    if (!alive() || active || reading || !payload.trim()) return;

    disarmClear();
    if (consumeDraft) resetComposer();

    const turn = {
      controller: new AbortController(),
      stream: '', frame: 0, pending: null
    };

    active = turn;
    appendRow('you', payload);
    turn.pending = makePending();
    sync();
    stop.focus({ preventScroll: true });

    try {
      const bridge = window.JarvisBridge;
      if (typeof bridge?.ask !== 'function') throw new Error('BRIDGE OFFLINE');

      const result = await bridge.ask(payload, {
        logged: true,
        voiceSignal: turn.controller.signal,
        onToken: token => receiveToken(turn, token)
      });

      if (!alive() || active !== turn || turn.controller.signal.aborted) return;

      const reply = [result?.text, result?.reply, result?.spoken, turn.stream]
        .find(value => typeof value === 'string' && value.trim());

      if (!reply) throw new Error('Jarvis returned an empty response.');

      const ms = result?.firstAudioMs;
      const meta = Number.isFinite(ms) && ms >= 0
        ? `FIRST AUDIO · ${Math.round(ms)} MS` : '';

      settle(turn, 'jarvis', reply, meta);
    } catch (error) {
      if (!alive() || active !== turn) return;
      const aborted = turn.controller.signal.aborted || error?.name === 'AbortError';
      settle(turn, 'error',
        aborted ? 'Response stopped.' : error?.message || 'Conversation failed.',
        aborted ? 'STOPPED' : 'FAILED');
    }
  }

  function sendMessage() {
    if (!alive() || active || reading) return;
    const payload = [
      input.value.trim(),
      ...attachments.map(file => `--- ${file.name} ---\n${file.text}`)
    ].filter(Boolean).join('\n\n');

    if (payload) start(payload, true);
  }

  listen(send, 'click', sendMessage);
  listen(stop, 'click', () => {
    if (!alive() || !active) return;
    const turn = active;
    turn.controller.abort();
    // The same interrupt a barge-in sends: a stopped turn must also stop the voice
    // turn it shares the session with, or the reply keeps playing after Stop.
    try { window.JarvisBridge?.realtime?.emitCmd?.('interrupt'); } catch { /* socket optional */ }
    settle(turn, 'error', 'Response stopped.', 'STOPPED');
  });

  listen(input, 'input', () => {
    resizeInput();
    sync();
  });

  listen(composer, 'keydown', event => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Escape' && !active) {
      event.preventDefault();
      event.stopPropagation();
      resetComposer();
      input.focus();
    } else if (event.target === input && event.key === 'Enter' &&
               (!event.shiftKey || event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      sendMessage();
    }
  });

  function cleanup() {
    if (disposed) return;
    disposed = true;
    readVersion++;
    clearTimeout(clearTimer);
    clearInterval(connectionTimer);
    if (active) {
      cancelAnimationFrame(active.frame);
      active.controller.abort();
      active = null;
    }
    observer?.disconnect();
    life.abort();
  }

  listen(root, 'jarvis:window-close', cleanup);
  observer = new MutationObserver(() => {
    if (!alive()) cleanup();
  });
  observer.observe(document.documentElement, { childList: true, subtree: true });
  connectionTimer = setInterval(updateConnection, 1000);

  resizeInput();
  sync();
  scrollEnd();
  focusWindow(root);
  return root;
}

export function chatCss() {
  return `
#w-chat .winbody { display:flex; flex-direction:column; min-height:0; overflow:hidden; padding:0; }
#w-chat .chat-hud { display:flex; flex:1; flex-direction:column; min-height:0; min-width:0; overflow:hidden; color:var(--ink); font-family:var(--mono); }
#w-chat .chat-hud *, #w-chat .chat-hud *::before { box-sizing:border-box; }
#w-chat .chat-header { display:flex; align-items:center; flex-wrap:wrap; gap:8px; padding:8px 12px; border-bottom:1px solid var(--line); background:rgba(127,127,127,.025); }
#w-chat .chat-connection { display:flex; align-items:center; gap:8px; font-size:10px; letter-spacing:1px; color:var(--muted); }
#w-chat .chat-dot { width:6px; height:6px; border:1px solid currentColor; border-radius:50%; }
#w-chat .chat-connection[data-state="online"] { color:var(--accent); }
#w-chat .chat-connection[data-state="online"] .chat-dot { background:var(--accent); }
#w-chat .chat-count { margin-left:auto; color:var(--muted); font-size:10px; letter-spacing:1px; font-variant-numeric:tabular-nums; }
#w-chat .chat-log { flex:1; min-height:0; min-width:0; overflow:auto; overscroll-behavior:contain; scrollbar-width:thin; scrollbar-color:var(--line) transparent; padding:12px; }
#w-chat .chat-msg { min-width:0; margin-bottom:12px; padding:12px; border:1px solid var(--line); border-left:2px solid var(--muted); background:rgba(127,127,127,.025); }
#w-chat .chat-msg[data-role="jarvis"] { border-left-color:var(--accent); }
#w-chat .chat-msg[data-role="error"] { border-left-color:#e88b8b; }
#w-chat .chat-speaker { display:flex; align-items:center; gap:8px; margin-bottom:8px; color:var(--muted); font-size:10px; font-weight:600; letter-spacing:1.4px; }
#w-chat .chat-speaker::after { content:""; height:1px; flex:1; background:var(--line); }
#w-chat [data-role="jarvis"] .chat-speaker { color:var(--accent); }
#w-chat [data-role="error"] .chat-speaker { color:#e88b8b; }
#w-chat .chat-text { font-family:system-ui,sans-serif; font-size:13px; line-height:1.65; white-space:pre-wrap; overflow-wrap:anywhere; }
#w-chat .chat-text pre { margin:8px 0; padding:12px; border:1px solid var(--line); background:rgba(0,0,0,.24); font:12px/1.6 var(--mono); white-space:pre; overflow:auto; }
#w-chat .chat-meta, #w-chat .chat-attachments { display:flex; flex-wrap:wrap; align-items:center; gap:4px; }
#w-chat .chat-meta { margin-top:8px; }
#w-chat .chat-chip { display:inline-flex; align-items:center; gap:4px; max-width:100%; min-width:0; padding:4px 8px; border:1px solid var(--line); color:var(--muted); font-size:10px; overflow-wrap:anywhere; }
#w-chat .chat-composer { display:flex; flex-direction:column; gap:8px; padding:12px; border-top:1px solid var(--line); background:rgba(127,127,127,.025); }
#w-chat .chat-attachments:empty, #w-chat .chat-status:empty { display:none; }
#w-chat .chat-filename { min-width:0; max-width:220px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
#w-chat .chat-input { display:block; width:100%; min-height:36px; max-height:140px; resize:none; overflow:auto; padding:8px 12px; border:1px solid var(--line); border-radius:0; background:rgba(0,0,0,.18); color:var(--ink); font:13px/1.5 system-ui,sans-serif; caret-color:var(--accent); }
#w-chat .chat-input::placeholder { color:var(--muted); }
#w-chat .chat-toolbar { display:flex; align-items:center; gap:8px; }
#w-chat .chat-hint { color:var(--muted); font:10px/1.4 var(--mono); letter-spacing:.4px; }
#w-chat .chat-toolbar .chat-hint { flex:1; min-width:0; }
#w-chat .chat-status { color:var(--muted); font-size:10px; line-height:1.5; overflow-wrap:anywhere; }
#w-chat .chat-btn { flex-shrink:0; min-height:28px; padding:4px 8px; border:1px solid var(--line); border-radius:0; background:transparent; color:var(--ink); font:600 10px/1.4 var(--mono); letter-spacing:.8px; cursor:pointer; }
#w-chat .chat-btn:hover:not(:disabled) { color:var(--accent); border-color:var(--accent); background:rgba(127,127,127,.06); }
#w-chat .chat-btn:active:not(:disabled) { background:var(--accent); color:#071013; }
#w-chat .chat-send { margin-left:auto; color:var(--accent); border-color:var(--accent); }
#w-chat .chat-stop, #w-chat .chat-btn[data-armed="true"] { color:#e88b8b; border-color:#e88b8b; }
#w-chat .chat-remove { min-height:20px; padding:0 4px; border:0; font-size:14px; }
#w-chat .chat-hud :disabled { opacity:.4; cursor:not-allowed; }
#w-chat .chat-hud :focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
#w-chat .chat-input:focus { border-color:var(--accent); box-shadow:0 0 8px color-mix(in srgb,var(--accent) 12%,transparent); }
#w-chat .chat-input:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
#w-chat .chat-typing { display:inline-flex; align-items:center; gap:4px; margin-right:12px; vertical-align:middle; }
#w-chat .chat-typing i { width:4px; height:4px; background:var(--accent); animation:chat-pulse 1.2s ease-in-out infinite; }
#w-chat .chat-typing i:nth-child(2) { animation-delay:.16s; }
#w-chat .chat-typing i:nth-child(3) { animation-delay:.32s; }
#w-chat .chat-hud [hidden] { display:none !important; }
@keyframes chat-pulse { 0%,60%,100% { opacity:.25; } 30% { opacity:1; } }
@media (max-width:1100px) { #w-chat .chat-toolbar .chat-hint { display:none; } #w-chat .chat-header, #w-chat .chat-composer, #w-chat .chat-log { padding:8px; } }
@media (prefers-reduced-motion:reduce) { #w-chat .chat-typing i { animation:none; } }
`;
}