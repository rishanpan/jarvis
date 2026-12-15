// Server tab (I-02, UI half). Owner-only admin surface on top of /v1/admin/*.
//
// Wired against backend/ADMIN-API.md (commit e548c90), so the field names here are
// the ones the server really sends — every sample in that document is a live
// response, not a sketch. Nothing is invented: a panel with no data shows the HTTP
// status and the server's own sentence.

import * as api from './api.js';

const TABS = [
  ['usage', 'Usage & spend'],
  ['health', 'Health'],
  ['logs', 'Logs'],
  ['prompt', 'System prompt'],
  ['memories', 'Memories'],
  ['audit', 'Changes'],
];

// Defence in depth: the server redacts, and so do we before anything reaches the DOM.
function redact(text) {
  return String(text ?? '')
    .replace(/\b(sk-[A-Za-z0-9_-]{8,}|tvly-[A-Za-z0-9_-]{8,})/g, '[redacted key]')
    .replace(/(Bearer\s+)[A-Za-z0-9._-]{10,}/gi, '$1[redacted]')
    .replace(/(ticket|access_token|device_token|token)=[^&\s]+/gi, '$1=[redacted]');
}

/** The sentence the server wants shown, never a guess at one. */
function readable(error) {
  const body = error?.body;
  const detail = body?.detail;
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail.message === 'string') return detail.message;
  if (typeof body?.message === 'string') return body.message;
  if (typeof error?.message === 'string' && !/^HTTP \d+$/.test(error.message)) return error.message;
  return error?.status ? `HTTP ${error.status}` : 'no answer';
}

const money = (value) => (typeof value === 'number'
  ? new Intl.NumberFormat('en-GB', { style: 'currency', currency: 'USD', maximumFractionDigits: value < 1 ? 4 : 2 }).format(value)
  : '—');
const num = (value, unit = '') => (typeof value === 'number' ? `${value.toLocaleString('en-GB')}${unit}` : '—');
const when = (seconds) => (typeof seconds === 'number' ? new Date(seconds * 1000).toLocaleString('en-GB') : '—');

const get = (path) => api.request(path);

