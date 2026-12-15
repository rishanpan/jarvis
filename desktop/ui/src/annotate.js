// V8.1 F12 client half: draw what the model says is in the frame.
//
// Contract: CONTRACTS-v81 §6.2 `ui.vision.annotate` / `vision.region.highlight`
// and SPEC §7. Coordinates are normalized 0..1 in the *source frame*, never CSS
// pixels; the overlay transforms them through object-fit/letterboxing, so a
// portrait camera and a 150 % window land on the same object.
//
// Honesty rules: a box is drawn only for a region that arrived with the frame it
// refers to; when the feed source changes the boxes are dropped (a stale box on a
// new scene is worse than none), and every box expires with its TTL.

const OVERLAY_ID = 'jr-annotation-overlay';

function feed() {
  const node = document.querySelector('.v18-desk .desk-feed');
  return node && node.isConnected ? node : null;
}

function media(node) {
  return node?.querySelector('video, img') || null;
}

function frameId(node = feed()) {
  if (!node) return null;
  if (node.dataset.frameId) return node.dataset.frameId;
  const el = media(node);
  const src = el?.currentSrc || el?.src || '';
  return src ? `src:${src}` : 'reference';
}

function overlay(node) {
  let layer = node.querySelector(`#${OVERLAY_ID}`);
  if (!layer) {
    layer = document.createElement('div');
    layer.id = OVERLAY_ID;
    layer.setAttribute('aria-live', 'polite');
    layer.style.cssText = 'position:absolute;inset:0;pointer-events:none;z-index:4;overflow:hidden';
    node.append(layer);
  }
  return layer;
}

/** Content box of an `object-fit` media inside its element. */
function contentBox(node) {
  const el = media(node);
  const box = node.getBoundingClientRect();
  const naturalW = Number(el?.videoWidth || el?.naturalWidth) || 0;
  const naturalH = Number(el?.videoHeight || el?.naturalHeight) || 0;
  if (!naturalW || !naturalH) return { x: 0, y: 0, w: box.width, h: box.height };
  const style = el ? getComputedStyle(el) : null;
  const fit = style?.objectFit || 'cover';
  const scale = fit === 'contain' ? Math.min(box.width / naturalW, box.height / naturalH)
    : Math.max(box.width / naturalW, box.height / naturalH);
  const w = naturalW * scale;
  const h = naturalH * scale;
  return { x: (box.width - w) / 2, y: (box.height - h) / 2, w, h };
}

function clamp01(value) {
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(0, Math.min(1, n)) : null;
}

function regionBox(node, region) {
  let x = clamp01(region.x);
  const y = clamp01(region.y);
  const w = clamp01(region.w);
  const h = clamp01(region.h);
  if (x === null || y === null || w === null || h === null) return null;
  // A mirrored camera flips the source: the same normalized box has to flip with it,
  // or a "left hand" label lands on the right hand.
  if (region.mirror) x = 1 - (x + w);
  const content = contentBox(node);
  const rawLeft = content.x + x * content.w;
  const rawTop = content.y + y * content.h;
  const rawRight = rawLeft + w * content.w;
  const rawBottom = rawTop + h * content.h;
  // A box may sit partly outside a cover-cropped frame; clamp the *edges* to the
  // visible feed so a label is never drawn off-screen (and the overlay needs no
  // hidden hit area).
  const width = node.clientWidth;
  const height = node.clientHeight;
  const left = Math.max(0, Math.min(width, rawLeft));
  const top = Math.max(0, Math.min(height, rawTop));
  const right = Math.max(left, Math.min(width, rawRight));
  const bottom = Math.max(top, Math.min(height, rawBottom));
  return { left, top, width: Math.max(2, right - left), height: Math.max(2, bottom - top) };
}

const tracked = new Map();

function paint(node, region) {
  const layer = overlay(node);
  const existing = layer.querySelector(`[data-region="${CSS.escape(String(region.id || 'region'))}"]`);
  const box = regionBox(node, region);
  if (!box) return false;
  const item = existing || document.createElement('div');
  item.dataset.region = String(region.id || 'region');
  item.dataset.kind = region.kind || 'box';
  item.style.cssText = [
    'position:absolute',
    `left:${Math.round(box.left)}px`,
    `top:${Math.round(box.top)}px`,
    `width:${Math.round(box.width)}px`,
    `height:${Math.round(box.height)}px`,
    'border:2px solid #55c7ff',
    'box-shadow:0 0 0 1px rgba(3,12,20,.85), 0 0 18px rgba(85,199,255,.35)',
    'border-radius:3px',
  ].join(';');
  if (region.label) {
    const tag = document.createElement('span');
    tag.textContent = `${region.label}${Number.isFinite(region.confidence) ? ` · ${Math.round(region.confidence * 100)}%` : ''}`;
    tag.style.cssText = 'position:absolute;left:0;top:-21px;white-space:nowrap;padding:2px 6px;background:#061523;color:#dff4ff;font:10px Consolas,monospace;border:1px solid #2f6f92';
    item.replaceChildren(tag);
  } else {
    item.replaceChildren();
  }
  if (!existing) layer.append(item);
  return true;
}

