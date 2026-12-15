// V8.1 §6.3: one cohesive news briefing, with honest refresh states.
//
// 8.0 opened three windows (video placeholder, a "market data / not connected"
// chart, and headlines) and left the user to compose them. A19 asks for one
// automatic briefing; A20 asks that a dead provider says so and keeps the last
// good data marked stale, not that rows silently stay fresh.
//
// The feed is the server's `/api/news` normalizer. This module never
// invents a headline, a market number, or a live video state.

import { request } from './api.js';

const STYLE_ID = 'jr-news-style';
const CSS = `
.jr-news { display: flex; flex-direction: column; gap: 8px; height: 100%; min-height: 0; }
.jr-news-bar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.jr-news-status { flex: 1; font: 11px/1.5 var(--mono); color: var(--muted); min-height: 16px; }
.jr-news-status[data-state='loading'] { color: var(--accent); }
.jr-news-status[data-state='error'] { color: #ffb2bd; }
.jr-news-status[data-state='stale'] { color: #f1cc86; }
.jr-news-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 2px; overflow: auto; flex: 1; }
.jr-news-list li { display: grid; grid-template-columns: 1fr auto; gap: 2px 10px; padding: 9px 4px; border-bottom: 1px solid #223a4c; }
.jr-news-list a { color: var(--ink); text-decoration: none; font: 13px/1.4 'Poppins','Segoe UI',sans-serif; overflow-wrap: anywhere; }
.jr-news-list a:hover { color: var(--accent); }
.jr-news-source { font: 9px var(--mono); color: #8fb0c6; text-transform: uppercase; align-self: start; }
.jr-news-time { font: 9px var(--mono); color: #6d8ea6; grid-column: 1 / -1; }
.jr-news-empty { padding: 18px 4px; color: var(--muted); font: 12px/1.5 'Poppins',sans-serif; }
.jr-news-busy i { display: inline-block; width: 8px; height: 8px; border: 1px solid var(--accent); border-top-color: transparent; border-radius: 50%; animation: jr-news-spin .8s linear infinite; vertical-align: -1px; margin-right: 6px; }
@keyframes jr-news-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .jr-news-busy i { animation: none; } }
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

function normalise(items) {
  const seen = new Set();
  const rows = [];
  for (const item of Array.isArray(items) ? items : []) {
    const title = String(item.title || '').trim();
    const link = String(item.link || item.url || '').trim();
    if (!title) continue;
    const key = (link || title).toLowerCase().replace(/[?#].*$/, '');
    if (seen.has(key)) continue;
    seen.add(key);
    const source = String(item.source || item.feed || (link ? new URL(link, location.href).hostname.replace(/^www\./, '') : 'UNKNOWN')).toUpperCase();
    rows.push({ title, link, source, time: item.date || item.published || item.time || '' });
  }
  return rows.slice(0, 30);
}

export function openNews() {
  style();
  const existing = document.getElementById('w-news');
  if (existing) {
    // One briefing: a second open focuses and refreshes the same window, never a
    // second copy (A19/A20 "no duplicate windows").
    existing.style.zIndex = String(Number(existing.style.zIndex || 1) + 1);
    existing.querySelector('[data-news-refresh]')?.click();
    return existing;
  }
  const box = window.windowBox?.('news', 'News briefing', window.rect?.(3, 8, 60, 80) || { left: '3%', top: '8%', width: '60%', height: '80%' }, '', 'LIVE RSS / SOURCE BADGES');
  if (!box) return null;
  const body = box.querySelector('.winbody');
  body.replaceChildren();
  const root = el('div', 'jr-news');
  const bar = el('div', 'jr-news-bar');
  const status = el('div', 'jr-news-status');
  status.setAttribute('role', 'status');
  status.dataset.state = 'idle';
  status.textContent = 'No briefing loaded yet.';
  const refresh = el('button', 'techbtn', 'Refresh');
  refresh.type = 'button';
  refresh.dataset.newsRefresh = '';
  bar.append(status, refresh);
  const list = el('ul', 'jr-news-list');
  root.append(bar, list);
  body.append(root);

  let rows = [];
  let lastSuccess = 0;
  let loading = false;

  const setStatus = (text, stateName, busy = false) => {
    status.textContent = text;
    status.dataset.state = stateName;
    status.classList.toggle('jr-news-busy', busy);
    refresh.setAttribute('aria-busy', String(busy));
    refresh.disabled = busy;
  };

  const draw = (stale = false) => {
    list.replaceChildren();
    if (!rows.length) {
      list.append(el('li', 'jr-news-empty', stale ? 'The feed failed and no earlier briefing is available.' : 'No stories in the feed right now.'));
      return;
    }
    for (const row of rows) {
      const item = document.createElement('li');
      const link = document.createElement('a');
      if (row.link && /^https?:\/\//i.test(row.link)) { link.href = row.link; link.target = '_blank'; link.rel = 'noopener noreferrer'; }
      link.textContent = row.title;
      const source = el('span', 'jr-news-source', row.source);
      const time = el('span', 'jr-news-time', row.time || (lastSuccess ? `retrieved ${new Date(lastSuccess).toLocaleTimeString()}` : ''));
      item.append(link, source, time);
      list.append(item);
    }
  };

  const load = async () => {
    if (loading) return;
    loading = true;
    setStatus(rows.length ? 'Refreshing…' : 'Loading headlines…', 'loading', true);
    try {
      // The backend's feed proxy is `/v1/feeds/news` (feeds_api), behind the same
      // access token as every other call. `/api/news` was 8.0's dev-server path and
      // never existed in the shipped app, which is why B-01 saw no live headlines.
      const data = await request('/v1/feeds/news?limit=12', {
        signal: AbortSignal.timeout(12000), cache: 'no-store',
      });
      const fresh = normalise(data.items || data.stories || []);
      if (!fresh.length) throw new Error('the feed returned no usable items');
      rows = fresh;
      lastSuccess = Date.now();
      draw(false);
      setStatus(`${rows.length} stories · retrieved ${new Date(lastSuccess).toLocaleTimeString()}`, 'ready');
    } catch (error) {
      // Keep the last good rows and label them stale: a failed refresh must not
      // look like an empty world (A20).
      draw(Boolean(rows.length));
      setStatus(rows.length
        ? `Feed unavailable (${String(error?.message || error)}) · showing the last good briefing`
        : `Feed unavailable: ${String(error?.message || error)}`, rows.length ? 'stale' : 'error');
    } finally {
      loading = false;
      setStatus(status.textContent, status.dataset.state, false);
    }
  };

  refresh.onclick = load;
  draw(false);
  load();
  return box;
}
