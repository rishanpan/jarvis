// Small map improvements that live outside the baseline: place presets for the
// places Rishan actually cares about. Clicking one sends `map.navigate` through
// the same hook Jarvis uses, so a human click and "Jarvis, show Schiphol" take
// exactly the same path through the app.
//
// Deliberately additive: the flight layer, camera math and GPU meshes are the
// baseline's and stay untouched (its own tests pin that behaviour).

const PRESETS = [
  { label: 'Den Haag', lat: 52.0705, lon: 4.3007, zoom: 12.2 },
  { label: 'Delft', lat: 52.0116, lon: 4.3571, zoom: 13 },
  { label: 'Schiphol', lat: 52.3105, lon: 4.7639, zoom: 13.4 },
  { label: 'Rotterdam', lat: 51.9244, lon: 4.4777, zoom: 12.4 },
  { label: 'Leiden', lat: 52.1601, lon: 4.497, zoom: 13 },
];

let installed = false;

function buildRow() {
  const row = document.createElement('div');
  row.className = 'jr-presets';
  row.setAttribute('role', 'group');
  row.setAttribute('aria-label', 'Map presets');
  for (const preset of PRESETS) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'jr-preset';
    button.textContent = preset.label;
    button.title = `${preset.lat.toFixed(4)}, ${preset.lon.toFixed(4)} · zoom ${preset.zoom}`;
    button.addEventListener('click', () => {
      window.JarvisUI?.receive?.({
        type: 'map.navigate',
        payload: { lat: preset.lat, lon: preset.lon, zoom: preset.zoom },
      });
    });
    row.append(button);
  }
  return row;
}

export function installMapExtras() {
  if (installed) return;
  installed = true;
  // The map view is created and destroyed by the baseline. Observe, and attach
  // the preset row whenever a geospatial surface appears without one.
  const attach = () => {
    // The map is a fullscreen view (`.mapview`), not a floating `.window`, so it
    // has no .winbody; attach into the view itself.
    const view = document.querySelector('.mapview');
    if (!view || view.querySelector('.jr-presets')) return;
    view.prepend(buildRow());
  };
  const observer = new MutationObserver(() => attach());
  observer.observe(document.body, { childList: true, subtree: true });
  attach();
}
