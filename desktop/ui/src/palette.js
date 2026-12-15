// Keyboard behaviour for the command palette and the Ctrl+K bar.
//
// The baseline palette builds a list of buttons and lets Enter click the first;
// arrow keys, a visible selection, and Escape returning focus were missing. A
// desktop app is driven from the keyboard, so this is behaviour, not decoration:
// shadcn/Radix's roving-tabindex pattern applied to the existing HUD markup.

let installed = false;

function wirePalette(root) {
  const input = root.querySelector('input');
  const list = root.querySelector('.v18-list');
  if (!input || !list) return;

  const buttons = () => [...list.querySelectorAll('button')];
  let index = 0;

  const paint = () => {
    const items = buttons();
    if (!items.length) return;
    index = Math.max(0, Math.min(index, items.length - 1));
    items.forEach((button, i) => {
      button.setAttribute('aria-selected', i === index ? 'true' : 'false');
      button.classList.toggle('jr-selected', i === index);
      if (i === index) button.scrollIntoView({ block: 'nearest' });
    });
  };

  input.addEventListener('input', () => {
    index = 0;
    // Draw runs on the same tick as the baseline's own oninput, so defer a frame.
    requestAnimationFrame(paint);
  });

  input.addEventListener('keydown', (event) => {
    const items = buttons();
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      index += event.key === 'ArrowDown' ? 1 : -1;
      if (index < 0) index = items.length - 1;
      if (index >= items.length) index = 0;
      paint();
      return;
    }
    if (event.key === 'Enter') {
      // Enter activates the highlighted row, not always the first one.
      event.preventDefault();
      event.stopImmediatePropagation();
      (items[index] || items[0])?.click();
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      root.remove();
      // Hand focus back to the command affordance instead of dropping it on body.
      document.querySelector('#opencommand')?.focus?.();
      document.querySelector('[aria-label^="Activate assistant"]')?.focus?.();
    }
  });

  paint();
}

export function installPalette() {
  if (installed) return;
  installed = true;
  const observer = new MutationObserver(() => {
    const palette = document.querySelector('#w-palette');
    if (palette && !palette.dataset.jrPalette) {
      palette.dataset.jrPalette = '1';
      wirePalette(palette);
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
}
