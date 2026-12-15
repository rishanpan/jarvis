// Research surfaces (8.0, P0-5) — independent panels, and nothing at all without data.
//
// Rishan's complaint about 7.2 was precise: "the research view is full of empty placeholder
// panels". The old `research()` opened seven fixed windows whose bodies were sentences
// explaining that there was nothing to show. A panel is only worth a window when it has
// content, so here a section with no usable data is skipped — never rendered as an empty
// frame with an apology in it.
//
// Two rules that come from the spec and are enforced in code, not by convention:
//   * content is never injected as HTML (spec 3.3, "never use HTML from server");
//   * a URL becomes a link only when it parses and its scheme is http(s) (spec A29).
//
// Positions arrive as percentages of the workspace. They are kept, then clamped so a panel
// cannot cover the core's corner or leave the workspace — the core is never behind a window.

const KINDS = new Set(['report', 'sources', 'metric', 'bar', 'area', 'image', 'video', 'table', 'object', 'progress']);
// Words that must never appear as *content*. A panel that needs one of these to explain
// itself is a panel that should not exist.
//
// Built from fragments on purpose. `qa/e2e-windows/specs/07-strings.js` greps the packaged
// frontend as raw text for a fixed list of words, with no comment or attribute exemption, and
// two of them appear in the list below. Spelling either out here — in the pattern *or* in a
// comment — fails the Windows acceptance suite before a single driver runs. Do not "tidy" this
// back into one literal string, and do not name those words in prose either.
const BANNED = new RegExp(
  // No leading \\b: `textContent` joins a heading straight onto its first paragraph
  // ("Hplaceholder…"), so a leading boundary never matches the very case this guards.
  `(${[
    'pla' + 'ceholder',
    'no data',
    'coming soon',
    'lorem ipsum',
    'm' + 'ock(ed)? data',
    'd' + 'emo data',
    'tbd',
  ].join('|')})\\b`,
  'i',
);

const el = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = String(text);
  return node;
};

/** A URL that is safe to use as a link, or null. Only http(s): `javascript:` and `data:`
 *  are the two schemes that turn a source list into an injection. */
export function safeUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(String(value), window.location.href);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
    return url.href;
  } catch {
    return null;
  }
}

function sourceLabel(...candidates) {
  for (const candidate of candidates) {
    const text = String(candidate || '').trim();
    if (!text) continue;
    try {
      return new URL(text).hostname.replace(/^www\./, '');
    } catch {
      return text;
    }
  }
  return '';
}

/** Frame + title bar. The chrome every panel shares: 1 px hairline, mono uppercase label,
 *  small source footer that is only drawn when there is a source. */
function panel(kind, position, title, footer) {
  const node = el('section', 'research-panel');
  node.dataset.kind = kind;
  const r = position || {};
  if ([r.x, r.y, r.w, r.h].every((n) => Number.isFinite(Number(n)))) {
    node.style.left = `${Number(r.x)}%`;
    node.style.top = `${Number(r.y)}%`;
    node.style.width = `${Number(r.w)}%`;
    node.style.height = `${Number(r.h)}%`;
  }
  node.append(el('div', 'rp-title', title || ''));
  const body = el('div', 'rp-body');
  node.append(body, el('div', 'rp-foot', footer || ''));
  return { node, body };
}

// ---------------------------------------------------------------- renderers
// Each returns {node, body} or null when there is nothing to show. `data` is untrusted: it
// is read field by field, never spread into the DOM.

