// V8.1 F04 — the one workspace state store.
//
// 8.0 had three opinions about what was on screen: the baseline's DOM, `ui-tools.js`
// guessed by title text, and the server remembered the last `open_view` ack. They
// disagreed (a re-open focused the old map instead of switching it to 3D, and
// `opened:true` could come back without a window), which is F04.
//
// Contract: CONTRACTS-v81.md §6. This module is the client half:
//   * `revision` is monotonic and increments on every real change;
//   * `snapshot()` is `ui.state.get`'s data, derived from the surfaces this client
//     actually rendered (never from what a tool asked for);
//   * a view id opens once (`already_open`), closes idempotently (`already_closed`),
//     and a failed render is reported as `failed`, never as `opened:true`.
//
// Manual clicks and model actions end in the same DOM, so the store observes the
// workspace and reconciles rather than trusting either caller. Nothing here renders.

export const VIEWS = {
  home: { title: 'Home', fullBleed: true, surface: 'home' },
  news: { hook: 'showNews', command: 'news', title: 'News', type: 'news' },
  // `mode: '2d'` is what makes an open 3D surface answer `modeMatches:false` to a
  // plain `map` open, so "go back to the 2D map" is a real transition instead of a
  // focus that leaves the camera pitched (V8.2 §1.4).
  map: { hook: 'showMap', command: 'map', title: 'Geospatial view', type: 'map', fullBleed: true, surface: 'map', mode: '2d' },
  map3d: { hook: 'show3DMap', command: '3d map', title: 'Geospatial view', type: 'map', fullBleed: true, surface: 'map', mode: '3d' },
  vision: { hook: 'showVision', command: 'vision', title: 'Vision', type: 'deskview', fullBleed: true, surface: 'deskview' },
  research: { hook: 'showResearch', command: 'research', title: 'Research', type: 'research' },
  document: { hook: 'showDocument', command: 'document', title: 'Document', type: 'document' },
  history: { hook: 'showHistory', command: 'conversation history', title: 'Conversation history', type: 'history' },
  pcb: { hook: 'showPCB', command: 'pcb studio', title: 'PCB studio', type: 'pcb' },
  studio: { hook: 'showModelStudio', command: '3d model studio', title: 'Model studio', type: 'studio' },
  weather: { hook: null, command: 'weatherprofile', title: 'Weather', type: 'weather' },
  // Planes, orbit and maritime are layers of the one map surface, not windows of
  // their own. Declaring the layer here is what makes `open_view('flights')` a real
  // transition that turns the layer on and reports the postcondition (V8.2 §1.1).
  flights: { hook: 'showMap', command: 'air traffic', title: 'Air traffic', type: 'map', fullBleed: true, surface: 'map', mode: '2d', layer: 'aircraft' },
  satellites: { hook: 'showMap', command: 'satellites', title: 'Satellites', type: 'map', fullBleed: true, surface: 'map', mode: '2d', layer: 'satellites' },
  ships: { hook: 'showMap', command: 'ships', title: 'Ships', type: 'map', fullBleed: true, surface: 'map', mode: '2d', layer: 'ships' },
  settings: { hook: 'settings', command: 'settings', title: 'Interface settings', type: 'settings' },
  // New in V8.1 (CONTRACTS §6.2). A view may be declared before its widget ships:
  // `status` then comes back `failed` with a reason, which is honest, not a stub.
  calendar: { hook: null, command: 'calendar', title: 'Calendar & agenda', type: 'calendar' },
  files: { hook: null, command: 'files', title: 'File explorer', type: 'files' },
  // Real widgets since Wave 2. The ids existed in both registries first (F04), so a
  // model call never hits an enum the client does not know.
  chat: { hook: 'showChat', command: 'chat', title: 'Chat', type: 'chat' },
  // V8.2 §1.1: the PC widget is a contextual window, not a full-bleed surface, so
  // it can sit beside the map while Jarvis drives both.
  pc: { hook: 'showPCWidget', command: 'pc', title: 'Jarvis Desktop / PC', type: 'pc' },
  spotify: { hook: 'showSpotify', command: 'spotify', title: 'Spotify', type: 'spotify' },
  cloud_desktop: { hook: 'showCloudDesktop', command: 'cloud desktop', title: 'Cloud desktop', type: 'cloud_desktop', fullBleed: true, surface: 'cloud_desktop' },
};

