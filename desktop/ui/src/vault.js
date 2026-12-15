// Rishan types a secret in the desktop app; it goes straight to the vault broker.
//
// the vault design notes. The rule that shaped this file: the value must never exist
// anywhere except this input element's value and one outgoing request. Not in a
// caption, not in a transcript, not in the model's context, not in a console log, not
// in DOM state that outlives the dialog, not in history, not in a URL.
//
// How that is enforced, rather than intended:
//   * No framework state and no closure that survives the request: the value is read
//     from the input at submit and the input is cleared in the same tick.
//   * The module never touches `reply()`, `ask()`, the socket, `window.execute`, or the
//     notebook. It only calls the transport you pass in (`postSecret`).
//   * The dialog swallows keystrokes and submit so Enter cannot leak the value into the
//     command bar, the caption, or a turn.
//   * Errors are reported by status and handle name only, never a body.
//   * The field is `type="password"`, `autocomplete="new-password"` (so a browser does
//     not offer to save or autofill it), `spellcheck="false"` (so it is not sent to a
//     spellcheck service) and it is removed from the DOM when the dialog closes.
//
// The wire changed on 11 Dec and this file follows it: the request the
// shim accepts carries `sealed_value` (crypto_box_seal to the broker's public key), a
// single-use `nonce`, a `ts`, and an HMAC `mac` over the canonical JSON — and plaintext
// `value` is now **refused**. None of that can happen in here, and it should not: the
// pairing key and the broker's key belong in the OS keychain, which JS has no part of. So
// the value crosses the bridge exactly once, into `vault_request` in the shell, which seals
// it, signs it, and posts it. This module never sees `mac`, `nonce`, `sealed_value` or a
// key, and there is no HTTP fallback that could put a plaintext secret on a wire.
//
// Policy matters more than it looks: the broker's defaults deny twice over. An empty
// `allowed_sinks` means no use at all, and an empty `allowed_callers` means no caller at
// all - the sample in his design doc carries `allowed_callers:["jarvis"]` precisely
// because it is not implied. A form that sent only sinks would have saved secrets that
// report "saved" and then can never be used, which is the worst possible outcome for
// someone who thinks he has just fixed his GitHub token. So the dialog always sends at
// least one sink and the caller it is meant for, and refuses to submit without them.
/** The broker's policy shape, built from what the form can honestly ask for. */
export function buildPolicy({ sinks = ['http', 'fill'], domains = [], exec = [], write = false,
  approval = 'every_use', expiry = null, maxUsesPerHour = 30,
  callers = ['jarvis'] } = {}) {
  const clean = (list) => list.map((s) => String(s).trim()).filter(Boolean);
  const allowed_sinks = clean(sinks).filter((s) => ['http', 'exec', 'fill'].includes(s));
  return {
    // The model's own uid name: without it the secret is stored and unusable.
    allowed_callers: clean(callers),
    allowed_sinks,
    allowed_domains: clean(domains),
    allowed_exec: clean(exec),
    write: Boolean(write),
    approval: ['every_use', 'once_per_session', 'never'].includes(approval) ? approval : 'every_use',
    expiry: expiry || null,
    max_uses_per_hour: Number.isFinite(maxUsesPerHour) ? Math.max(1, Math.round(maxUsesPerHour)) : 30,
  };
}

/**
 * Send the value to the broker's app channel and nothing else.
 *
 * `PUT_OP` is `put` or `rotate`: the broker refuses `put` on a handle that already
 * exists (`exists`), so rotating an existing secret has its own path instead of making
 * Rishan delete first.
 */
async function defaultTransport({ handle, value, policy, op = 'put', label = '' }) {
  const { vaultRequest } = await import('./tauri.js');
  // Sealing, signing, the nonce and the timestamp are all the shell's work (see tauri.js).
  // Nothing key-shaped and nothing ciphertext-shaped comes back through here.
  return vaultRequest({ op, handle, value, policy, label });
}
const DEFAULT_TRANSPORT = defaultTransport;

let openDialog = null;