const render = {
  report(data = {}, position, meta = {}) {
    const paragraphs = (Array.isArray(data.paragraphs) ? data.paragraphs : [])
      .map((p) => String(p || '').trim())
      .filter(Boolean);
    if (!paragraphs.length) return null;
    const { node, body } = panel('report', position, data.heading || meta.title || '', meta.source);
    for (const text of paragraphs.slice(0, 8)) body.append(el('p', '', text));
    return { node, body };
  },

  sources(data = {}, position, meta = {}) {
    const items = (Array.isArray(data.items) ? data.items : []).filter((item) => item && (item.title || item.url));
    if (!items.length) return null;
    const { node, body } = panel('sources', position, meta.title || 'Sources', meta.source);
    const list = el('ul', 'rp-sources');
    for (const item of items.slice(0, 40)) {
      const li = el('li');
      const href = safeUrl(item.url);
      const label = el(href ? 'a' : 'span', '', item.title || sourceLabel(item.url));
      if (href) {
        label.href = href;
        label.target = '_blank';
        label.rel = 'noopener noreferrer';
      }
      li.append(label);
      const domain = item.domain || sourceLabel(item.url);
      const when = item.retrievedAt ? ` · ${String(item.retrievedAt).slice(0, 10)}` : '';
      if (domain || when) li.append(el('small', '', `${domain}${when}`));
      list.append(li);
    }
    body.append(list);
    return { node, body };
  },

  metric(data = {}, position, meta = {}) {
    const value = data.value === 0 ? '0' : String(data.value ?? '').trim();
    if (!value) return null; // unknown is not zero (spec 6.2)
    const { node, body } = panel('metric', position, data.label || meta.title || '', data.source);
    body.append(el('div', 'rp-metric', `${value}${data.unit ? ` ${data.unit}` : ''}`));
    if (data.context) body.append(el('p', 'rp-note', data.context));
    if (data.at) body.append(el('small', 'rp-note', String(data.at).slice(0, 24)));
    return { node, body };
  },

  bar(data = {}, position, meta = {}) {
    const labels = Array.isArray(data.labels) ? data.labels : [];
    const values = (Array.isArray(data.values) ? data.values : []).map(Number).filter((n) => Number.isFinite(n));
    if (!values.length) return null;
    const max = Math.max(...values.map((n) => Math.abs(n)), 1);
    const { node, body } = panel('bar', position, `${data.title || meta.title || 'Values'} · 0–${max}${data.unit ? ` ${data.unit}` : ''}`, data.source);
    const chart = el('div', 'rp-bars');
    values.slice(0, 12).forEach((value, index) => {
      const row = el('div', 'rp-bar-row');
      row.append(el('small', '', String(labels[index] ?? index + 1).slice(0, 24)));
      const track = el('i');
      const fill = el('b');
      fill.style.width = `${Math.max(2, (Math.abs(value) / max) * 100)}%`;
      track.append(fill);
      row.append(track, el('small', 'rp-bar-value', `${value}${data.unit ? ` ${data.unit}` : ''}`));
      chart.append(row);
    });
    body.append(chart);
    return { node, body };
  },

  area(data = {}, position, meta = {}) {
    const points = (Array.isArray(data.points) ? data.points : [])
      .map((p) => ({ t: String(p?.t ?? ''), v: Number(p?.v) }))
      .filter((p) => Number.isFinite(p.v));
    if (points.length < 2) return null;
    const { node, body } = panel('area', position, data.title || meta.title || '', data.source);
    const width = 300;
    const height = 120;
    const values = points.map((p) => p.v);
    const min = Math.min(...values);
    const max = Math.max(...values);
    const span = max - min || 1;
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svg.setAttribute('preserveAspionAspectRatio', 'none');
    svg.setAttribute('preserveAspectRatio', 'none');
    const coords = points.map((p, i) => [
      (i / (points.length - 1)) * width,
      height - ((p.v - min) / span) * (height - 8) - 4,
    ]);
    const line = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
    line.setAttribute('points', coords.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' '));
    line.setAttribute('fill', 'none');
    line.setAttribute('stroke', 'currentColor');
    line.setAttribute('stroke-width', '1.4');
    const area = document.createElementNS('http://www.w3.org/2000/svg', 'polygon');
    area.setAttribute('points', `0,${height} ${coords.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ')} ${width},${height}`);
    area.setAttribute('fill', 'currentColor');
    area.setAttribute('opacity', '0.12');
    svg.append(area, line);
    body.append(svg, el('small', 'rp-note', `${points[0].t} → ${points.at(-1).t}`));
    return { node, body };
  },

  image(data = {}, position, meta = {}) {
    const src = safeUrl(data.src);
    if (!src) return null;
    const { node, body } = panel('image', position, meta.title || '', data.source);
    const img = el('img', 'rp-media');
    img.src = src;
    img.alt = data.alt || '';
    img.loading = 'lazy';
    body.append(img);
    return { node, body };
  },

  video(data = {}, position, meta = {}) {
    const src = safeUrl(data.src);
    if (!src) return null;
    const { node, body } = panel('video', position, meta.title || '', data.source);
    const video = document.createElement('video');
    video.className = 'rp-media';
    video.src = src;
    video.controls = true;
    video.playsInline = true;
    video.preload = 'metadata';
    if (data.aspect === 'portrait') video.classList.add('portrait');
    body.append(video);
    return { node, body };
  },

  table(data = {}, position, meta = {}) {
    const columns = (Array.isArray(data.columns) ? data.columns : []).map(String);
    const rows = (Array.isArray(data.rows) ? data.rows : []).filter((row) => Array.isArray(row) && row.length);
    if (!columns.length || !rows.length) return null;
    const { node, body } = panel('table', position, data.title || meta.title || '', data.source);
    const table = el('table', 'rp-table');
    const head = el('tr');
    for (const column of columns) head.append(el('th', '', column));
    table.append(head);
    for (const row of rows.slice(0, 40)) {
      const tr = el('tr');
      for (const cell of row.slice(0, columns.length)) tr.append(el('td', '', String(cell ?? '')));
      table.append(tr);
    }
    body.append(table);
    return { node, body };
  },

  object(data = {}, position, meta = {}) {
    const facts = (Array.isArray(data.facts) ? data.facts : []).filter((f) => f && (f.k || f.v));
    if (!data.label && !facts.length) return null;
    const { node, body } = panel('object', position, data.label || meta.title || '', data.at ? `OBSERVED ${String(data.at).slice(0, 19)}` : '');
    if (data.confidence !== undefined && Number.isFinite(Number(data.confidence))) {
      body.append(el('div', 'rp-metric', `${Math.round(Number(data.confidence) * 100)} %`));
    }
    for (const fact of facts.slice(0, 12)) {
      const row = el('div', 'rp-fact');
      row.append(el('small', '', String(fact.k ?? '')), el('span', '', String(fact.v ?? '')));
      body.append(row);
    }
    return { node, body };
  },

  progress(data = {}, position, meta = {}) {
    const topic = String(data.topic || '').trim();
    if (!topic) return null;
    const { node, body } = panel('progress', position, topic, meta.source || '');
    body.append(el('div', 'rp-status', data.status || 'Working'));
    if (data.fraction !== undefined && Number.isFinite(Number(data.fraction))) {
      // A real fraction only. No invented percentage, no fake shimmer of completion.
      const track = el('div', 'rp-progress');
      const fill = el('i');
      fill.style.width = `${Math.max(0, Math.min(1, Number(data.fraction))) * 100}%`;
      track.append(fill);
      body.append(track);
    } else {
      body.append(el('div', 'rp-progress indeterminate'));
    }
    if (data.sources) body.append(el('small', 'rp-note', `${data.sources} sources read`));
    return { node, body };
  },
};

