// The ten `ui.*` client tools, exactly as `backend/UI-TOOLS.md` specifies.
//
// Contract rules this file is written against:
//   * one executor table, one entry per server-side tool name;
//   * every call answers exactly once, inside `deadline_ms`;
//   * `data` is a flat object of primitives, no HTML;
//   * `error.code` is one of invalid_arguments | not_supported |
//     permission_denied | timeout | client_unavailable — nothing else, because
//     the server coerces unknown codes to `client_unavailable` and Jarvis then
//     apologises for a tool that actually worked;
//   * everything is idempotent: opening an open view focuses it and acks
//     `focused:true`, never a second window;
//   * ids come from a model, so only slug-shaped ids are ever used to find a
//     window; no selectors, no interpolation into markup.

import { captureFrame } from './vision.js';
import { VIEWS, noteOpen, noteClose, setCamera, snapshot, revision, bump } from './ui-state.js';
import { annotate, highlight, trackStart, trackStop, annotationsClear } from './annotate.js';

// One registry, shared with the state store (CONTRACTS-v81 §6.2). Keeping a second
// copy here is how `map3d` and the backend enum drifted apart in 8.0.
export { VIEWS };


const LAYERS = {
  aircraft: 'aircraft',
  satellites: 'satellites',
  ships: 'ships',
  'weather-radar': 'weather',
  airports: 'airports',
  events: 'events',
};

const LAYOUTS = ['grid', 'stack', 'focus', 'reset', 'split-left', 'split-right'];

export class UiToolError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

const fail = (code, message) => new UiToolError(code, message);

function ui() {
  return window.JarvisUI || {};
}

function slug(value) {
  const clean = String(value ?? '').toLowerCase().replace(/[^a-z0-9_-]+/g, '-').slice(0, 48);
  return clean || '';
}

function windows() {
  return [...document.querySelectorAll('.window')];
}

function windowById(id) {
  const key = slug(id);
  if (!key) return null;
  return document.querySelector(`#w-${CSS.escape(key)}`) || document.querySelector(`#w-ctx-${CSS.escape(key)}`);
}

function windowForView(view) {
  const meta = VIEWS[view];
  if (!meta) return null;
  const title = meta.title.toLowerCase();
  return (
    windows().find((element) => (element.querySelector('.wintitle')?.textContent || '').toLowerCase().includes(title)) ||
    document.querySelector(`#w-${CSS.escape(view)}`)
  );
}

// ------------------------------------------------------------------- the ten

function surfaceFor(view) {
  const meta = VIEWS[view];
  if (!meta) return null;
  if (meta.type === 'map') return document.querySelector('.mapview');
  if (meta.type === 'deskview') return document.querySelector('.v18-desk, .visionview');
  if (meta.type === 'cloud_desktop') return document.querySelector('.cloud-desktop');
  // Research is not `fullBleed` but it is still not `#w-research`, which never exists.
  // It resolves the way `viewState` resolves it: the panels sit in `.research-layer`, and
  // for the frame between opening research and that layer being rendered the report
  // window `w-ctx-research-…` is the thing on screen. Callers that need a full-bleed
  // surface check `fullBleed` first, so this changes nothing for them.
  if (meta.type === 'research') {
    return document.querySelector('.research-layer') || document.querySelector('[id^="w-ctx-research"], [id^="w-research"]');
  }
  return null;
}

function mapMode() {
  const geo = window.activeGeo;
  if (!geo || geo.dead) return null;
  return geo.mode3d ? '3d' : '2d';
}

/** What is actually on screen for this view id, not what was once asked for. */
function viewState(view) {
  const meta = VIEWS[view];
  if (!meta) return { open: false };
  if (meta.fullBleed) {
    const node = surfaceFor(view);
    if (!node || !node.isConnected) return { open: false };
    if (meta.type === 'map') {
      const mode = mapMode();
      return { open: true, node, mode, modeMatches: !meta.mode || meta.mode === mode };
    }
    return { open: true, node, modeMatches: true };
  }
  if (meta.type === 'research') {
    // Research has no window of its own. Its panels live in a `.research-layer` (which
    // always holds at least the honest empty state when no run has reported), and a
    // one-off report is a contextual window whose id the sugar below derives from the
    // view (`w-ctx-research-…`). Neither is `#w-research`, so the old lookup reported
    // every research open as "did not render", including reports that were on screen.
    const node = document.querySelector('.research-layer') ||
      document.querySelector('[id^="w-ctx-research"], [id^="w-research"]');
    return node && node.isConnected ? { open: true, node, modeMatches: true } : { open: false };
  }
  const node = windowForView(view) || windowById(view);
  return node && node.isConnected ? { open: true, node, modeMatches: true } : { open: false };
}

/** The element the screen paints on top, windows and surfaces together.
 *
 * `ui.open_view` used to answer `focused:true` unconditionally, so the first of five
 * opens and the fifth were indistinguishable and "true" carried no information
 *. Focus is a fact about the workspace, so it is read off the same
 * number the browser paints by.
 */
function frontMostNode() {
  const candidates = [
    ...document.querySelectorAll('.window'),
    ...document.querySelectorAll('.mapview, .v18-desk, .visionview, .research-layer'),
  ].filter((node) => node.isConnected);
  let top = null;
  let z = -Infinity;
  for (const node of candidates) {
    const value = Number(getComputedStyle(node).zIndex) || 0;
    if (value >= z) { z = value; top = node; }
  }
  return top;
}

function closeAllWindows() {
  for (const element of windows()) element.remove();
}

/** Remove a full-bleed surface, releasing what it owns (A05: no orphan timers). */
function disposeSurface(meta) {
  if (!meta) return;
  if (meta.type === 'map') {
    if (typeof window.disposeGeospatial === 'function') window.disposeGeospatial();
  } else if (meta.type === 'deskview' && typeof window.__jarvisDesk?.close === 'function') {
    window.__jarvisDesk.close();
  }
  const node = surfaceFor(meta.__view) || document.querySelector(meta.type === 'map' ? '.mapview' : '.v18-desk, .visionview');
  if (node?.isConnected) node.remove();
  // The baseline's own state word is what the core renders; leave windows alone.
  try { if (typeof window.state === 'function') window.state('standby'); } catch { /* engine not loaded */ }
}