// Research is a surface too, even though it has no window: its panels live in
// `.research-layer` and a caller asking "is research on screen" has to be able to
// read an answer from the state, not guess it from the DOM.
const SURFACE_SELECTOR = '.mapview, .v18-desk, .visionview, .cloud-desktop, .research-layer';
const WINDOW_SELECTOR = '.window';

const state = {
  revision: 1,
  activeSurface: 'home',
  lastOpen: null,
  camera: null,
  profile: { theme: 'jarvis', persona: 'jarvis', voice_id: null },
  jobs: [],
};

const listeners = new Set();
let observer = null;
let published = '';
let quiet = 0;

function now() {
  return Math.round((typeof performance !== 'undefined' ? performance.now() : Date.now())) / 1000;
}

function round(value) {
  const n = Number(value);
  return Number.isFinite(n) ? Math.round(n * 100) / 100 : null;
}

function surfaceKind(node) {
  if (!node) return null;
  if (node.classList.contains('v18-desk')) return node.classList.contains('screen-mode') ? 'screen' : 'deskview';
  if (node.classList.contains('mapview')) return 'map';
  if (node.classList.contains('visionview')) return 'deskview';
  if (node.classList.contains('cloud-desktop')) return 'cloud_desktop';
  if (node.classList.contains('research-layer')) return 'research';
  return null;
}

/** The box a surface is drawn in, so "full bleed" is measured, not assumed.
 * Surfaces are positioned against `.workspace` (the map is `position: fixed; inset: 8px`
 * inside it, the research layer is `inset: 0` of it), so that is the reference; measuring
 * against the outer desktop would call a surface that covers its whole workspace "placed". */
function desktopBox() {
  const node = document.querySelector('.workspace') || document.querySelector('.desktop') || document.body;
  const box = node.getBoundingClientRect();
  return { x: box.left, y: box.top, w: box.width, h: box.height };
}

function liveCamera() {
  const geo = typeof window !== 'undefined' ? window.activeGeo : null;
  if (!geo || geo.dead) return null;
  return {
    lat: round(geo.lat),
    lon: round(geo.lon),
    zoom: round(geo.z),
    pitch: round(geo.pitch),
    bearing: round(geo.bearing),
    mode: geo.mode3d ? '3d' : '2d',
    effective_mode: geo.mode3d ? '3d' : '2d',
  };
}

function layers() {
  const geo = typeof window !== 'undefined' ? window.activeGeo : null;
  const flight = geo && !geo.dead ? geo.flight : null;
  if (!flight) return {};
  const loaded = Boolean(flight.stamp);
  return {
    aircraft: {
      requested: Boolean(flight.enabled),
      effective: Boolean(flight.enabled && loaded),
      readiness: !flight.enabled ? 'disabled' : loaded ? 'ready' : 'loading',
      // A count is only reported from a feed that actually reported; an in-flight
      // fetch is `null`, never zero (F09/A22).
      count: loaded ? (Array.isArray(flight.aircraft) ? flight.aircraft.length : null) : null,
      source: 'LIVE / local feed',
      observed_at: loaded ? round(flight.stamp / 1000) : null,
    },
  };
}

function visible(node) {
  if (!node || !node.isConnected) return false;
  const style = getComputedStyle(node);
  return style.display !== 'none' && style.visibility !== 'hidden';
}