function clearRegion(node, id) {
  const layer = node?.querySelector(`#${OVERLAY_ID}`);
  layer?.querySelector(`[data-region="${CSS.escape(String(id))}"]`)?.remove();
}

/** Renders every region of one frame and returns the postcondition. */
export function annotate(args = {}) {
  const node = feed();
  if (!node) throw new Error('Deskview is not open; there is no feed to annotate');
  // Frame ids come from the server's registry (`ui.screenshot_app` / vision tools
  // return one); the client never invents an id and never hashes a URL, because
  // then the 120 s expiry would live on the wrong side of the wire.
  const asked = args.frame_id == null ? '' : String(args.frame_id);
  if (!asked) throw new Error('annotate needs the frame_id returned by ui.screenshot_app or a vision tool');
  const known = node.dataset.frameId || '';
  if (known && asked !== known) {
    throw new Error(`frame_id ${asked} is not the current frame (${known}). Take a new screenshot first.`);
  }
  // The server has already validated this id against its registry; record it so a
  // later call with a superseded id is caught here as well.
  node.dataset.frameId = asked;
  const regions = Array.isArray(args.regions) ? args.regions.slice(0, 32) : [];
  if (!regions.length) throw new Error('regions must be a non-empty list');
  let drawn = 0;
  for (const region of regions) if (paint(node, region)) drawn += 1;
  if (!drawn) throw new Error('none of the regions had finite normalized x, y, w, h in 0..1, so nothing was drawn');
  const ttl = Math.max(500, Math.min(30000, Number(args.ttl_ms) || 8000));
  const ids = regions.map((r) => String(r.id || 'region'));
  setTimeout(() => { for (const id of ids) clearRegion(node, id); }, ttl);
  return { rendered: true, frame_id: asked, count: drawn, ttl_ms: ttl, regions: ids };
}

export function highlight(args = {}) {
  const region = args.region || args;
  const node = feed();
  if (!node) throw new Error('Deskview is not open; there is no feed to annotate');
  if (!paint(node, region)) throw new Error('region needs finite x, y, w, h in 0..1');
  const ttl = Math.max(500, Math.min(30000, Number(args.ttl_ms) || 6000));
  const id = String(region.id || 'highlight');
  setTimeout(() => clearRegion(node, id), ttl);
  return { rendered: true, frame_id: frameId(node), count: 1, regions: [id] };
}

/** A tracker without a detector would be a lie. What this can honestly do is
 *  re-assert the last region against the live feed for its TTL, and stop when the
 *  feed changes; `vision.objects.detect` (server) is what supplies new boxes. */
export function trackStart(args = {}) {
  const node = feed();
  if (!node) throw new Error('Deskview is not open; there is no feed to track');
  const id = String(args.id || args.region?.id || 'track');
  const region = { ...(args.region || args), id };
  clearTrack(id);
  if (!paint(node, region)) throw new Error('track needs a finite normalized region');
  const ttl = Math.max(1000, Math.min(60000, Number(args.ttl_ms) || 15000));
  const started = frameId(node);
  const timer = setInterval(() => {
    if (!node.isConnected) return clearTrack(id);
    if (frameId(node) !== started) return clearTrack(id); // a new scene drops the box
    paint(node, region);
  }, 500);
  const expiry = setTimeout(() => clearTrack(id), ttl);
  tracked.set(id, { timer, expiry, region, frame: started });
  // `started` is an internal source identity for change detection, not a frame id
  // the server issued; report one only when the server gave us one.
  return { rendered: true, tracking: id, frame_id: node.dataset.frameId || null, ttl_ms: ttl };
}

export function trackStop(args = {}) {
  const id = String(args.id || 'track');
  const existed = tracked.has(id);
  clearTrack(id);
  return { rendered: false, tracking: id, stopped: existed };
}

export function annotationsClear() {
  const node = feed();
  for (const id of tracked.keys()) clearTrack(id);
  node?.querySelector(`#${OVERLAY_ID}`)?.replaceChildren();
  return { rendered: false, cleared: true };
}

function clearTrack(id) {
  const entry = tracked.get(id);
  if (entry) { clearInterval(entry.timer); clearTimeout(entry.expiry); }
  tracked.delete(id);
  clearRegion(feed(), id);
}

/** A new camera/screen source invalidates every box: stale geometry is worse than
 *  no geometry. Watches the media element rather than pixels. */
export function installAnnotationGuard() {
  const watch = () => {
    const node = feed();
    if (!node) return;
    if (!node.dataset.jrAnnotateGuard) {
      node.dataset.jrAnnotateGuard = '1';
      const observer = new MutationObserver(() => {
        const el = media(node);
        const src = el?.currentSrc || el?.src || '';
        if (node.dataset.jrAnnotationSource && node.dataset.jrAnnotationSource !== src) {
          annotationsClear();
          // The server id belongs to the old scene too; keeping it would let a
          // stale id paint a new camera.
          delete node.dataset.frameId;
        }
        node.dataset.jrAnnotationSource = src;
      });
      observer.observe(node, { childList: true, subtree: true, attributes: true, attributeFilter: ['src'] });
    }
  };
  watch();
  new MutationObserver(watch).observe(document.body, { childList: true, subtree: true });
}

export default { annotate, highlight, trackStart, trackStop, annotationsClear, installAnnotationGuard };