/** Close whatever dialog is open. Safe to call when nothing is open. */
export function closeVaultEntry() {
  openDialog?.close();
}

/**
 * Ask Rishan for one secret value.
 *
 * @param {object} options
 * @param {string} options.handle       the broker handle, e.g. "github_ro"
 * @param {string} [options.label]      human name shown in the dialog
 * @param {string} [options.help]       one line of context, e.g. "read-only token"
 * @param {string} [options.op]         "put" (default) or "rotate" for an existing handle
 * @param {object} [options.policy]     defaults for the policy controls
 * @param {(p: object) => Promise<any>} [options.postSecret] transport override (tests)
 * @returns {Promise<{saved: boolean, handle: string, reason?: string}>}
 */
export function promptSecret({ handle, label, help, op = 'put', policy = {}, postSecret = DEFAULT_TRANSPORT } = {}) {
  if (!handle || typeof handle !== 'string') {
    return Promise.resolve({ saved: false, handle: '', reason: 'no handle' });
  }
  closeVaultEntry();
  const defaults = buildPolicy(policy);
  return new Promise((resolve) => {
    const host = document.createElement('div');
    host.className = 'vault-entry';
    host.setAttribute('role', 'dialog');
    host.setAttribute('aria-modal', 'true');
    host.setAttribute('aria-label', `Enter secret for ${label || handle}`);
    const verb = op === 'rotate' ? 'Replace' : 'Save';
    host.innerHTML = `
      <div class="vault-card">
        <div class="vault-head">
          <span class="vault-title">${escape(label || handle)}</span>
          <span class="vault-handle">{{vault:${escape(handle)}}}</span>
        </div>
        ${help ? `<p class="vault-help">${escape(help)}</p>` : ''}
        <label class="vault-row">
          <span>Secret</span>
          <input class="vault-input" type="password" autocomplete="new-password"
                 spellcheck="false" autocapitalize="off" autocorrect="off" inputmode="text"
                 aria-label="Secret value">
        </label>
        <div class="vault-row">
          <span>What may use it</span>
          <select class="vault-sinks" aria-label="What may use this secret">
            <option value="web" selected>Websites only (no shell)</option>
            <option value="shell">Websites and shell commands</option>
          </select>
        </div>
        <div class="vault-row">
          <span>Ask me</span>
          <select class="vault-approval" aria-label="How often to ask before use">
            <option value="every_use" selected>Before every use</option>
            <option value="once_per_session">Once per session</option>
            <option value="never">Never (not recommended)</option>
          </select>
        </div>
        <label class="vault-row">
          <span>Limit to these sites (optional, comma separated)</span>
          <input class="vault-domains" type="text" autocomplete="off" spellcheck="false"
                 placeholder="*.github.com" aria-label="Allowed domains">
        </label>
        <p class="vault-note">Goes straight to the vault. It is not typed into the chat
          and Jarvis never sees it. Without an allowed use, a saved secret stays unusable.</p>
        <div class="vault-actions">
          <button type="button" class="vault-cancel">Cancel</button>
          <button type="button" class="vault-save" data-primary>${verb} secret</button>
        </div>
        <p class="vault-error" hidden></p>
      </div>`;

    const input = host.querySelector('.vault-input');
    const sinks = host.querySelector('.vault-sinks');
    const approval = host.querySelector('.vault-approval');
    const domains = host.querySelector('.vault-domains');
    const save = host.querySelector('.vault-save');
    const cancel = host.querySelector('.vault-cancel');
    const error = host.querySelector('.vault-error');
    sinks.value = defaults.allowed_sinks.includes('exec') ? 'shell' : 'web';
    approval.value = defaults.approval;
    domains.value = defaults.allowed_domains.join(', ');
    let busy = false;
    let finished = false;

    const finish = (result) => {
      if (finished) return;
      finished = true;
      // Clear before removing: a detached node still holds its value in memory.
      input.value = '';
      host.remove();
      openDialog = null;
      resolve(result);
    };
    const showError = (message) => {
      error.textContent = message;
      error.hidden = false;
    };
    const collectPolicy = () => buildPolicy({
      sinks: sinks.value === 'shell' ? ['http', 'exec', 'fill'] : ['http', 'fill'],
      domains: domains.value.split(','),
      exec: sinks.value === 'shell' && defaults.allowed_exec.length ? defaults.allowed_exec : [],
      write: sinks.value === 'shell' && defaults.write,
      approval: approval.value,
      expiry: defaults.expiry,
      maxUsesPerHour: defaults.max_uses_per_hour,
    });
    const submit = async () => {
      if (busy || finished) return;
      const value = input.value;
      const nextPolicy = collectPolicy();
      input.value = '';                       // clear before any await
      if (!value) { showError('Enter a value, or cancel.'); return; }
      if (!nextPolicy.allowed_sinks.length || !nextPolicy.allowed_callers.length) {
        // The broker's defaults deny, so this save would succeed and be unusable.
        showError('Pick at least one thing that may use it, or cancel.');
        return;
      }
      busy = true;
      save.disabled = true;
      save.textContent = op === 'rotate' ? 'Replacing…' : 'Saving…';
      try {
        await postSecret({ handle, value, policy: nextPolicy, op, label, scope: 'desktop' });
        finish({ saved: true, handle });
      } catch (failure) {
        // Status only. Never the value, and never a body that might echo it.
        const status = typeof failure?.status === 'number' ? `HTTP ${failure.status}` : failure?.status;
        const why = status === 'no-shell'
          ? 'this needs the desktop app, not a browser tab'
          : status === 'not-wired'
            ? 'the vault link is not installed yet'
            : (status || 'no answer from the vault');
        showError(`The vault did not accept it (${why}). Nothing was saved.`);
        busy = false;
        save.disabled = false;
        save.textContent = `${verb} secret`;
      }
    };

    // Containment: nothing typed here may reach the command bar, the caption or a turn.
    for (const type of ['keydown', 'keyup', 'keypress', 'paste', 'input', 'submit']) {
      host.addEventListener(type, (event) => {
        event.stopPropagation();
        if (type === 'submit' || (type === 'keydown' && event.key === 'Enter')) {
          event.preventDefault();
          submit();
        }
        if (type === 'keydown' && event.key === 'Escape') {
          event.preventDefault();
          finish({ saved: false, handle, reason: 'cancelled' });
        }
      }, true);
    }
    save.addEventListener('click', (event) => { event.stopPropagation(); submit(); });
    cancel.addEventListener('click', (event) => {
      event.stopPropagation();
      finish({ saved: false, handle, reason: 'cancelled' });
    });

    openDialog = { close: () => finish({ saved: false, handle, reason: 'closed' }) };
    document.body.append(host);
    input.focus();
  });
}