function windowEntry(node) {
  const box = node.getBoundingClientRect();
  const workspace = document.querySelector('.workspace');
  const origin = workspace ? workspace.getBoundingClientRect() : { left: 0, top: 0 };
  const title = node.querySelector('.wintitle')?.textContent?.trim() || '';
  const source = node.dataset.source
    || node.querySelector('.winsource')?.textContent?.trim()
    || node.querySelector('.winfoot')?.textContent?.trim()
    || '';
  const id = node.id.replace(/^w-(?:ctx-)?/, '');
  const isVisible = visible(node) && !node.hidden && box.width > 4 && box.height > 4;
  const focusedNode = document.activeElement && node.contains(document.activeElement);
  return {
    id: node.id || `w-${id}`,
    type: node.dataset.view || id.split('-')[0] || 'window',
    title,
    geometry: {
      x: Math.round(box.left - origin.left),
      y: Math.round(box.top - origin.top),
      w: Math.round(box.width),
      h: Math.round(box.height),
    },
    status: isVisible ? 'ready' : 'minimized',
    minimized: !isVisible,
    focused: Boolean(focusedNode),
    // Paint order, read off the element. `focused` above answers "does the DOM hold
    // focus in here", which the baseline never does, so the snapshot needs a second
    // number it can compare across windows and surfaces: the one the screen paints by.
    z: Number(getComputedStyle(node).zIndex) || 0,
    source: String(source).slice(0, 80),
  };
}

function windows() {
  // The one-in-front answer is `withFocus`'s job, across windows and surfaces alike:
  // the baseline never moves DOM focus into a window, so a per-list guess here could
  // only disagree with the screen once a surface was raised above them.
  return [...document.querySelectorAll(WINDOW_SELECTOR)]
    .filter((node) => node.isConnected)
    .map(windowEntry);
}

function surfaces() {
  const out = [];
  const desktop = desktopBox();
  const seen = new Set();
  for (const node of document.querySelectorAll(SURFACE_SELECTOR)) {
    if (!visible(node)) continue;
    const kind = surfaceKind(node);
    if (!kind || seen.has(kind)) continue;
    seen.add(kind);
    const box = node.getBoundingClientRect();
    const geo = kind === 'map' ? window.activeGeo : null;
    // `full_bleed` used to be the literal `true`, so a map that `ui.arrange` had
    // really moved into a split was still reported as covering the desktop. A caller
    // can only trust the state if it is read off the element: a surface is full bleed
    // when its box covers the desktop it sits on.
    const fullBleed = desktop.w > 0 && desktop.h > 0
      && box.width >= desktop.w * 0.97 && box.height >= desktop.h * 0.97;
    out.push({
      id: `s:${kind}`,
      type: kind,
      status: kind === 'map' && geo && !geo.dead ? (geo.ready ? 'ready' : 'loading') : 'ready',
      full_bleed: fullBleed,
      // `placed` is the same question asked the other way round, for callers that
      // care that an arrange put this surface somewhere specific.
      placed: !fullBleed,
      z: Number(getComputedStyle(node).zIndex) || 0,
      geometry: {
        x: Math.round(box.left - desktop.x),
        y: Math.round(box.top - desktop.y),
        w: Math.round(box.width),
        h: Math.round(box.height),
      },
      mode: kind === 'map' && geo ? (geo.mode3d ? '3d' : '2d') : undefined,
    });
  }
  return out;
}

function activeSurface(allSurfaces) {
  if (allSurfaces.some((s) => s.type === 'screen')) return 'screen';
  if (allSurfaces.some((s) => s.type === 'deskview')) return 'deskview';
  if (allSurfaces.some((s) => s.type === 'map')) return 'map';
  if (allSurfaces.some((s) => s.type === 'cloud_desktop')) return 'cloud_desktop';
  return 'home';
}

/** The view in front, by the number the browser paints by.
 *
 * A boolean could not be probed: every `ui.open_view` ack reported `focused:true`,
 * including the first of five, so "true" said nothing. The snapshot
 * answers with the id of whatever is top-most across windows and surfaces, and each
 * entry carries the same flag, so "chat is focused" is a fact about the workspace
 * rather than a request echoed back.
 */
function withFocus(allWindows, allSurfaces) {
  const entries = [...allWindows, ...allSurfaces];
  let front = null;
  for (const entry of entries) {
    if (!front || (entry.z || 0) >= (front.z || 0)) front = entry;
  }
  const id = front ? front.id : null;
  return {
    focused: id,
    windows: allWindows.map((entry) => ({ ...entry, focused: entry.id === id })),
    surfaces: allSurfaces.map((entry) => ({ ...entry, focused: entry.id === id })),
  };
}