export function openServer({ notify = () => {} } = {}) {
  const existing = document.querySelector('#jr-server');
  if (existing) {
    existing.hidden = false;
    return existing;
  }

  const panel = document.createElement('div');
  panel.id = 'jr-server';
  panel.innerHTML = `
    <div class="jrs-shell">
      <header class="jrs-head">
        <div><b>Server</b><span class="jrs-sub" data-who>owner view</span></div>
        <nav class="jrs-tabs" role="tablist">
          ${TABS.map(([id, label], i) => `<button type="button" role="tab" data-tab="${id}" aria-selected="${i === 0}">${label}</button>`).join('')}
        </nav>
        <button type="button" class="techbtn" data-close>Close</button>
      </header>
      <div class="jrs-body" data-body><p class="jrs-loading">Checking access…</p></div>
      <footer class="jrs-foot"><span data-note>Read-only until you save something.</span></footer>
    </div>`;
  document.body.append(panel);

  const body = panel.querySelector('[data-body]');
  const note = panel.querySelector('[data-note]');
  let tab = 'usage';

  const close = () => {
    panel.hidden = true;
  };
  panel.querySelector('[data-close]').onclick = close;
  panel.querySelectorAll('[data-tab]').forEach((button) => {
    button.onclick = () => {
      tab = button.dataset.tab;
      panel.querySelectorAll('[data-tab]').forEach((b) => b.setAttribute('aria-selected', String(b === button)));
      render();
    };
  });

  /** 403 means this is not the owner's device: hide the tab, do not pretend. */
  async function gate() {
    try {
      const me = await get('/v1/admin/me');
      panel.querySelector('[data-who]').textContent = me?.label || me?.device_id || 'owner view';
      return true;
    } catch (error) {
      if (error?.status === 403) {
        document.querySelector('[data-act="server"]')?.remove();
        document.querySelector('#jr-set-server')?.closest('.jr-row')?.remove();
        panel.remove();
        notify('The Server tab belongs to Rishan’s device.');
        return false;
      }
      body.innerHTML = `<div class="jrs-empty"><b>Owner check did not answer</b><p>${redact(readable(error))}</p></div>`;
      return false;
    }
  }

  function unavailable(what, error) {
    const code = error?.body?.detail?.code;
    if (code === 'not_configured') {
      // 503 with a human sentence (logs without journal access, Drive without a key):
      // it is a configuration note, not a failure.
      return `<div class="jrs-empty jrs-note-only"><b>${what} is not configured</b><p>${redact(readable(error))}</p></div>`;
    }
    return `<div class="jrs-empty"><b>${what} is not available on this server</b>
      <p>${error?.status ? `HTTP ${error.status}. ` : ''}${redact(readable(error))}</p></div>`;
  }

  async function renderUsage() {
    body.innerHTML = '<p class="jrs-loading">Reading usage…</p>';
    const [usage, key] = await Promise.allSettled([get('/v1/admin/usage'), get('/v1/admin/usage/openrouter')]);
    const parts = [];
    if (usage.status === 'fulfilled') {
      const u = usage.value || {};
      const today = u.today || {};
      const month = u.month || {};
      const days = Array.isArray(u.by_day) ? u.by_day : [];
      const peak = Math.max(...days.map((d) => d.usd || 0), 0.0001);
      parts.push(`<section class="jrs-card"><h4>Spend</h4>
        <div class="jrs-metrics">
          <div><span>Today</span><b>${money(today.usd)}</b><em>${num(today.calls)} calls</em></div>
          <div><span>This month</span><b>${money(month.usd)}</b><em>${num(month.calls)} calls</em></div>
          <div><span>Budget</span><b>${money(u.budget_usd)}</b><em>${money(u.remaining_usd)} left</em></div>
          <div><span>Tokens</span><b>${num((today.input_tokens || 0) + (today.output_tokens || 0))}</b><em>today</em></div>
        </div>
        ${days.length ? `<div class="jrs-bars">${days.map((d) => {
    const height = Math.max(2, Math.round(((d.usd || 0) / peak) * 56));
    return `<i style="height:${height}px" title="${redact(d.date)} · ${money(d.usd)} · ${num(d.calls)} calls"></i>`;
  }).join('')}</div><p class="jrs-none">Last ${days.length} days, oldest first.</p>` : ''}
      </section>`);
      if (Array.isArray(u.top_tools) && u.top_tools.length) {
        parts.push(`<section class="jrs-card"><h4>Top tools</h4><ul class="jrs-list">${u.top_tools.map((t) => `
          <li data-state="${t.ok === t.calls ? 'ok' : 'warn'}"><i></i>${redact(t.name)}
          <span>${num(t.calls)} calls · ${num(t.avg_ms, ' ms')} avg</span></li>`).join('')}</ul></section>`);
      }
      if (Array.isArray(u.by_kind) && u.by_kind.length) {
        parts.push(`<section class="jrs-card"><h4>By kind</h4><ul class="jrs-list">${u.by_kind.map((k) => `
          <li><i></i>${redact(k.kind)}<span>${num(k.calls)} calls · ${money(k.usd)}</span></li>`).join('')}</ul></section>`);
      }
    } else {
      parts.push(unavailable('Usage', usage.reason));
    }

    if (key.status === 'fulfilled' && key.value?.configured !== false) {
      const o = key.value || {};
      parts.push(`<section class="jrs-card"><h4>OpenRouter key${o.label ? ` · ${redact(o.label)}` : ''}</h4>
        <div class="jrs-metrics">
          <div><span>Credit left</span><b>${money(o.limit_remaining)}</b><em>of ${money(o.limit)}</em></div>
          <div><span>Used</span><b>${money(o.usage)}</b><em>month ${money(o.usage_monthly)}</em></div>
          <div><span>Today</span><b>${money(o.usage_daily)}</b></div>
          <div><span>Free tier</span><b>${o.is_free_tier ? 'yes' : 'no'}</b></div>
        </div>
        <p class="jrs-none">Fetched on the server; the key never reaches this window.</p>
      </section>`);
    } else if (key.status === 'rejected') {
      parts.push(unavailable('OpenRouter credit', key.reason));
    }
    body.innerHTML = parts.join('');
  }

  async function renderHealth() {
    body.innerHTML = '<p class="jrs-loading">Reading health…</p>';
    try {
      const h = await get('/v1/admin/health');
      const services = Array.isArray(h.services) ? h.services : [];
      const certs = Array.isArray(h.certs) ? h.certs : [];
      const probes = [h.searxng, h.tavily].filter(Boolean);
      body.innerHTML = `
        <section class="jrs-card"><h4>Host${h.host ? ` · ${redact(h.host)}` : ''}</h4>
          <div class="jrs-metrics">
            <div><span>CPU</span><b>${num(h.cpu?.used_pct, ' %')}</b><em>${num(h.cpu?.count)} cores</em></div>
            <div><span>Memory</span><b>${num(h.memory?.used_pct, ' %')}</b><em>${num(h.memory?.available_mb, ' MB')} free</em></div>
            <div><span>Disk</span><b>${num(h.disk?.root?.used_pct, ' %')}</b><em>${num(h.disk?.root?.free_gb, ' GB')} free</em></div>
            <div><span>Load</span><b>${Array.isArray(h.load) ? h.load.map((n) => Number(n).toFixed(2)).join(' · ') : '—'}</b></div>
            <div><span>Uptime</span><b>${typeof h.uptime_s === 'number' ? `${Math.round(h.uptime_s / 3600)} h` : '—'}</b></div>
          </div>
        </section>
        <section class="jrs-card"><h4>Services</h4>
          <ul class="jrs-list">${services.map((s) => `
            <li data-state="${s.active ? 'ok' : 'warn'}"><i></i>${redact(s.unit)}
              <span>${redact(s.state || (s.active ? 'active' : 'inactive'))}${s.n_restarts ? ` · ${s.n_restarts} restarts` : ''}</span></li>`).join('') || '<li>No service data.</li>'}</ul>
        </section>
        <section class="jrs-card"><h4>Reachability</h4>
          <ul class="jrs-list">${probes.map((p) => `
            <li data-state="${p.ok ? 'ok' : 'warn'}"><i></i>${p.url ? redact(p.url) : (p.configured === false ? 'tavily (no key)' : 'tavily')}
              <span>${p.ok ? 'reachable' : 'unreachable'}${p.http ? ` · HTTP ${p.http}` : ''}${p.ms != null ? ` · ${p.ms} ms` : ''}</span></li>`).join('') || '<li>No probes.</li>'}</ul>
          <p class="jrs-none">Tavily answers 401 to a keyless probe; it is still reachable.</p>
        </section>
        <section class="jrs-card"><h4>Certificates</h4>
          <ul class="jrs-list">${certs.map((c) => `
            <li data-state="${(c.days_left ?? 0) > 14 ? 'ok' : 'warn'}"><i></i>${redact(c.host)}
              <span>${c.days_left != null ? `${c.days_left} days left` : 'unknown'} · ${redact(c.issuer || '')}</span></li>`).join('') || '<li>No certificate data.</li>'}</ul>
        </section>`;
    } catch (error) {
      body.innerHTML = unavailable('Health', error);
    }
  }

  async function renderLogs() {
    body.innerHTML = `
      <div class="jrs-logs">
        <div class="jrs-row"><label>Unit
          <select data-unit><option value="jarvis-v6">jarvis-v6</option><option value="caddy">caddy</option><option value="searxng">searxng</option></select></label>
          <label>Lines <input data-lines type="number" min="20" max="500" value="200"></label>
          <button class="techbtn" type="button" data-reload>Reload</button>
        </div>
        <pre data-log class="jrs-log">Loading…</pre>
      </div>`;
    const unit = body.querySelector('[data-unit]');
    const lines = body.querySelector('[data-lines]');
    const pre = body.querySelector('[data-log]');
    const load = async () => {
      pre.textContent = 'Loading…';
      try {
        const result = await get(`/v1/admin/logs?unit=${encodeURIComponent(unit.value)}&lines=${encodeURIComponent(lines.value)}`);
        pre.textContent = redact(result?.text || '(empty)');
        pre.scrollTop = pre.scrollHeight;
        note.textContent = `${result?.lines || 0} lines from ${result?.unit || unit.value}${result?.redacted ? ' · redacted by the server' : ''}`;
      } catch (error) {
        pre.textContent = `${readable(error)}`;
        note.textContent = 'The server refused this log; nothing else to show.';
      }
    };
    body.querySelector('[data-reload]').onclick = load;
    unit.onchange = load;
    await load();
  }

  async function renderPrompt() {
    body.innerHTML = '<p class="jrs-loading">Reading the system prompt…</p>';
    try {
      const data = await get('/v1/admin/persona');
      const versions = Array.isArray(data.versions) ? data.versions : [];
      const custom = Boolean(data.custom);
      body.innerHTML = `
        <section class="jrs-card jrs-prompt">
          <h4>System prompt <span class="jrs-sub" data-count>${custom ? `${num(data.chars)} / ${num(data.max_chars)} chars` : 'shipped prompt in use'}</span></h4>
          ${custom ? '' : '<p class="jrs-none">No custom prompt has been saved, so Jarvis is using the prompt shipped with the server. Saving below replaces it.</p>'}
          <textarea data-text spellcheck="false" placeholder="${custom ? '' : 'The shipped prompt is in use. Type here to override it.'}">${redact(data.text || '')}</textarea>
          <div class="jrs-row">
            <button class="techbtn" type="button" data-save>Save</button>
            <input data-note-input type="text" placeholder="note (optional)" maxlength="120">
            <label>Versions <select data-version><option value="">choose…</option>${versions.map((v) => `<option value="${v.id}">#${v.id} · ${redact(v.note || v.author || 'saved')} · ${v.chars} chars</option>`).join('')}</select></label>
            <button class="techbtn" type="button" data-revert disabled>Revert</button>
          </div>
          <p class="jrs-none">Empty text or more than ${num(data.max_chars)} characters is rejected by the server. The last 20 versions are kept.</p>
        </section>`;
      const area = body.querySelector('[data-text]');
      const noteInput = body.querySelector('[data-note-input]');
      const revert = body.querySelector('[data-revert]');
      const versionSelect = body.querySelector('[data-version]');
      body.querySelector('[data-save]').onclick = async () => {
        // The server rejects an empty prompt, and "shipped prompt in use" is a valid
        // state, so an empty box means "leave it alone" rather than a 400.
        if (!area.value.trim()) {
          note.textContent = 'Nothing to save: an empty box keeps the shipped prompt. Type an override first.';
          return;
        }
        try {
          const result = await api.request('/v1/admin/persona', {
            method: 'PUT',
            body: { text: area.value, note: noteInput.value || undefined },
          });
          note.textContent = `Saved as version ${result?.version_id} (${num(result?.chars)} chars).`;
          notify('System prompt saved');
          renderPrompt();
        } catch (error) {
          note.textContent = `Save refused: ${readable(error)}`;
        }
      };
      versionSelect.onchange = () => {
        const chosen = versions.find((v) => String(v.id) === versionSelect.value);
        revert.disabled = !chosen;
        if (chosen?.text) area.value = redact(chosen.text);
      };
      revert.onclick = async () => {
        const id = Number(versionSelect.value);
        if (!id) return;
        try {
          const result = await api.request('/v1/admin/persona/revert', { method: 'POST', body: { version_id: id } });
          note.textContent = `Reverted to #${result?.reverted_from} as new version ${result?.version_id}.`;
          renderPrompt();
        } catch (error) {
          note.textContent = `Revert refused: ${readable(error)}`;
        }
      };
    } catch (error) {
      body.innerHTML = unavailable('The system prompt', error);
    }
  }

  async function renderMemories(query = '') {
    body.innerHTML = `<div class="jrs-row"><input data-q type="search" placeholder="Search keys and values" value="${redact(query)}"><button class="techbtn" type="button" data-search>Search</button></div><div data-list><p class="jrs-loading">Reading memories…</p></div>`;
    const list = body.querySelector('[data-list]');
    let items = [];
    try {
      const data = await get(`/v1/admin/memories?query=${encodeURIComponent(query)}`);
      items = Array.isArray(data?.memories) ? data.memories : [];
      list.innerHTML = `${items.length ? items.map((m) => `
        <article class="jrs-memory" data-id="${m.id}">
          <b class="jrs-key">${redact(m.key)}</b>
          <p>${redact(m.value)}</p>
          <div class="jrs-row">
            <span class="jrs-sub">${m.pinned ? 'pinned · ' : ''}confidence ${m.confidence != null ? m.confidence : '—'} · updated ${when(m.updated)}</span>
            <button class="techbtn" type="button" data-pin="${m.id}">${m.pinned ? 'Unpin' : 'Pin'}</button>
            <button class="techbtn" type="button" data-del="${m.id}">Delete</button>
          </div>
        </article>`).join('') : '<p class="jrs-none">No memory matched.</p>'}
        <div class="jrs-row"><input data-new-key placeholder="key, e.g. user.note" maxlength="60"><input data-new-value placeholder="value" maxlength="2000"><button class="techbtn" type="button" data-add>Add</button></div>`;
      list.querySelectorAll('[data-pin]').forEach((b) => {
        b.onclick = async () => {
          const item = items.find((m) => String(m.id) === b.dataset.pin);
          try {
            await api.request(`/v1/admin/memories/${encodeURIComponent(b.dataset.pin)}/pin`, {
              method: 'POST',
              body: { pinned: !item?.pinned },
            });
            renderMemories(query);
          } catch (error) {
            note.textContent = `Pin refused: ${readable(error)}`;
          }
        };
      });
      list.querySelectorAll('[data-del]').forEach((b) => {
        b.onclick = async () => {
          const item = items.find((m) => String(m.id) === b.dataset.del);
          if (!window.confirm(`Delete “${item?.key || b.dataset.del}”?`)) return;
          try {
            await api.request(`/v1/admin/memories/${encodeURIComponent(b.dataset.del)}`, { method: 'DELETE' });
            renderMemories(query);
          } catch (error) {
            note.textContent = `Delete refused: ${readable(error)}`;
          }
        };
      });
      list.querySelector('[data-add]').onclick = async () => {
        const key = list.querySelector('[data-new-key]').value.trim();
        const value = list.querySelector('[data-new-value]').value.trim();
        if (!key || !value) {
          note.textContent = 'A memory needs a key and a value.';
          return;
        }
        try {
          await api.request('/v1/admin/memories', { method: 'POST', body: { key, value } });
          renderMemories(query);
        } catch (error) {
          note.textContent = `Add refused: ${readable(error)}`;
        }
      };
    } catch (error) {
      list.innerHTML = unavailable('Memories', error);
    }
    const input = body.querySelector('[data-q]');
    body.querySelector('[data-search]').onclick = () => renderMemories(input.value.trim());
    input.onkeydown = (event) => {
      if (event.key === 'Enter') renderMemories(input.value.trim());
    };
  }

  async function renderAudit() {
    body.innerHTML = '<p class="jrs-loading">Reading recent changes…</p>';
    try {
      const data = await get('/v1/admin/audit?limit=50');
      const entries = Array.isArray(data?.entries) ? data.entries : [];
      body.innerHTML = `<section class="jrs-card"><h4>Recent changes</h4>
        <ul class="jrs-list">${entries.length ? entries.map((e) => `
          <li><i></i>${redact(e.action)}<span>${redact(e.target || '')} · ${when(e.ts)}${e.detail ? ` · ${redact(e.detail)}` : ''}</span></li>`).join('') : '<li>Nothing written yet.</li>'}</ul>
        <p class="jrs-none">Every non-GET is recorded before it is applied.</p>
      </section>`;
    } catch (error) {
      body.innerHTML = unavailable('The audit log', error);
    }
  }

  function render() {
    note.textContent = 'Read-only until you save something.';
    if (tab === 'usage') renderUsage();
    else if (tab === 'health') renderHealth();
    else if (tab === 'logs') renderLogs();
    else if (tab === 'prompt') renderPrompt();
    else if (tab === 'memories') renderMemories();
    else renderAudit();
  }

  gate().then((allowed) => {
    if (allowed) render();
  });
  return panel;
}