/**
 * Prompt, but refuse to open for a handle that looks like a raw value rather than a
 * name. This is the case where someone pastes a token into the wrong box: a handle with
 * 40+ characters and no spaces is almost certainly a secret, not a name.
 */
/**
 * Pairing, step two: show the imported bundle's fingerprint and take the human's verdict.
 *
 * Phase A pairs by hand: a script prints a SHA-256 fingerprint and writes a one-off 0400
 * bundle; the app imports it (Rust, keys straight into the OS keychain), then this dialog
 * shows the fingerprint so Rishan can compare it with the line on his screen. A mismatch
 * is not a warning to click past: it is the case where someone substituted the broker's
 * sealing key, which means anything sealed afterwards is readable by them.
 *
 * @param {object} options
 * @param {() => Promise<{fingerprint: string}>} [options.importPairing]
 * @param {(ok: boolean) => Promise<any>} [options.reportPairing]  default: shell deletes/rolls back
 * @returns {Promise<{paired: boolean, fingerprint?: string, reason?: string}>}
 */
export function promptPairing({ importPairing, reportPairing } = {}) {
  const doImport = importPairing || (async () => {
    const { vaultImportBundle } = await import('./tauri.js');
    return vaultImportBundle({});
  });
  const doReport = reportPairing || (async (ok) => {
    const { vaultPairingResult } = await import('./tauri.js');
    return vaultPairingResult({ ok });
  });
  closeVaultEntry();
  return new Promise((resolve) => {
    const host = document.createElement('div');
    host.className = 'vault-entry';
    host.setAttribute('role', 'dialog');
    host.setAttribute('aria-modal', 'true');
    host.setAttribute('aria-label', 'Confirm the vault pairing');
    host.innerHTML = `
      <div class="vault-card">
        <div class="vault-head">
          <span class="vault-title">Pair this app with the vault</span>
          <span class="vault-handle">pairing</span>
        </div>
        <p class="vault-help">Importing the bundle…</p>
        <p class="vault-fingerprint" hidden></p>
        <p class="vault-note" hidden>Compare this with the fingerprint the pairing script printed.
          If they differ, press "That is not my vault" — a different key means anyone holding it
          can read what this app seals.</p>
        <div class="vault-actions" hidden>
          <button type="button" class="vault-cancel">That is not my vault</button>
          <button type="button" class="vault-save" data-primary>It matches</button>
        </div>
        <p class="vault-error" hidden></p>
      </div>`;
    const help = host.querySelector('.vault-help');
    const print = host.querySelector('.vault-fingerprint');
    const note = host.querySelector('.vault-note');
    const actions = host.querySelector('.vault-actions');
    const error = host.querySelector('.vault-error');
    let finished = false;
    let fingerprint = '';
    const finish = (result) => {
      if (finished) return;
      finished = true;
      host.remove();
      openDialog = null;
      resolve(result);
    };
    const decide = async (ok) => {
      actions.hidden = true;
      try {
        await doReport(ok);
      } catch {
        // A failed report must not hide the human's verdict from them.
      }
      finish(ok ? { paired: true, fingerprint } : { paired: false, fingerprint, reason: 'mismatch' });
    };
    host.querySelector('.vault-save').addEventListener('click', (event) => {
      event.stopPropagation();
      decide(true);
    });
    host.querySelector('.vault-cancel').addEventListener('click', (event) => {
      event.stopPropagation();
      decide(false);
    });
    for (const type of ['keydown', 'keyup', 'keypress', 'submit']) {
      host.addEventListener(type, (event) => {
        event.stopPropagation();
        if (type === 'submit') event.preventDefault();
        if (type === 'keydown' && event.key === 'Escape') {
          event.preventDefault();
          decide(false);
        }
      }, true);
    }
    openDialog = { close: () => finish({ paired: false, reason: 'closed' }) };
    document.body.append(host);

    doImport().then((result) => {
      fingerprint = String(result?.fingerprint || '');
      if (!fingerprint) {
        help.textContent = 'The bundle did not contain a fingerprint.';
        error.textContent = 'Nothing was paired. Ask whoever ran the pairing script.';
        error.hidden = false;
        return;
      }
      // Grouped in fours: a fingerprint is compared by eye, and a 64-character blob is
      // compared by hope.
      help.textContent = 'Compare this fingerprint with the one the pairing script printed:';
      print.textContent = fingerprint.replace(/(.{4})/g, '$1 ').trim();
      print.hidden = false;
      note.hidden = false;
      actions.hidden = false;
    }).catch((failure) => {
      const status = typeof failure?.status === 'number' ? `HTTP ${failure.status}` : failure?.status;
      help.textContent = 'The bundle was not imported.';
      error.textContent = status === 'no-shell'
        ? 'Pairing needs the desktop app, not a browser tab.'
        : (status === 'not-wired'
          ? 'This build cannot pair yet (the shell command is missing).'
          : `${status ? `(${status}) ` : ''}Check the file, then run the pairing script again. Nothing was changed.`);
      error.hidden = false;
    });
  });
}

export function looksLikeAValue(handle) {
  const text = String(handle || '').trim();
  if (!text || /\s/.test(text) || text.includes('{{vault:')) return false;
  return text.length >= 40;
}

function escape(text) {
  return String(text).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}