export function snapshot() {
  const allSurfaces = surfaces();
  const allWindows = windows();
  const focus = withFocus(allWindows, allSurfaces);
  // No map on screen means no camera: a stale reading from a closed map is not
  // the current workspace (A05/§6.1).
  const camera = liveCamera();
  return {
    state_revision: state.revision,
    active_surface: activeSurface(allSurfaces),
    focused: focus.focused,
    surfaces: focus.surfaces,
    windows: focus.windows,
    layers: layers(),
    camera,
    profile: { ...state.profile },
    jobs: state.jobs.map((job) => ({ ...job })),
    capabilities: ['ui'],
    observed_at: round(Date.now() / 1000),
  };
}

export function revision() {
  return state.revision;
}

export function bump(reason = 'change') {
  state.revision += 1;
  publish(reason);
  return state.revision;
}

export function publish(reason = 'change') {
  const detail = snapshot();
  const serial = JSON.stringify({ ...detail, observed_at: null, state_revision: null });
  if (serial === published && reason !== 'force') return detail;
  published = serial;
  for (const fn of listeners) {
    try { fn(detail); } catch { /* a listener may not break the store */ }
  }
  try {
    document.dispatchEvent(new CustomEvent('jarvis:state', { detail }));
  } catch { /* older engines */ }
  return detail;
}

export function subscribe(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function setProfile(patch = {}) {
  state.profile = { ...state.profile, ...patch };
  bump('profile');
}

export function setCamera(camera) {
  state.camera = camera ? { ...state.camera, ...camera } : null;
  bump('camera');
}

export function noteOpen(view, detail) {
  state.lastOpen = { view, ...detail };
  bump('open');
  return state.revision;
}

export function noteClose(view, detail) {
  state.lastOpen = { view, ...detail, closed: true };
  bump('close');
  return state.revision;
}

// A job is durable work the store can report without guessing: the server owns the
// state, the store only mirrors what a progress event said.
export function setJobs(jobs) {
  state.jobs = Array.isArray(jobs) ? jobs.slice(0, 32) : [];
  bump('jobs');
}

export function addJob(job) {
  if (!job || !job.job_id) return;
  state.jobs = [...state.jobs.filter((item) => item.job_id !== job.job_id), { ...job }].slice(-32);
  bump('jobs');
}

/** Reconcile after the DOM changed outside a tool (a manual click, a view closing
 *  itself). This is the "manual and model use one controller" half: it bumps the
 *  revision so a model sees that the workspace moved, without inventing a change. */
export function reconcile() {
  if (quiet) return state.revision;
  return bump('reconcile');
}

export function install({ profile } = {}) {
  if (typeof window === 'undefined') return null;
  if (profile) state.profile = { ...state.profile, ...profile };
  // A manual view open/close must move the revision too, or `ui.state.get` after a
  // reconnect would report the last model action and miss everything the user did.
  // Coalesced to one frame: the baseline rebuilds a map with several mutations.
  let frame = 0;
  const schedule = () => {
    if (frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      reconcile();
    });
  };
  observer = new MutationObserver(schedule);
  const work = document.querySelector('.workspace');
  if (work) observer.observe(work, { childList: true, subtree: true, attributes: true, attributeFilter: ['class', 'hidden', 'style', 'id'] });
  const body = document.body;
  if (body) observer.observe(body, { childList: true, attributes: true, attributeFilter: ['class'] });
  window.addEventListener('resize', schedule, { passive: true });
  window.JarvisState = {
    get: snapshot,
    revision,
    subscribe,
    open: (view, options) => window.JarvisUI?.openView?.({ view, ...(options || {}) }),
    close: (args) => window.JarvisUI?.closeView?.(args),
    home: (options) => window.JarvisUI?.home?.(options),
    reconcile,
  };
  publish('force');
  return window.JarvisState;
}

export default { install, snapshot, revision, bump, subscribe, publish, reconcile, VIEWS };
