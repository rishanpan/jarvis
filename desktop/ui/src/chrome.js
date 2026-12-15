// Window controls for the frameless desktop window.
//
// The window is `decorations: false`, so without these the app cannot be
// minimised or closed — a fatal detail for something Rishan has to live with.
// They only exist in the shell: in a browser there is no window to control, and
// drawing fake buttons there would be a lie about what the page can do.

import { invoke, isTauri } from './tauri.js';

const BUTTONS = [
  { id: 'min', label: 'Minimise', glyph: '─', command: 'win_minimize' },
  { id: 'max', label: 'Maximise or restore', glyph: '▢', command: 'win_toggle_maximize' },
  { id: 'close', label: 'Close Jarvis', glyph: '✕', command: 'win_close', danger: true },
];

export function installChrome() {
  if (!isTauri() || document.getElementById('jr-chrome')) return false;

  // V1.10 is a frameless HUD: `main > div.frame` with a decorative SVG and no
  // header element at all (the `<header>` I patched earlier lives inside a
  // generated news window, not the app chrome). So the drag handle has to be
  // created: a transparent strip across the top, with the controls in it.
  const bar = document.createElement('div');
  bar.id = 'jr-chrome';
  bar.setAttribute('data-tauri-drag-region', '');
  bar.setAttribute('role', 'group');
  bar.setAttribute('aria-label', 'Window controls');
  // Buttons must not be part of the drag region, or pressing them drags.
  bar.addEventListener('mousedown', (event) => event.stopPropagation());

  for (const spec of BUTTONS) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'jr-winbtn' + (spec.danger ? ' jr-winbtn-close' : '');
    button.textContent = spec.glyph;
    button.title = spec.label;
    button.setAttribute('aria-label', spec.label);
    button.addEventListener('click', async () => {
      try {
        await invoke(spec.command);
      } catch {
        // A failing window command must not throw into the UI.
      }
    });
    bar.append(button);
  }
  document.body.append(bar);
  return true;
}