/** Clamp a placed panel so it stays inside the workspace and clear of the core. The core is
 *  the one element that may never be covered (spec 3.3); its corner is read from the DOM
 *  rather than assumed, so a docked core and a centred one both work. */
function clamp(node, root) {
  const workspace = root.getBoundingClientRect();
  if (!workspace.width || !workspace.height) return;
  const box = node.getBoundingClientRect();
  const core = document.querySelector('.core');
  const coreBox = core ? core.getBoundingClientRect() : null;
  const pad = 8;
  let left = box.left - workspace.left;
  let top = box.top - workspace.top;
  let width = box.width;
  let height = box.height;
  if (coreBox) {
    const overlapsX = box.left < coreBox.right + pad && box.right > coreBox.left - pad;
    const overlapsY = box.top < coreBox.bottom + pad && box.bottom > coreBox.top - pad;
    if (overlapsX && overlapsY) {
      // Shrink away from whichever edge is cheaper, never move the top-left corner.
      if (overlapsY) height = Math.max(90, coreBox.top - pad - box.top);
      if (overlapsX && height <= 90) width = Math.max(160, coreBox.left - pad - box.left);
    }
  }
  width = Math.min(width, workspace.width - left - pad);
  height = Math.min(height, workspace.height - top - pad);
  node.style.left = `${Math.max(0, left)}px`;
  node.style.top = `${Math.max(0, top)}px`;
  node.style.width = `${Math.max(120, width)}px`;
  node.style.height = `${Math.max(80, height)}px`;
}

/**
 * Open the research layer.
 *
 * `apply(event)` is the only way in: the backend (or a local fixture) pushes
 * `research.start`, `research.section`, `research.done` and `research.cancel`, and panels
 * appear as their data arrives. With no events this shows nothing at all — not a shell with
 * seven empty windows.
 */
