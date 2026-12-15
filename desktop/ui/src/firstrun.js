// First run (B-11 UI half, I-04): what the app checks for itself, then four cards
// that show where everything is. It never blocks: Close works on the first click,
// and the checklist reports what is true rather than what we hoped.

import { micPermission, isTauri } from './tauri.js';

const SEEN = 'jarvis.seenTour';

export function shouldShowFirstRun() {
  try {
    return !localStorage.getItem(SEEN);
  } catch {
    return true;
  }
}

const CARDS = [
  {
    key: 'talk',
    title: 'Talk to Jarvis',
    body: 'Hold Ctrl+Space and speak, or just say “Jarvis” with the microphone open. “Hey Jarvis” also works hands-free. Typing works too: Ctrl+K opens the command bar.',
    action: 'Try the command bar',
    run: () => document.querySelector('#jr-palette')?.dispatchEvent(new CustomEvent('jr:open')),
  },
  {
    key: 'desk',
    title: 'Show him your desk',
    body: 'Deskview opens your camera straight away. Point it at a circuit and ask what it sees.',
    action: 'Open Deskview',
    run: () => window.JarvisUI?.execute?.('Deskview'),
  },
  {
    key: 'map',
    title: 'The map',
    body: 'Live aircraft around you, with route, altitude and speed for the one you pick.',
    action: 'Open the map',
    run: () => window.JarvisUI?.showMap?.(),
  },
  {
    key: 'server',
    title: 'The Server tab',
    body: 'Spend, health, logs, the system prompt and Jarvis’s memories — all yours to edit.',
    action: 'Open Server',
    run: () => window.JarvisServer?.open?.(),
  },
];

export function openFirstRun({ onClose = () => {} } = {}) {
  document.querySelector('#jr-firstrun')?.remove();
  const panel = document.createElement('div');
  panel.id = 'jr-firstrun';
  panel.innerHTML = `
    <div class="jrf-card">
      <header><b>Welcome, Rishan</b><span class="jrs-sub">Jarvis is installed. Here is what it can do.</span></header>
      <ul class="jrf-checks" data-checks>
        <li data-check="shell"><i></i>Desktop shell<span>checking…</span></li>
        <li data-check="server"><i></i>Server reachable<span>checking…</span></li>
        <li data-check="mic"><i></i>Microphone<span>checking…</span></li>
        <li data-check="voice"><i></i>Voice model<span>checking…</span></li>
      </ul>
      <div class="jrf-cards">
        ${CARDS.map((c) => `
          <article class="jrf-tile" data-key="${c.key}">
            <h4>${c.title}</h4>
            <p>${c.body}</p>
            <button type="button" class="techbtn" data-go="${c.key}">${c.action}</button>
          </article>`).join('')}
      </div>
      <footer>
        <label><input type="checkbox" data-again> Don’t show this again</label>
        <button type="button" class="techbtn" data-done>Start</button>
      </footer>
    </div>`;
  document.body.append(panel);

  const mark = (key, state, detail) => {
    const row = panel.querySelector(`[data-check="${key}"]`);
    if (!row) return;
    row.dataset.state = state;
    row.querySelector('span').textContent = detail;
  };

  (async () => {
    mark('shell', isTauri() ? 'ok' : 'warn', isTauri() ? 'desktop app' : 'browser preview');
    try {
      const health = await (await import('./api.js')).health();
      mark('server', 'ok', `${health?.build || 'server'} · ${health?.model || ''}`.trim());
    } catch (error) {
      mark('server', 'fail', error?.status ? `HTTP ${error.status}` : 'unreachable');
    }
    try {
      const state = await micPermission();
      mark('mic', state === 'denied' ? 'fail' : state === 'auto_granted' ? 'ok' : 'warn',
        state === 'auto_granted' ? 'granted by the app' : state || 'unknown');
    } catch {
      mark('mic', 'warn', 'not reported');
    }
    const voice = window.JarvisBridge?.microphone?.();
    mark('voice', voice ? 'ok' : 'warn', voice ? 'voice loop ready' : 'opens on first use');
  })();

  const close = () => {
    if (panel.querySelector('[data-again]').checked) {
      try {
        localStorage.setItem(SEEN, '1');
      } catch {
        /* storage blocked: the tour shows again next launch, which is harmless */
      }
    }
    panel.remove();
    onClose();
  };
  panel.querySelector('[data-done]').onclick = close;
  panel.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') close();
  });
  panel.querySelectorAll('[data-go]').forEach((button) => {
    button.onclick = () => {
      const card = CARDS.find((c) => c.key === button.dataset.go);
      close();
      try {
        card?.run();
      } catch {
        /* a card action failing must not trap the user in the tour */
      }
    };
  });
  return panel;
}