async function openView(args = {}) {
  const view = String(args.view_id || args.view || '').toLowerCase();
  const meta = VIEWS[view];
  if (!meta) {
    throw fail('invalid_arguments', `no view '${args.view || args.view_id}'; valid: ${Object.keys(VIEWS).join(', ')}`);
  }
  if (view === 'home') return home(args);
  if (meta.pending) {
    throw fail('not_supported', `${view} is not in this build yet (${meta.pending})`);
  }

  // `sections` is a request to put a report on screen; a research layer that is already
  // mounted (its honest empty state included) must not answer it with "already_open".
  const wantsReport = meta.type === 'research' && Array.isArray(args.sections) && args.sections.length > 0;
  const current = viewState(view);
  if (current.open && current.modeMatches && !wantsReport) {
    // Focus, never destroy: a second open of a surface the user already has must
    // not close the work he put over it (A05). Only a *new* full-bleed open clears
    // the workspace, below.
    if (!meta.fullBleed) current.node.style.zIndex = String(Number(current.node.style.zIndex || 1) + 1);
    let focusedCamera = null;
    if (meta.type === 'map' && hasCameraArgs(args)) {
      focusedCamera = resolveCamera(args, liveCamera());
      mapNavigate({ lat: focusedCamera.lat, lon: focusedCamera.lon, zoom: focusedCamera.zoom, pitch: focusedCamera.pitch, bearing: focusedCamera.bearing, mode: focusedCamera.mode });
    }
    // A layer view that is already on screen still means "this layer on".
    let existingLayer = null;
    if (meta.layer) {
      try {
        existingLayer = mapLayer({ layer: meta.layer, on: true });
      } catch (error) {
        throw fail(error?.code || 'not_supported', String(error?.message || error));
      }
    }
    const rev = noteOpen(view, { status: 'already_open', id: current.node.id });
    return {
      view,
      id: (current.node.id || view).replace(/^w-/, ''),
      window_id: current.node.id || view,
      opened: true,
      focused: frontMostNode() === current.node,
      status: 'already_open',
      state_revision: rev,
      ...(meta.type === 'map' ? { effective: effectiveCamera(), camera_source: focusedCamera?.source ?? 'previous' } : {}),
      ...(existingLayer ? { layer: existingLayer } : {}),
    };
  }

  // A full-bleed surface replaces the workspace; contextual windows opened before it
  // would otherwise float over an unasked-for surface. Keep the last legitimate
  // camera so switching 2D <-> 3D does not teleport to the default city.
  const previous = meta.type === 'map' ? liveCamera() : null;
  if (meta.fullBleed) {
    closeAllWindows();
    // A scrolled workspace shifts an absolute surface (A01 at 1920x1080, 7 px).
    const work = document.querySelector('.workspace');
    if (work) work.scrollTop = 0;
  }

  const hook = ui()[meta.hook];
  if (typeof hook === 'function') {
    // Some 8.0 hooks are async (the original `vision()` waits for a camera decision).
    // The postcondition must be checked after the hook settles, not before; a hook
    // that never settles may not hold the tool past its deadline.
    const started = Promise.resolve(hook(meta.type === 'map' ? {} : undefined)).catch(() => {});
    await Promise.race([started, new Promise((resolve) => setTimeout(resolve, 2000))]);
  } else if (typeof ui().execute === 'function') ui().execute(meta.command);
  else throw fail('not_supported', 'the UI engine is not loaded');

  // Research/document with sections is sugar for a contextual window: give it a
  // stable id so a second call updates in place instead of stacking.
  if ((view === 'research' || view === 'document') && Array.isArray(args.sections) && args.sections.length) {
    showWindow({ id: args.id || `${view}-${slug(args.title || 'result')}`, title: args.title, source: args.source, sections: args.sections, text: args.text });
    // The view now holds a report, so the "ask for research" note has done its job and
    // must not sit behind the window claiming the view is still empty.
    if (meta.type === 'research') document.querySelector('.research-layer .research-empty')?.remove();
  }

  // A render can take a frame even when it is not async (the map builds its DOM and
  // starts the engine): poll briefly for the postcondition rather than reading a
  // half-built workspace once.
  for (let i = 0; i < 30 && !viewState(view).open; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  const after = viewState(view);
  if (!after.open) {
    throw fail('not_supported', `the ${view} view did not render`);
  }
  if (!after.modeMatches) {
    // A 3D request that produced a 2D map is a failed postcondition, not a success
    // with a changing title (F04).
    throw fail('not_supported', `the ${view} view did not switch to ${meta.mode}`);
  }
  // Camera precedence (CONTRACTS-v82 §1.4): what the call asked for wins over the
  // place the previous surface was showing. The old rule always restored `previous`
  // after a 2D -> 3D switch, which threw away the coordinates the caller had just
  // given — that is the "openView resets the camera" bug.
  let camera = null;
  if (meta.type === 'map') {
    camera = resolveCamera(args, previous);
    mapNavigate({ lat: camera.lat, lon: camera.lon, zoom: camera.zoom, pitch: camera.pitch, bearing: camera.bearing, mode: meta.mode || camera.mode });
  }
  // A view that *is* a map layer turns that layer on, so the id means what it says.
  let layerState = null;
  if (meta.layer) {
    try {
      layerState = mapLayer({ layer: meta.layer, on: true });
    } catch (error) {
      throw fail(error?.code || 'not_supported', String(error?.message || error));
    }
  }
  const node = viewState(view).node;
  const windowId = node?.id || view;
  const rev = noteOpen(view, { status: 'ready', id: windowId, mode: meta.mode });
  return {
    view,
    id: windowId.replace(/^w-/, ''),
    window_id: windowId,
    opened: true,
    focused: frontMostNode() === node,
    status: 'ready',
    state_revision: rev,
    ...(meta.type === 'map' ? { effective: effectiveCamera(), camera_source: camera?.source } : {}),
    ...(layerState ? { layer: layerState } : {}),
  };
}

/** The current camera of the live surface, or null when no map is mounted. */
function liveCamera() {
  const geo = window.activeGeo;
  if (!geo || geo.dead) return null;
  return {
    lat: Number(geo.lat), lon: Number(geo.lon), zoom: Number(geo.z),
    pitch: Number(geo.pitch), bearing: Number(geo.bearing),
    mode: geo.mode3d ? '3d' : '2d',
  };
}

/**
 * The camera an `open` should land on, and where it came from.
 * request > previous surface > store's last camera > default. Only fields the caller
 * actually sent override the base, so `{lat, lon}` alone still keeps the old zoom.
 */
function resolveCamera(args = {}, previous = null) {
  const given = (key) => args[key] !== undefined && args[key] !== null && args[key] !== '';
  const num = (key) => (given(key) && Number.isFinite(Number(args[key])) ? Number(args[key]) : undefined);
  const points = given('lat') && given('lon')
    && Number.isFinite(Number(args.lat)) && Number.isFinite(Number(args.lon));
  const stored = typeof snapshot === 'function' ? snapshot()?.camera : null;
  const base = points ? { lat: Number(args.lat), lon: Number(args.lon) }
    : previous || (stored && Number.isFinite(Number(stored.lat)) ? stored : null);
  const source = points ? 'request' : previous ? 'previous' : base ? 'store' : 'default';
  const fallback = base || { lat: 52.3676, lon: 4.9041, zoom: 11, pitch: 0, bearing: 0, mode: '2d' };
  return {
    lat: Number(fallback.lat),
    lon: Number(fallback.lon),
    zoom: num('zoom') ?? Number(fallback.zoom ?? 11),
    pitch: num('pitch') ?? Number(fallback.pitch ?? (args.mode === '3d' ? 55 : 0)),
    bearing: num('bearing') ?? Number(fallback.bearing ?? (args.mode === '3d' ? -25 : 0)),
    mode: given('mode') ? String(args.mode) : (args.mode || fallback.mode || undefined),
    source,
  };
}

function effectiveCamera() {
  const geo = window.activeGeo;
  if (!geo || geo.dead) return null;
  return {
    lat: Number(geo.lat), lon: Number(geo.lon), zoom: Number(geo.z),
    pitch: Number(geo.pitch), bearing: Number(geo.bearing),
    mode: geo.mode3d ? '3d' : '2d',
  };
}

function hasCameraArgs(args = {}) {
  return ['lat', 'lon', 'zoom', 'pitch', 'bearing', 'mode'].some((key) => args[key] !== undefined && args[key] !== null && args[key] !== '');
}

function passMapCamera(args) {
  if (!hasCameraArgs(args)) return;
  const camera = resolveCamera(args, liveCamera());
  mapNavigate({ lat: camera.lat, lon: camera.lon, zoom: camera.zoom, pitch: camera.pitch, bearing: camera.bearing, mode: camera.mode });
}

function closeView(args = {}) {
  const view = args.view_id || args.view ? String(args.view_id || args.view).toLowerCase() : '';
  const byId = args.window_id ? windowById(args.window_id) : null;
  if (!view && !byId) {
    const all = windows();
    all.forEach((element) => element.remove());
    if (typeof ui().clear === 'function') ui().clear();
    const rev = noteClose('*', { status: 'closed', closed: all.length });
    return { closed: all.map((element) => element.id.replace(/^w-/, '')), status: 'closed', state_revision: rev };
  }
  if (!view) {
    const id = byId.id.replace(/^w-/, '');
    byId.remove();
    const rev = noteClose(id, { status: 'closed' });
    return { closed: [id], window_id: byId.id, status: 'closed', state_revision: rev };
  }
  const meta = VIEWS[view];
  if (meta && meta.fullBleed) {
    const node = surfaceFor(view);
    if (!node) {
      // Idempotent, per CONTRACTS §6.2: a close of a closed view is not an error.
      const rev = noteClose(view, { status: 'already_closed' });
      return { closed: [], status: 'already_closed', state_revision: rev };
    }
    // Close the surface, not the workspace: windows opened over it are unrelated
    // saved work and survive a map close (SPEC §4.1, A05).
    disposeSurface({ ...meta, __view: view });
    const rev = noteClose(view, { status: 'closed' });
    return { closed: [view], status: 'closed', state_revision: rev };
  }
  const target = windowForView(view) || windowById(view);
  if (!target) {
    const rev = noteClose(view, { status: 'already_closed' });
    return { closed: [], status: 'already_closed', state_revision: rev };
  }
  const id = target.id.replace(/^w-/, '');
  target.remove();
  const rev = noteClose(view, { status: 'closed', id: target.id });
  return { closed: [id], window_id: target.id, status: 'closed', state_revision: rev };
}

/** Home is a real surface: leave the full-bleed surface, keep saved work. */
function home(args = {}) {
  const preserve = args.preserve_windows === true;
  if (!preserve) closeAllWindows();
  // Dispose every full-bleed surface through its owner, then remove it. Calling
  // the baseline's `clear()` here wiped `work` wholesale, which deleted the very
  // windows `preserve_windows` promises to keep (A05).
  for (const [id, meta] of Object.entries(VIEWS)) {
    if (!meta.fullBleed || id === 'home') continue;
    if (surfaceFor(id)) disposeSurface({ ...meta, __view: id });
  }
  const rev = noteClose('home', { status: 'ready' });
  return { status: 'ready', active_surface: 'home', state_revision: rev, closed: preserve ? [] : windows().map((w) => w.id) };
}

/** What `arrange` can actually move for a view name: its window, or its surface.
 *
 * The map, vision and cloud desktop are full-bleed surfaces inside the workspace, not
 * windows, so `windowForView('map')` is null. Arrange used to drop them and still answer
 * `ok:true, views:[]`, so the screen kept a full-bleed map while the reply said "the map
 * is in the left split now" (B2-021). A surface is placeable: it is absolutely positioned
 * in the workspace, so left/top/width/height move it exactly like a window.
 */
function arrangeTarget(name) {
  const view = String(name || '').toLowerCase();
  const surface = surfaceFor(view);
  if (surface && surface.isConnected) {
    // A research report can be a real `.window`; moving it is fine, but `reset` must
    // close it like one instead of stripping its inline box and leaving it behind.
    return { node: surface, id: view, surface: !surface.classList.contains('window') };
  }
  const node = windowForView(view) || windowById(view);
  // The id a window reports is its own, minus the `w-` prefix: `w-ctx-desk-…` is
  // reported as `ctx-desk-…`, which callers and tests already rely on.
  if (node && node.isConnected) return { node, id: (node.id || view).replace(/^w-/, ''), surface: false };
  return null;
}

/** A placed surface must be told its box changed, or the map keeps drawing at the old
 * size. Windows resize themselves from their CSS box; MapLibre does not. */
function afterArrange(targets) {
  if (!targets.some((target) => target.surface)) return;
  const map = window.activeGeo?.live;
  if (map && typeof map.resize === 'function') {
    try { map.resize(); } catch { /* mid-rebuild: the next frame resizes it */ }
  }
  try { window.dispatchEvent(new Event('resize')); } catch { /* no window: headless */ }
  // The state is derived from the DOM, so moving a surface changes what `ui.state.get`
  // must answer. Without this bump the revision stands still and a caller that reads the
  // state after arranging sees the surface where it used to be.
  try { bump('arrange'); } catch { /* state store not installed */ }
}

/** Every placeable surface on screen, by the view name a caller would use for it. */
function openSurfaces() {
  const found = [];
  for (const [name, meta] of Object.entries(VIEWS)) {
    if (!meta.fullBleed && meta.type !== 'research') continue;
    if (name === 'home') continue;
    // `map3d`, `flights`, `satellites` and `ships` are the same `.mapview`: one surface,
    // named once, so a grid cannot try to place it four times.
    if (found.some((entry) => entry.node === surfaceFor(name))) continue;
    const target = arrangeTarget(name);
    if (target) found.push(target);
  }
  return found;
}

function arrange(args = {}) {
  const layout = String(args.layout || 'grid').toLowerCase();
  if (!LAYOUTS.includes(layout)) {
    throw fail('invalid_arguments', `layout must be one of ${LAYOUTS.join(', ')}`);
  }
  const named = Array.isArray(args.views) && args.views.length > 0;
  const requested = named ? args.views.map((name) => String(name).toLowerCase()) : [];
  // A named view answers to the name it was asked by, not to the element it landed in.
  // Asking for `weather` resolves to `w-weatherprofile`, and reporting that id back made
  // the ack look like it had dropped `weather` and placed something else (B2-049).
  const targets = named
    ? requested
      .map((name) => {
        const target = arrangeTarget(name);
        return target ? { ...target, id: name } : null;
      })
      .filter(Boolean)
    : [
      ...windows().map((node) => ({ node, id: (node.id || '').replace(/^w-/, ''), surface: false })),
      // "Arrange them" means everything on screen, so the map, the vision desk and the
      // research layer are part of "them". Targeting only `.window` made a surface
      // placeable when it was named and invisible when the sentence said "them", which
      // asks the user to know which views are secretly a different kind of thing
      // (B2-049: a real 2x2 of four windows, with the map left full bleed).
      ...openSurfaces(),
    ];
  const placed = [...new Set(targets.map((target) => target.id))];
  const missing = requested.filter((name) => !placed.includes(name));

  // Naming a view that is not on screen and then answering `ok:true` is the fake the
  // caller cannot detect: say it is not there instead of arranging around it.
  if (named && !targets.length) {
    throw fail('not_supported', `${requested.join(', ')} ${requested.length > 1 ? 'are' : 'is'} not on screen, so there is nothing to arrange`);
  }
  // Nothing open is not a successful arrangement. Answering `ok:true` with an empty
  // list here is what let B1-005 pass while the screen did not change at all.
  if (!targets.length) {
    throw fail('not_supported', 'nothing is open to arrange');
  }
  const response = (extra = {}) => ({ layout, views: placed, ...(missing.length ? { missing } : {}), ...extra });

  if (layout === 'reset') {
    // Reset means "put the open things back the way they start", not "close them".
    // Removing each target made a reset followed by "focus document" impossible: the
    // document it asked for had just been closed by the reset (B2-050).
    const cleared = [];
    targets.forEach((target) => {
      ['left', 'top', 'width', 'height', 'right', 'bottom'].forEach((prop) => { target.node.style[prop] = ''; });
      cleared.push(target.id);
    });
    // Surfaces return to their shipped full-bleed rule on their own; windows get the
    // baseline arrangement, which is what "reset the layout" means to a user.
    if (targets.some((target) => !target.surface) && typeof window.j18arrange === 'function') {
      window.j18arrange();
    }
    afterArrange(targets);
    return response({ views: cleared });
  }

  const placement = (element, left, top, width, height) => {
    element.style.left = `${left}%`;
    element.style.top = `${top}%`;
    element.style.width = `${width}%`;
    element.style.height = `${height}%`;
    element.style.right = 'auto';
    element.style.bottom = 'auto';
  };

  // The baseline already lays windows out in percentages of the workspace; reuse it so
  // the result matches the "Arrange windows" button, then fit any surface beside them.
  if (layout === 'grid' && typeof window.j18arrange === 'function' && !targets.some((target) => target.surface)) {
    window.j18arrange();
    afterArrange(targets);
    return response();
  }

  const all = targets.map((target) => target.node);
  if (layout === 'focus') {
    all.forEach((element, index) => (index === 0 ? placement(element, 6, 8, 76, 78) : placement(element, 12 + index * 3, 14 + index * 3, 60, 60)));
  } else if (layout === 'split-left') {
    placement(all[0], 2, 8, 48, 80);
    all.slice(1).forEach((element, index) => placement(element, 52, 8 + index * 22, 46, 20));
  } else if (layout === 'split-right') {
    placement(all[0], 50, 8, 48, 80);
    all.slice(1).forEach((element, index) => placement(element, 2, 8 + index * 22, 46, 20));
  } else if (layout === 'stack') {
    all.forEach((element, index) => placement(element, 30 + index * 2, 10 + index * 6, 46, 60));
  } else {
    // grid with no baseline helper: two columns, row by row.
    const columns = all.length > 1 ? 2 : 1;
    const rows = Math.ceil(all.length / columns);
    all.forEach((element, index) => placement(element, (index % columns) * 100 / columns + 1, Math.floor(index / columns) * 100 / rows + 1, 100 / columns - 2, 100 / rows - 2));
  }
  windows().forEach((element) => (element.style.zIndex = String(++window.__jrZ || (window.__jrZ = 10))));
  // "focus" has to mean the named view is in front, not merely the largest box: the
  // ack says which view it focused, so the stack has to agree with the sentence. A
  // research layer sits at z-index 6, below the windows, so without this the focused
  // report stayed behind them (B2-020). 55 is above windows and below the dock (70).
  let focused = null;
  if (layout === 'focus') {
    focused = targets[0].id;
    targets[0].node.style.zIndex = '55';
  }
  afterArrange(targets);
  return response(focused ? { focused } : {});
}

function showWindow(args = {}) {
  const id = slug(args.id);
  if (!id) throw fail('invalid_arguments', 'a window needs an id');
  const existed = Boolean(windowById(id));
  const receive = ui().receive;
  if (typeof receive !== 'function') throw fail('not_supported', 'the UI engine cannot render windows');
  receive({
    type: 'window.show',
    payload: {
      id,
      title: String(args.title || 'Result').slice(0, 100),
      source: String(args.source || 'JARVIS').slice(0, 60),
      sections: Array.isArray(args.sections) ? args.sections : [],
      text: args.text ? String(args.text).slice(0, 4000) : undefined,
    },
  });
  return { id, created: !existed };
}

function mapNavigate(args = {}) {
  const lat = Number(args.lat);
  const lon = Number(args.lon);
  if (!Number.isFinite(lat) || !Number.isFinite(lon)) throw fail('invalid_arguments', 'lat and lon must be numbers');
  const zoom = Math.min(19, Math.max(1, Number(args.zoom) || 12));
  const mode = args.mode === '3d' ? '3d' : args.mode === '2d' ? '2d' : null;
  const before = mapMode();

  // A mode change is a real transition, not a label: rebuild through the same hook
  // the menu uses, then apply the camera to the new instance (F04/A04).
  if (mode && before && mode !== before) {
    const hook = ui()[mode === '3d' ? 'show3DMap' : 'showMap'];
    if (typeof hook !== 'function') throw fail('not_supported', `this build has no ${mode} map`);
    hook();
  }
  const receive = ui().receive;
  if (typeof receive !== 'function') throw fail('not_supported', 'the map hooks are not loaded');
  const pitch = Number.isFinite(Number(args.pitch)) ? Number(args.pitch) : mode === '3d' ? 55 : 0;
  const bearing = Number.isFinite(Number(args.bearing)) ? Number(args.bearing) : mode === '3d' ? -25 : 0;
  receive({ type: 'map.navigate', payload: { lat, lon, zoom, pitch, bearing, mode } });
  setCamera({ lat, lon, zoom, pitch, bearing, mode: mode || mapMode() || before });
  return {
    lat, lon, zoom,
    mode: mapMode() || mode || before,
    effective_camera: effectiveCamera(),
    status: 'ready',
    state_revision: revision(),
  };
}

function mapLayer(args = {}) {
  const layer = String(args.layer || '').toLowerCase();
  if (!(layer in LAYERS)) throw fail('invalid_arguments', `layer must be one of ${Object.keys(LAYERS).join(', ')}`);
  const on = args.on !== false;
  const key = LAYERS[layer];

  if (key === 'aircraft') {
    const setFlights = ui().setFlights;
    if (typeof setFlights !== 'function') throw fail('not_supported', 'the flight layer is not in this build');
    setFlights(on, 'live');
    // The layer can be on with no aircraft yet, or with the feed refusing. Say which,
    // with a count, instead of returning a bare `on: true` that reads as "planes are
    // there" — the old behaviour also made the layer look fine while the feed was dead.
    const geo = window.activeGeo;
    const flight = geo?.flight;
    const status = String(flight?.status || '');
    const count = Array.isArray(flight?.aircraft) ? flight.aircraft.length : 0;
    const unavailable = !flight || /UNAVAILABLE|BLOCKED|ERROR/i.test(status);
    return {
      layer,
      on,
      aircraft: count,
      note: unavailable
        ? 'the flight feed is unavailable; the layer is on and will fill when it returns'
        : count
          ? `${count} aircraft on the layer`
          : 'the layer is on and waiting for the first reports',
    };
  }

  // Layers the map draws itself: the map exposes `setLayer` (its own panel toggle),
  // and `satellites` is the `orbit` layer there — `execute('satellites')` has no
  // branch and used to do nothing, which is why the map never said ORBIT.
  const MAP_LAYER_ID = { satellites: 'orbit', 'weather-radar': 'radar', ships: 'maritime' };
  const mapId = MAP_LAYER_ID[layer];
  const geo = window.activeGeo;
  if (mapId && typeof geo?.setLayer === 'function') {
    geo.setLayer(mapId, on);
    return { layer, on, note: `map layer ${mapId} ${on ? 'on' : 'off'}` };
  }

  if (typeof ui().execute === 'function') {
    ui().execute(`${on ? '' : 'hide '}${key}`);
    return { layer, on };
  }
  throw fail('not_supported', 'layer toggles are not available');
}

function trackFlight(args = {}) {
  const mode = String(args.mode || 'chase').toLowerCase();
  if (!['chase', 'orbit', 'cockpit', 'stop'].includes(mode)) {
    throw fail('invalid_arguments', 'mode must be chase, orbit, cockpit or stop');
  }
  const flight = window.activeGeo?.flight;
  if (mode === 'stop') {
    if (typeof flight?.stopFollow === 'function') flight.stopFollow();
    else if (typeof window.stopFollow === 'function') window.stopFollow();
    return { mode, target: null };
  }
  const target = String(args.callsign || args.icao24 || '').trim().toUpperCase();
  if (!target) throw fail('invalid_arguments', 'a callsign or icao24 is required to track a flight');
  if (!flight) {
    if (typeof ui().execute === 'function') ui().execute('air traffic');
    throw fail('invalid_arguments', "I can't find that flight right now");
  }
  const find = flight.find || flight.lookup || flight.search;
  const hit = typeof find === 'function' ? find.call(flight, target) : null;
  if (!hit) throw fail('invalid_arguments', "I can't find that flight right now");
  if (typeof flight.follow === 'function') flight.follow(hit, mode);
  else if (typeof flight.focus === 'function') flight.focus(hit);
  return { mode, target };
}

function setTheme(args = {}) {
  const theme = String(args.theme || '').toLowerCase();
  if (!['jarvis', 'rose'].includes(theme)) throw fail('invalid_arguments', "theme must be 'jarvis' or 'rose'");
  const fn = ui().setTheme;
  if (typeof fn !== 'function') throw fail('not_supported', 'theme switching is not loaded');
  fn(theme);
  // Ack what was applied, not what was asked for.
  const applied = document.body.classList.contains('rose') ? 'rose' : 'jarvis';
  return { theme: applied };
}

function notify(args = {}) {
  const text = String(args.text || '').slice(0, 200);
  if (!text) throw fail('invalid_arguments', 'notification text is empty');
  const level = ['info', 'success', 'warning', 'error'].includes(args.level) ? args.level : 'info';
  const receive = ui().receive;
  if (typeof receive === 'function') receive({ type: 'notification', payload: { text, level } });
  else if (typeof window.notify === 'function') window.notify(text);
  document.dispatchEvent(new CustomEvent('jarvis:toast', { detail: { text, kind: level } }));
  return { shown: true };
}

async function screenshotApp(args = {}) {
  // The shell gives an exact crop of this window (capture_app_window), which is the
  // honest picture of "what Jarvis drew". The full-screen capture is the fallback;
  // with neither, say so instead of returning a blank frame.
  const maxWidth = Math.min(1920, Math.max(320, Number(args.max_width) || 1280));
  let base64 = '';
  let width = maxWidth;
  let height = Math.round(maxWidth * 0.5625);
  try {
    const app = await window.__jarvisCaptureApp?.();
    if (app?.base64) {
      base64 = app.base64;
      width = app.width || width;
      height = app.height || height;
    }
  } catch {
    /* fall through */
  }
  if (!base64) {
    const capture = window.__jarvisCapture;
    if (typeof capture !== 'function') {
      throw fail('not_supported', 'screen capture needs the desktop shell');
    }
    const shot = await capture();
    base64 = shot?.jpegBase64 || shot?.pngBase64;
    width = shot?.width || width;
    height = shot?.height || height;
  }
  if (!base64) throw fail('not_supported', 'the shell returned no image');
  // 256 KB cap on the frame: drop quality by re-encoding in the page until it fits.
  let image = base64;
  if (args.view && image.length * 0.75 > 256 * 1024) {
    const shrunk = await shrink(image, maxWidth);
    image = shrunk.base64;
    width = shrunk.width;
    height = shrunk.height;
  }
  if (image.length * 0.75 > 256 * 1024) {
    throw fail('not_supported', 'the capture is too large for one frame');
  }
  return { width, height, bytes: Math.round(image.length * 0.75), image };
}

function shrink(base64, maxWidth) {
  return new Promise((resolve) => {
    const img = new Image();
    img.onload = () => {
      const scale = Math.min(1, maxWidth / img.width);
      const canvas = document.createElement('canvas');
      canvas.width = Math.round(img.width * scale);
      canvas.height = Math.round(img.height * scale);
      canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
      const data = canvas.toDataURL('image/jpeg', 0.7).split(',')[1] || base64;
      resolve({ base64: data, width: canvas.width, height: canvas.height });
    };
    img.onerror = () => resolve({ base64, width: img.width || maxWidth, height: img.height || 0 });
    img.src = `data:image/jpeg;base64,${base64}`;
  });
}

// ------------------------------------------------------- flight / FlightRadar

// V8.2 §1.3. These read the layer's own aircraft array (what is drawn), never a
// second interpretation of the feed, and every action goes through the path the
// FlightRadar panel uses, so a voice command and a click cannot disagree.
function flightLayer() {
  const layer = window.activeGeo && !window.activeGeo.dead ? window.activeGeo.flight : null;
  return layer && typeof layer.getReports === 'function' ? layer : null;
}

async function ensureFlightLayer(args = {}) {
  let layer = flightLayer();
  if (layer && (layer.enabled || args.open === false)) return layer;
  if (!viewState('map').open) await openView({ view: 'map' });
  layer = flightLayer();
  if (!layer) throw fail('not_supported', 'the flight layer is not in this build');
  if (!layer.enabled) layer.enable(true);
  // The first feed report is not instant; wait for a frame rather than reporting
  // an empty layer as "no aircraft". BUG-05: this wait used to run for 4 s, which
  // is the whole deadline the server gives `ui.flight.select`, so the answer never
  // made it back ("not safe to retry"). The wait is now a budget inside the call:
  // an empty feed answers with the feed's own status instead of hanging.
  const deadline = Date.now() + (Number(args.wait_ms) > 0 ? Number(args.wait_ms) : 1200);
  while (Date.now() < deadline && !layer.aircraft.length && !/UNAVAILABLE|BLOCKED|ERROR|OFF|DISABLED/i.test(layer.status || '')) {
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  return layer;
}

// A dead feed is not one thing, and calling every one of them
// `upstream_unavailable` is how a 404 on the client's own origin was read as an
// internet outage for a whole night and four release rows (BUG-27).
// The layer's own status line is kept verbatim, because it names the path and the
// code; only the classification is decided here:
//   429                              -> upstream_rate_limited
//   5xx, timeout, abort, offline     -> upstream_unavailable
//   4xx (a route this client asked)  -> client_unavailable, with the path in detail
// Anything unrecognised stays upstream_unavailable but carries the raw status.
function feedError(status, layer) {
  const text = String(status || '').replace(/\s+/g, ' ').trim().slice(0, 200);
  const http = Number((text.match(/HTTP\s+(\d{3})/) || [])[1]);
  const rate = http === 429 || /rate.?limit/i.test(text);
  const transport = !http || http >= 500 || /timeout|timed out|abort|offline|network|failed to fetch/i.test(text);
  const code = rate ? 'upstream_rate_limited' : transport ? 'upstream_unavailable' : 'client_unavailable';
  const error = fail(code, text || 'the flight feed is unavailable');
  error.detail = {
    feed_status: text,
    path: '/api/flights',
    http: Number.isFinite(http) ? http : null,
    enabled: Boolean(layer && layer.enabled),
    source: window.__jarvisFlightFallback?.source || 'bridge',
  };
  return error;
}

function normalizedFlightRow(layer, row) {
  const position = layer.position ? layer.position(row) : { lat: row.lat, lon: row.lon };
  return {
    callsign: row.call || row.id,
    icao24: row.id,
    type: row.type || null,
    registration: row.reg || null,
    altitude_ft: Number.isFinite(row.alt) ? Math.round(row.alt) : null,
    ground_speed_kt: Number.isFinite(row.speed) ? Math.round(row.speed) : null,
    track_deg: Number.isFinite(row.track) ? Math.round(row.track) : null,
    lat: position ? Number(position.lat.toFixed(4)) : null,
    lon: position ? Number(position.lon.toFixed(4)) : null,
    on_ground: Boolean(row.ground),
    observed_s: Number.isFinite(row.fix) ? Math.max(0, Math.round((Date.now() - row.fix) / 1000)) : null,
    on_screen: onScreen(position),
  };
}

/** Is this point inside the live map viewport? Null when no map is mounted. */
function onScreen(position) {
  if (!position) return false;
  const geo = window.activeGeo;
  if (!geo || geo.dead) return false;
  const map = geo.live;
  if (geo.ready && map && typeof map.getBounds === 'function') {
    try {
      const bounds = map.getBounds();
      const inLat = position.lat >= bounds.getSouth() && position.lat <= bounds.getNorth();
      const span = Math.abs(bounds.getEast() - bounds.getWest());
      const inLon = span >= 360
        || (position.lon >= Math.min(bounds.getWest(), bounds.getEast())
          && position.lon <= Math.max(bounds.getWest(), bounds.getEast()));
      return inLat && inLon;
    } catch {
      /* fall through to the radius estimate */
    }
  }
  const lat = Number(geo.lat);
  const lon = Number(geo.lon);
  if (!Number.isFinite(lat) || !Number.isFinite(lon)) return false;
  const dLat = Math.abs(position.lat - lat) * 60;
  const dLon = Math.abs(((position.lon - lon + 540) % 360) - 180) * 60 * Math.cos((lat * Math.PI) / 180);
  return Math.hypot(dLat, dLon) < 400;
}

function matchesFilter(row, filter = {}) {
  if (filter.callsign) {
    const wanted = String(filter.callsign).toUpperCase();
    if (!String(row.callsign).toUpperCase().includes(wanted) && !String(row.icao24).toUpperCase().includes(wanted)) return false;
  }
  if (filter.type && String(row.type || '').toUpperCase() !== String(filter.type).toUpperCase()) return false;
  if (filter.min_altitude !== undefined && !(Number(row.altitude_ft) >= Number(filter.min_altitude))) return false;
  if (filter.max_altitude !== undefined && !(Number(row.altitude_ft) <= Number(filter.max_altitude))) return false;
  return true;
}

async function flightList(args = {}) {
  const layer = await ensureFlightLayer(args);
  const limit = Math.min(200, Math.max(1, Number(args.limit) || 25));
  const filter = args.filter && typeof args.filter === 'object' ? args.filter : {};
  // `bound_to_view` is the server's way of asking for what is on the map, not
  // what the feed knows: the row already carries `on_screen`, so the same
  // answer the map draws is the one the filter uses.
  const rows = layer.aircraft
    .map((row) => normalizedFlightRow(layer, row))
    .filter((row) => matchesFilter(row, filter))
    .filter((row) => filter.bound_to_view !== true || row.on_screen);
  const status = String(layer.status || '');
  if (!layer.aircraft.length && /UNAVAILABLE|BLOCKED|ERROR/i.test(status)) {
    throw feedError(status, layer);
  }
  return {
    count: rows.length,
    total: layer.aircraft.length,
    source: status.slice(0, 120) || 'LIVE / regional feed',
    observed_at: Math.round(Date.now() / 1000),
    following: Boolean(layer.following),
    aircraft: rows.slice(0, limit),
    truncated: rows.length > limit,
    filter,
  };
}

async function flightSelect(args = {}) {
  const layer = await ensureFlightLayer(args);
  const needle = String(args.callsign || args.icao24 || '').trim();
  if (!needle) throw fail('invalid_arguments', 'a callsign or icao24 is required');
  const hit = layer.find(needle);
  if (!hit) {
    const status = String(layer.status || '').slice(0, 120);
    // An empty layer because the feed is off is not the user's typo: name the
    // feed, so the reply is "the feed is unavailable" and not "no such flight".
    if (!layer.aircraft.length) {
      throw feedError(status || 'the flight layer has no aircraft yet', layer);
    }
    throw fail('invalid_arguments', `no loaded aircraft matches '${needle}'`);
  }
  const mode = String(args.follow || 'none').toLowerCase();
  layer.select(hit);
  let following = false;
  if (mode === 'none') {
    layer.follow(false);
  } else {
    if (!['chase', 'orbit', 'cockpit'].includes(mode)) throw fail('invalid_arguments', 'follow must be chase, orbit, cockpit or none');
    following = layer.follow(true) === true;
  }
  return { callsign: hit.call, icao24: hit.id, selected: true, follow: mode, following };
}

async function flightCamera(args = {}) {
  const layer = await ensureFlightLayer(args);
  const needle = String(args.callsign || args.icao24 || '').trim();
  if (!needle) throw fail('invalid_arguments', 'a callsign or icao24 is required');
  const hit = layer.find(needle);
  if (!hit) throw fail('invalid_arguments', `no loaded aircraft matches '${needle}'`);
  const position = layer.position(hit) || { lat: hit.lat, lon: hit.lon };
  const view = args.view === 'map3d' ? 'map3d' : 'map';
  const range = Number(args.range_nm);
  // 40 NM at the equator is roughly zoom 9; scale so a requested range is honoured.
  const zoom = Number.isFinite(Number(args.zoom))
    ? Math.min(19, Math.max(1, Number(args.zoom)))
    : Math.min(13, Math.max(3, Math.round(9 - Math.log2(Math.max(1, Number.isFinite(range) ? range : 40) / 40))));
  await openView({ view, lat: position.lat, lon: position.lon, zoom });
  layer.select(hit);
  return {
    callsign: hit.call,
    icao24: hit.id,
    view,
    range_nm: Number.isFinite(range) ? range : 40,
    effective_camera: effectiveCamera(),
    state_revision: revision(),
  };
}

function flightFilter(args = {}) {
  const layer = flightLayer();
  if (!layer) throw fail('not_supported', 'the flight layer is not open');
  const search = document.querySelector('.flight-search');
  if (!search) throw fail('not_supported', 'the flight panel has no search field in this build');
  if (args.clear === true) {
    search.value = '';
  } else {
    const parts = [];
    if (args.callsign) parts.push(String(args.callsign));
    if (args.type) parts.push(String(args.type));
    search.value = parts.join(' ');
  }
  // Drive the panel's own handler, so the list and the count are the panel's.
  search.dispatchEvent(new Event('input', { bubbles: true }));
  const countText = document.querySelector('.flight-search-count')?.textContent || '';
  const match = /(\d+)\s+match/i.exec(countText);
  const callsign = search.value;
  const altitudeFilter = args.min_altitude !== undefined || args.max_altitude !== undefined;
  const rows = layer.aircraft
    .map((row) => normalizedFlightRow(layer, row))
    .filter((row) => matchesFilter(row, {
      callsign: args.callsign,
      type: args.type,
      min_altitude: args.min_altitude,
      max_altitude: args.max_altitude,
    }));
  return {
    filter: { callsign: args.callsign || null, type: args.type || null, min_altitude: args.min_altitude ?? null, max_altitude: args.max_altitude ?? null },
    panel_query: callsign,
    panel_matches: match ? Number(match[1]) : null,
    matching_aircraft: rows.length,
    altitude_filtered: altitudeFilter ? rows.slice(0, 50) : undefined,
    cleared: args.clear === true,
  };
}

// ------------------------------------------------------------------ dispatch

// Two tools outside the ten, because the desk and screen windows are things a
// human can click and Jarvis should be able to open too. The server will not
// offer them until its enum includes them; they exist so the UI is not the only
// way in, and so E2E runs can drive them.
function deskView(args = {}) {
  const target = window.__jarvisDesk;
  if (!target) throw fail('not_supported', 'the desk view is not available in this build');
  return target.toggle(args.on !== false);
}

function screenView(args = {}) {
  const target = window.__jarvisScreen;
  if (!target) throw fail('not_supported', 'the screen view is not available in this build');
  return target.toggle(args.on !== false);
}

/** 8.2 §7: what the local model currently sees in Deskview.
 *
 * The live loop already runs at ~4 Hz while the toggle is on, so a question
 * answers from the newest frame (and says how old it is). With the loop off this
 * runs one inference on demand instead of making the model answer from nothing.
 * No frame is uploaded and no paid vision call is made either way.
 */
async function objectsDetect(args = {}) {
  const root = document.querySelector('#workspace') || document.body;
  const scene = window.JarvisDesk?.activeDesk?.(root);
  if (!scene?.el?.isConnected) {
    throw fail('not_supported', 'The desk view is closed, so there is no camera to look through.');
  }
  if (typeof scene.objects !== 'function') {
    throw fail('not_supported', 'This build has no local detector.');
  }
  // Ohms contract §2: {min_score 0..1, max 1..20}. A model asking for "people
  // above 70%" must get that, not everything the detector saw.
  const minScore = Math.max(0, Math.min(1, Number(args.min_score) || 0));
  const max = Math.max(1, Math.min(20, Math.round(Number(args.max) || 10)));
  const shape = (objects) => objects
    .filter((object) => Number(object.confidence) >= minScore)
    .slice(0, max);
  const current = scene.objects();
  if (current?.running && Number.isFinite(current.age_ms) && current.age_ms < 1500) {
    const objects = shape(current.objects);
    return {
      source: 'desk', live: true, age_ms: current.age_ms, model: current.model,
      objects, count: objects.length,
      width: current.width, height: current.height,
    };
  }
  const once = await scene.detectNow();
  if (!once) {
    throw fail('not_supported', 'The desk view is showing the screen, not the camera.');
  }
  const objects = shape(once.objects);
  return {
    source: 'desk', live: false, age_ms: 0, ms: once.ms, model: once.model,
    objects, count: objects.length,
    width: once.width, height: once.height,
  };
}

function annotateTool(fn) {
  return (args = {}) => {
    try {
      return fn(args);
    } catch (error) {
      const message = String(error?.message || error);
      if (/not open|no feed|not the current frame|non-empty|finite|normalized|needs the frame_id|none of the regions/i.test(message)) {
        throw fail(/not open|no feed/i.test(message) ? 'not_supported' : 'invalid_arguments', message);
      }
      throw fail('client_unavailable', message);
    }
  };
}

/** `system.stats` is delegated to the client by the server (capability `system`):
 *  "how busy is my PC" must be this machine's numbers, not the server's. Without
 *  this entry the tool answered `client_unavailable` on every build, which is why
 *  B1-023/B1-024 could not pass however the router ranked them. */
async function systemStats() {
  const api = window.__TAURI_INTERNALS__ || window.__TAURI__ || {};
  const invoke = api.invoke || api.core?.invoke;
  if (typeof invoke !== 'function') {
    throw fail('not_supported', 'system stats need the desktop shell; this window has no native bridge');
  }
  let raw;
  try {
    raw = await invoke.call(api.core || api, 'system_stats', {});
  } catch (error) {
    throw fail('client_unavailable', String(error?.message || error).slice(0, 160));
  }
  if (!raw || typeof raw !== 'object') throw fail('client_unavailable', 'the shell returned no stats');
  const percent = (value) => (Number.isFinite(Number(value)) ? Math.max(0, Math.min(100, Math.round(Number(value)))) : null);
  return {
    cpu_percent: percent(raw.cpu_percent),
    mem_used_mb: Number(raw.mem_used_mb) || null,
    mem_total_mb: Number(raw.mem_total_mb) || null,
    mem_percent: Number(raw.mem_total_mb) > 0
      ? Math.round((Number(raw.mem_used_mb) / Number(raw.mem_total_mb)) * 100)
      : null,
    swap_used_mb: Number(raw.swap_used_mb) || 0,
    load1: Number.isFinite(Number(raw.load1)) ? Number(raw.load1) : null,
    host: raw.host || null,
    os: raw.os || null,
    gpu: raw.gpu || null,
    // Stated, not glossed: a missing GPU number is a limit of this build.
    gpu_note: raw.gpu_note || null,
    sampled_ms: Number(raw.sampled_ms) || null,
  };
}

const TABLE = {
  // Not a ui.* tool: the server asks for one frame when vision.desk/vision.screen
  // needs eyes. Same frame, same rules (one per call, <=256 KB).
  'vision.frame': (args) => captureFrame(args),
  // 8.2 §7 local detection: the server-side adapter of the same name delegates
  // down this entry. Answers in one inference (~300 ms) or from the live loop.
  'vision.objects.detect': (args) => objectsDetect(args),
  'ui.desk_view': deskView,
  'ui.screen_view': screenView,
  // V8.1 canonical lifecycle (CONTRACTS §6.2). The 8.0 names below stay as adapters
  // onto these four, so an old server keeps working and a new one sees postconditions.
  'ui.state.get': () => snapshot(),
  'ui.view.open': openView,
  'ui.view.close': closeView,
  'ui.home': home,
  'ui.map.camera.set': mapNavigate,
  'ui.open_view': openView,
  'ui.close_view': closeView,
  'ui.arrange': arrange,
  'ui.show_window': showWindow,
  'ui.map_navigate': mapNavigate,
  'ui.map_layer': mapLayer,
  'ui.track_flight': trackFlight,
  'ui.flight.list': flightList,
  'ui.flight.select': flightSelect,
  'ui.flight.camera': flightCamera,
  'ui.flight.filter': flightFilter,
  'ui.set_theme': setTheme,
  'ui.notify': notify,
  // Delegated client tool (capability `system`), not a ui.* view tool.
  'system.stats': systemStats,
  // The server's model-facing `ui.screenshot_app` delegates down this exact name
  // to get a frame, then hashes the image and issues the frame id itself (CONTRACTS
  // §6.2). Without this entry the capture path answers
  // not_supported and F12 has no picture. The id is never computed here.
  'ui.screenshot_app': screenshotApp,

  // F12 surface overlays (§7). Boxes are normalized source-frame coordinates and
  // every one of them expires; this never invents a box for a semantic-only answer.
  'vision.annotate': annotateTool(annotate),
  'vision.region.highlight': annotateTool(highlight),
  'vision.track.start': annotateTool(trackStart),
  'vision.track.stop': annotateTool(trackStop),
  'vision.annotations.clear': annotateTool(annotationsClear),
};

export const TOOL_NAMES = Object.keys(TABLE);

// Exposed on JarvisUI because the doc (and any future client author) expects
// these wrappers to exist there; the module keeps the implementation.
export function installUiTools() {
  const target = (window.JarvisUI = window.JarvisUI || {});
  Object.assign(target, {
    openView,
    closeView,
    home,
    stateGet: snapshot,
    arrange,
    mapNavigate,
    setLayer: mapLayer,
    trackFlight,
    flightList,
    flightSelect,
    flightCamera,
    flightFilter,
    screenshot: screenshotApp,
  });
}

export async function runTool(name, args = {}, deadlineMs) {
  const handler = TABLE[name];
  if (!handler) {
    throw fail('not_supported', `${name} is not a UI tool`);
  }
  const work = Promise.resolve().then(() => handler(args || {}));
  if (!Number.isFinite(deadlineMs) || deadlineMs <= 0) return work;
  // Answer inside the server's deadline, minus a margin for the socket write.
  const budget = Math.max(250, deadlineMs - 200);
  return Promise.race([
    work,
    new Promise((_, reject) =>
      setTimeout(() => reject(fail('timeout', `${name} did not finish in ${budget} ms`)), budget),
    ),
  ]);
}