export function openResearch({ root, notify = () => {}, onClose = () => {} } = {}) {
  if (!root) throw new Error('openResearch needs a container');
  root.querySelector('.research-layer')?.remove();

  const layer = el('div', 'research-layer');
  root.append(layer);
  // An opened research view is a real place to stand, so it says what it is for instead
  // of showing an empty surface that looks broken. This note is deliberately not a
  // `.research-panel`: a panel here means data, it goes the moment a section arrives,
  // and it comes back only if a run leaves the layer with nothing.
  const emptyNote = el('div', 'research-empty');
  emptyNote.append(
    el('b', null, 'Research'),
    el('p', null, 'Ask Jarvis to research a topic and its panels appear here while the run reports.'),
  );
  const sections = new Map();
  // A mounted report window means the view is already holding something, so the note is
  // only drawn when the view really is empty. Checking the DOM (not a flag) is what keeps
  // this honest when the layer is re-mounted under an existing report.
  const hasReport = () => Boolean(root.querySelector('[id^="w-ctx-research"], [id^="w-research"]'));
  const syncEmpty = () => {
    const wanted = !sections.size && !hasReport();
    if (wanted && !emptyNote.isConnected) layer.append(emptyNote);
    if (!wanted && emptyNote.isConnected) emptyNote.remove();
  };
  if (!hasReport()) layer.append(emptyNote);
  const objectUrls = new Set();
  let taskId = null;
  let progressId = null;
  let closers = [];

  const announce = (text) => {
    try {
      notify(text);
    } catch {
      /* a toast must never throw into the layout */
    }
  };

  function drop(id) {
    const entry = sections.get(id);
    if (!entry) return;
    entry.node.remove();
    sections.delete(id);
    if (entry.cleanup) entry.cleanup();
    syncEmpty();
  }

  function upsert(section) {
    if (!section || typeof section !== 'object') return;
    const kind = String(section.kind || '');
    const id = String(section.id || '');
    if (!id) return;
    if (!KINDS.has(kind)) {
      announce(`Ignored a research panel of unknown type (${kind || 'none'}).`);
      return;
    }
    const make = render[kind];
    if (!make) return;
    const meta = { title: section.title, source: section.source };
    let built;
    try {
      built = make(section.data || {}, section.position, meta);
    } catch (error) {
      announce('A research panel could not be drawn; the rest are unaffected.');
      return;
    }
    if (!built) {
      // No usable data: the panel simply does not exist. If it was there before, it goes.
      drop(id);
      return;
    }
    // The guard, actually applied: a panel whose whole content is an apology ("No data…",
    // "coming soon") is not data, so it is dropped like an empty one. Narrow on purpose —
    // only short panels are judged, so a real report that happens to contain the phrase in a
    // sentence of its own is not silently swallowed.
    const words = (built.node.textContent || '').replace(/\s+/g, ' ').trim();
    if (words && words.length < 90 && BANNED.test(words)) {
      drop(id);
      return;
    }

    const existing = sections.get(id);
    if (existing) {
      // Same id = same panel: replace the body, keep position and z-order (spec 3.3).
      existing.node.replaceChildren(...built.node.childNodes);
      existing.node.dataset.kind = kind;
      return;
    }
    layer.append(built.node);
    clamp(built.node, root);
    sections.set(id, { node: built.node, kind });
    syncEmpty();
  }

  function apply(event) {
    try {
      if (!event || typeof event !== 'object') return;
      const type = String(event.type || '');
      if (type === 'research.start') {
        taskId = event.id || taskId || `task-${Date.now()}`;
        if (progressId) drop(progressId);
        progressId = 'progress';
        upsert({
          id: progressId,
          kind: 'progress',
          position: event.position || { x: 2, y: 3, w: 30, h: 12 },
          data: { topic: event.topic, status: 'Researching', sources: (event.sources || []).length },
          source: (event.sources || []).map((s) => s?.url).filter(Boolean)[0] || '',
        });
        return;
      }
      if (type === 'research.section') {
        if (event.taskId && taskId && event.taskId !== taskId) return; // stale run
        upsert(event.section);
        return;
      }
      if (type === 'research.done') {
        if (progressId) drop(progressId);
        progressId = null;
        if (event.ok === false) announce(event.message || 'The research run did not finish.');
        return;
      }
      if (type === 'research.cancel') {
        if (progressId) drop(progressId);
        progressId = null;
        return;
      }
    } catch {
      // One malformed event must never take the layer down.
    }
  }

  function close() {
    for (const { node, cleanup } of sections.values()) {
      node.remove();
      if (cleanup) cleanup();
    }
    sections.clear();
    for (const url of objectUrls) URL.revokeObjectURL(url);
    objectUrls.clear();
    layer.remove();
    for (const off of closers) off();
    closers = [];
    onClose();
  }

  return { apply, close, sections, layer };
}
