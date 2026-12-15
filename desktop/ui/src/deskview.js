import { clampDetectionBox } from './detection-box.js';

import { createDeskDetector } from './detect.js';

const SAVED_DEVICE = 'jarvis.deskCamera';
const controllers = new WeakMap();
export const activeDesk = (root) => controllers.get(root) || null;
// Labels only exist after permission is granted; these are the usual culprits for a
// camera that sits on a desk rather than in a laptop lid.
const DESK_CAMERA = /desk|usb|external|brio|c9\d\d|c920|c930|logitech|elgato|razer kiyo/i;

function stored(key) {
  try {
    return localStorage.getItem(key) || '';
  } catch {
    return '';
  }
}

function remember(key, value) {
  try {
    if (value) localStorage.setItem(key, value);
  } catch {
    /* storage may be blocked; the choice simply is not remembered */
  }
}

export function openDesk({ root, notify = () => {}, icon = () => '', onClose = () => {}, onIdentify = () => {} } = {}) {
  if (!root) throw new Error('Deskview needs a container');
  const active = activeDesk(root);
  if (active?.el.isConnected) return active;
  active?.dispose();

  const el = document.createElement('div');
  el.className = 'v18-desk';
  el.innerHTML = `
    <div class="desk-meta"><span class="desk-mode-mark" aria-hidden="true"></span><span>DESKVIEW</span><span class="desk-detect-badge" data-detect-badge hidden></span><span class="desk-signal" data-label>CONNECTING</span></div>
    <div class="desk-feed">
      <div class="desk-empty" data-empty hidden>
        <strong data-empty-title>No camera found</strong>
        <p data-empty-note>Plug a camera in, or switch to Screen.</p>
        <div class="desk-empty-actions">
          <button class="techbtn" data-retry>Try again</button>
          <button class="techbtn" data-screen-empty>Share screen</button>
        </div>
      </div>
      <canvas></canvas>
      <div class="desk-bracket" aria-hidden="true"></div>
      <div class="desk-detections" aria-label="Detected objects"></div>
    </div>
    <div class="desk-controls v18-tools" id="desk-controls" hidden>
      <button class="techbtn" data-camera>Camera</button>
      <select aria-label="Camera device" data-dev><option value="">Default camera</option></select>
      <button class="techbtn" data-screen>Screen</button>
      <button class="techbtn" data-motion aria-pressed="false" title="Highlight moving regions">Motion</button>
      <button class="techbtn" data-detect aria-pressed="false" title="Box and label objects with a local model; nothing leaves this machine">Detect</button>
      <button class="techbtn" data-snap title="Save the current frame">Snapshot</button>

    </div>
    <div class="desk-readout">
      <div class="desk-result-status" id="jr-desk-status" role="status"></div>
      <div class="desk-info" data-info>Opening the camera…</div>
    </div>
    <aside class="desk-context" aria-label="Desk analysis" hidden><div class="desk-context-a"></div><div class="desk-context-b"></div></aside>
    <div class="desk-quick">
      <button class="techbtn" id="jr-desk-identify" type="button" disabled title="Send one camera frame to Jarvis for analysis">Identify object</button>
      <button class="techbtn" data-desk-menu aria-label="Deskview controls" aria-controls="desk-controls" aria-expanded="false" title="Deskview controls">${icon('settings')}</button>
      <button class="techbtn" data-desk-exit title="Close Deskview" aria-label="Close Deskview">${icon('close')}</button>
    </div>`;
  root.prepend(el);

  const feed = el.querySelector('.desk-feed');
  const canvas = feed.querySelector('canvas');
  const ctx = canvas.getContext('2d');
  const empty = el.querySelector('[data-empty]');
  const emptyTitle = el.querySelector('[data-empty-title]');
  const emptyNote = el.querySelector('[data-empty-note]');
  const select = el.querySelector('[data-dev]');
  const info = el.querySelector('[data-info]');
  const label = el.querySelector('[data-label]');
  const controls = el.querySelector('.desk-controls');

  let stream = null;
  let video = null;
  let motion = false;
  let previous = null;
  let loop = 0;
  const identify = el.querySelector('#jr-desk-identify');
  let closed = false;
  let revision = 0;
  let detections = [];
  let motionTimer = 0;
  // 8.2 §7: live local detection. `liveObjects` is the newest model output; it
  // owns the box layer while the toggle is on, and a one-shot server identify
  // result is only shown when detection is off (two sets of boxes lie).
  let detector = null;
  let detecting = false;
  let liveObjects = [];
  let liveMeta = null;
  let liveTimer = 0;
  const badge = el.querySelector('[data-detect-badge]');
  const sample = document.createElement('canvas');
  const sampleCtx = sample.getContext('2d', { willReadFrequently: true });
  const sceneObserver = new MutationObserver(() => { if (!el.isConnected) dispose(); });
  sceneObserver.observe(root, { childList: true });
  const sizeObserver = new ResizeObserver(paintDetections);
  sizeObserver.observe(feed);
  identify.onclick = () => onIdentify();

  const alive = () => !closed && el.isConnected;

  function stopStream() {
    stream?.getTracks().forEach((track) => track.stop());
    stream = null;
    if (video) {
      video.srcObject = null;
      video.remove();
      video = null;
    }
    identify.disabled = true;
    el.querySelector('.desk-result-status').textContent = '';
    stopDetection();
    setDetections([]);
    setPanels([]);
  }

  function stopDetection({ keepToggle = false } = {}) {
    clearTimeout(liveTimer);
    detector?.dispose();
    detector = null;
    detecting = false;
    liveObjects = [];
    liveMeta = null;
    badge.hidden = true;
    badge.textContent = '';
    el.classList.remove('detecting');
    paintDetections();
    if (!keepToggle) {
      const button = el.querySelector('[data-detect]');
      if (button) button.setAttribute('aria-pressed', 'false');
    }
  }

  function startDetection() {
    if (!video?.videoWidth) {
      notify('Desk detection needs a live camera first.');
      return false;
    }
    if (detecting) return true;
    detecting = true;
    el.classList.add('detecting');
    badge.hidden = false;
    badge.textContent = 'DET · STARTING';
    detector = createDeskDetector({
      video,
      onStatus: (text) => { badge.textContent = `DET · ${text.toUpperCase()}`; },
      onObjects: (objects, meta) => {
        if (!alive() || !detecting) return;
        liveObjects = objects;
        liveMeta = meta;
        badge.textContent = `DET · ${objects.length} OBJECT${objects.length === 1 ? '' : 'S'} · ${meta.fps || 0}/S`;
        // A box outliving its frame is a lie: if the model stops answering (camera
        // frozen, tab throttled) the layer empties instead of holding old boxes.
        clearTimeout(liveTimer);
        liveTimer = setTimeout(() => {
          if (!detecting) return;
          liveObjects = [];
          badge.textContent = 'DET · NO FRAME';
          paintDetections();
        }, 1800);
        paintDetections();
      },
    });
    detector.start().catch((error) => {
      stopDetection();
      notify(`Desk detection could not start: ${error.message}`);
    });
    return true;
  }

  function stopOverlay() {
    clearTimeout(motionTimer);
    cancelAnimationFrame(loop);
    previous = null;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
  }

  function showEmpty(title, note, { retry = true } = {}) {
    stopStream();
    video?.remove();
    video = null;
    stopOverlay();
    feed.classList.remove('live', 'screen-mode');
    el.classList.remove('screen-mode');
    empty.hidden = false;
    emptyTitle.textContent = title;
    emptyNote.textContent = note;
    el.querySelector('[data-retry]').hidden = !retry;
    label.textContent = 'NO FEED';
    info.textContent = note;
  }

  function connect() {
    const id = ++revision;
    stopStream();
    stopOverlay();
    empty.hidden = true;
    feed.classList.remove('live', 'screen-mode');
    el.classList.remove('screen-mode');
    label.textContent = 'CONNECTING';
    info.textContent = 'Opening the feed…';
    return id;
  }

  function attach(next, screenMode) {
    stream = next;
    video = document.createElement('video');
    video.autoplay = true;
    video.muted = true;
    video.playsInline = true;
    video.id = screenMode ? 'jr-desk-share-video' : 'jr-desk-video';
    video.className = 'desk-video';
    video.setAttribute('aria-label', screenMode ? 'Local screen preview' : 'Live desk camera');
    video.addEventListener('loadeddata', () => {
      if (stream !== next) return;
      identify.disabled = screenMode;
      // A new stream is a new camera (or a screen share): a detector bound to the
      // old <video> would keep boxing a dead frame. Rebind the live loop, and a
      // screen share is not analysed locally (the boxes belong to the desk view).
      if (detecting) {
        if (screenMode) stopDetection();
        else {
          stopDetection({ keepToggle: true });
          startDetection();
        }
      }
      paintDetections();
    }, { once: true });
    video.srcObject = next;
    feed.classList.add('live');
    feed.classList.toggle('screen-mode', screenMode);
    el.classList.toggle('screen-mode', screenMode);
    feed.prepend(video);
    video.play().catch(() => {});
  }

  function fitMedia(width, height) {
    const contain = el.classList.contains('screen-mode')
      || matchMedia('(max-width:700px) and (orientation:portrait)').matches;
    const scale = (contain ? Math.min : Math.max)(feed.clientWidth / width, feed.clientHeight / height);
    return { width: width * scale, height: height * scale,
      x: (feed.clientWidth - width * scale) / 2, y: (feed.clientHeight - height * scale) / 2 };
  }

  function setDetections(objects) {
    detections = Array.isArray(objects) ? objects.slice(0, 12) : [];
    paintDetections();
  }

  // Reusing one node per (label, index) is what makes the boxes glide instead of
  // snapping: replacing the nodes every tick would restart their CSS transition
  // from zero, which at 4 Hz reads as strobing rather than tracking.
  function syncBox(layer, key, className, rect, text) {
    let box = layer.querySelector(`[data-box="${key}"]`);
    if (!box) {
      box = document.createElement('div');
      box.dataset.box = key;
      const caption = document.createElement('span');
      box.append(caption);
      layer.append(box);
    }
    if (box.className !== className) box.className = className;
    Object.assign(box.style, {
      left: rect.left + 'px', top: rect.top + 'px',
      width: rect.width + 'px', height: rect.height + 'px',
    });
    const caption = box.firstElementChild;
    if (caption.textContent !== text) caption.textContent = text;
    return box;
  }

  function paintDetections() {
    const layer = el.querySelector('.desk-detections');
    const source = detecting && liveObjects.length ? liveObjects : detections;
    const live = detecting && liveObjects.length > 0;
    const shown = new Set();
    if (video?.videoWidth && !el.classList.contains('screen-mode') && source.length) {
      const frame = fitMedia(video.videoWidth, video.videoHeight);
      source.forEach((object, index) => {
        // W7-ROWS: only a box that could not describe anything paints nothing. One that
        // hangs off the source is clamped to the feed (run 49043733336 painted 1 of 2
        // because box B's right and bottom edges ran past 1.0 and were treated as invalid).
        const b = clampDetectionBox(object?.box);
        if (!b) return;
        const left = Math.max(0, frame.x + b.x * frame.width);
        const top = Math.max(0, frame.y + b.y * frame.height);
        const width = Math.min(feed.clientWidth, frame.x + (b.x + b.w) * frame.width) - left;
        const height = Math.min(feed.clientHeight, frame.y + (b.y + b.h) * frame.height) - top;
        if (width < 4 || height < 4) return;
        const percent = Number.isFinite(object.confidence)
          ? ` · ${Math.round(object.confidence * 100)}%` : '';
        const text = String(object.label || 'Object').slice(0, 60) + percent;
        // A live box is keyed by its label so it follows the same object across ticks;
        // a server identify result keeps positional keys (one frame, no motion).
        const key = (live ? 'l:' + String(object.label || 'object') : 's:' + index);
        shown.add(key);
        syncBox(layer, key, live ? 'desk-detection is-live' : 'desk-detection',
          { left, top, width, height }, text);
      });
    }
    for (const box of [...layer.children]) {
      if (!shown.has(box.dataset.box)) box.remove();
    }
  }

  function setPanels(panels) {
    const layer = el.querySelector('.desk-context');
    const left = layer.querySelector('.desk-context-a');
    const right = layer.querySelector('.desk-context-b');
    left.replaceChildren();
    right.replaceChildren();
    (Array.isArray(panels) ? panels : []).slice(0, 6).forEach((panel, index) => {
      const card = document.createElement('section');
      const heading = document.createElement('h2');
      heading.textContent = String(panel.title || 'Desk analysis').slice(0, 100);
      card.append(heading);
      for (const row of (panel.rows || []).slice(0, 8)) {
        const p = document.createElement('p');
        p.textContent = String(row.text || '').slice(0, 500);
        if (row.url) {
          try {
            const url = new URL(row.url);
            if (['https:', 'http:'].includes(url.protocol)) {
              const anchor = document.createElement('a');
              anchor.href = url.href;
              anchor.target = '_blank';
              anchor.rel = 'noopener noreferrer';
              anchor.textContent = p.textContent || url.hostname;
              p.replaceChildren(anchor);
            }
          } catch { /* malformed references remain plain text */ }
        }
        if (p.textContent) card.append(p);
      }
      (index % 2 ? right : left).append(card);
    });
    layer.hidden = !left.childElementCount && !right.childElementCount;
  }

  async function devices() {
    if (!navigator.mediaDevices?.enumerateDevices) return [];
    try {
      return (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === 'videoinput');
    } catch {
      return [];
    }
  }

  function fillDevices(list) {
    const current = select.value;
    select.replaceChildren(new Option('Default camera', ''));
    list.forEach((device, index) => {
      select.add(new Option(device.label || `Camera ${index + 1}`, device.deviceId));
    });
    select.value = current && list.some((d) => d.deviceId === current) ? current : '';
  }

  // Saved device, then a device that looks like a desk camera, then the default.
  function pickDevice(list) {
    const saved = stored(SAVED_DEVICE);
    if (saved && list.some((d) => d.deviceId === saved)) return saved;
    return list.find((d) => DESK_CAMERA.test(d.label || ''))?.deviceId || '';
  }

  async function startCamera(explicitDevice) {
    if (!alive()) return;
    const id = connect();

    if (!navigator.mediaDevices?.getUserMedia) {
      showEmpty('Camera unavailable', 'This window cannot reach a camera (no secure context).', { retry: false });
      return;
    }

    const deviceId = explicitDevice ?? pickDevice(await devices());
    if (!alive() || id !== revision) return;
    const video$ = deviceId
      ? { deviceId: { exact: deviceId }, width: { ideal: 1920 }, height: { ideal: 1080 } }
      : { width: { ideal: 1920 }, height: { ideal: 1080 } };

    try {
      const next = await navigator.mediaDevices.getUserMedia({ video: video$, audio: false });
      if (!alive() || id !== revision) {
        next.getTracks().forEach((track) => track.stop());
        return;
      }
      attach(next, false);

      const track = next.getVideoTracks()[0];
      const settings = track?.getSettings?.() || {};
      const list = await devices();
      if (!alive() || id !== revision) return;
      fillDevices(list);
      if (settings.deviceId) select.value = settings.deviceId;
      remember(SAVED_DEVICE, settings.deviceId || deviceId);

      const name = list.find((d) => d.deviceId === settings.deviceId)?.label
        || track?.label || 'camera';
      label.textContent = 'LIVE CAMERA';
      info.textContent = `${name}${settings.width ? ' · '+settings.width+' × '+settings.height : ''} · LOCAL PREVIEW`;
      track.onended = () => {
        if (alive() && stream === next) showEmpty('Camera stopped', 'It was disconnected or closed by the OS.');
      };
      if (motion) motionLoop();
    } catch (error) {
      if (!alive() || id !== revision) return;
      const name = error?.name || 'Error';
      const denied = name === 'NotAllowedError' || name === 'SecurityError';
      showEmpty(
        denied ? 'Camera blocked' : 'No camera found',
        denied
          ? 'Windows or the app denied access. Allow the camera in Settings › Privacy › Camera, then try again.'
          : `Nothing answered: ${name}. Plug a camera in, or switch to Screen.`,
      );
      notify(`Deskview: ${denied ? 'camera blocked' : 'no camera found'}`);
    }
  }

  async function startScreen() {
    if (!alive()) return;
    if (!navigator.mediaDevices?.getDisplayMedia) {
      notify('Screen sharing is not available in this window.');
      return;
    }
    const id = connect();
    try {
      const next = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: false });
      if (!alive() || id !== revision) {
        next.getTracks().forEach((track) => track.stop());
        return;
      }
      attach(next, true);
      label.textContent = 'LIVE SCREEN';
      info.textContent = 'SCREEN SHARE · LOCAL PREVIEW';
      next.getVideoTracks()[0].onended = () => {
        if (alive() && stream === next) showEmpty('Share ended', 'The screen share was stopped.', { retry: false });
      };
    } catch (error) {
      if (!alive() || id !== revision) return;
      showEmpty('Screen share cancelled', 'Pick a window or display to share, or use the camera.', { retry: false });
    }
  }

  function motionLoop() {
    if (!alive() || !motion || el.classList.contains('screen-mode')) return;
    const width = 120;
    if (video?.readyState >= 2 && video.videoWidth) {
      const height = Math.max(1, Math.round((width * video.videoHeight) / video.videoWidth));
      if (sample.width !== width || sample.height !== height) {
        sample.width = width;
        sample.height = height;
      }
      sampleCtx.drawImage(video, 0, 0, width, height);
      const data = sampleCtx.getImageData(0, 0, width, height).data;
      canvas.width = width;
      canvas.height = height;
      const frame = fitMedia(video.videoWidth, video.videoHeight);
      Object.assign(canvas.style, {
        width: frame.width+'px', height: frame.height+'px',
        left: frame.x+'px', top: frame.y+'px',
      });
      let left = width;
      let right = 0;
      let top = height;
      let bottom = 0;
      let count = 0;
      if (previous?.length === data.length) {
        for (let y = 0; y < height; y += 1) {
          for (let x = 0; x < width; x += 1) {
            const k = (y * width + x) * 4;
            if (Math.abs(data[k] - previous[k]) + Math.abs(data[k + 1] - previous[k + 1])
                + Math.abs(data[k + 2] - previous[k + 2]) > 100) {
              left = Math.min(left, x);
              right = Math.max(right, x);
              top = Math.min(top, y);
              bottom = Math.max(bottom, y);
              count += 1;
            }
          }
        }
      }
      previous = data;
      if (count > 18) {
        ctx.strokeStyle = '#55c7ff';
        ctx.lineWidth = 0.4;
        ctx.strokeRect(left, top, Math.max(2, right-left), Math.max(2, bottom-top));
      }
    }
    motionTimer = setTimeout(() => {
      if (alive() && motion) loop = requestAnimationFrame(motionLoop);
    }, 200);
  }

  function dispose() {
    if (closed) return;
    closed = true;
    ++revision;
    sceneObserver.disconnect();
    sizeObserver.disconnect();
    controllers.delete(root);
    stopStream();
    stopOverlay();
    detector?.dispose();
    detector = null;
    el.remove();
  }
  function close() {
    if (closed) return;
    dispose();
    onClose();
  }

  el.querySelector('[data-desk-menu]').onclick = (event) => {
    controls.hidden = !controls.hidden;
    event.currentTarget.setAttribute('aria-expanded', String(!controls.hidden));
  };
  el.querySelector('[data-desk-exit]').onclick = close;
  el.querySelector('[data-camera]').onclick = () => startCamera(select.value || undefined);
  el.querySelector('[data-screen]').onclick = startScreen;
  el.querySelector('[data-screen-empty]').onclick = startScreen;
  el.querySelector('[data-retry]').onclick = () => startCamera(select.value || undefined);
  select.onchange = () => startCamera(select.value);
  el.querySelector('[data-detect]').onclick = (event) => {
    const on = event.currentTarget.getAttribute('aria-pressed') !== 'true';
    event.currentTarget.setAttribute('aria-pressed', String(on));
    if (on) {
      if (!startDetection()) event.currentTarget.setAttribute('aria-pressed', 'false');
    } else {
      stopDetection();
    }
  };
  el.querySelector('[data-motion]').onclick = (event) => {
    motion = !motion;
    event.currentTarget.setAttribute('aria-pressed', String(motion));
    stopOverlay();
    if (motion) motionLoop();
  };
  el.querySelector('[data-snap]').onclick = () => {
    if (!video?.videoWidth) {
      notify('No frame to save yet.');
      return;
    }
    const shot = document.createElement('canvas');
    shot.width = video.videoWidth;
    shot.height = video.videoHeight;
    shot.getContext('2d').drawImage(video, 0, 0);
    shot.toBlob(blob => {
      if (!blob) return notify('Could not save this frame.');
      const link = document.createElement('a');
      link.href = URL.createObjectURL(blob);
      link.download = `jarvis-deskview-${new Date().toISOString().replace(/[:.]/g, '-')}.png`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 5000);
    }, 'image/png');
  };

  const controller = { close, dispose, el, setDetections, setPanels,
    cameraFrame: () => !el.classList.contains('screen-mode') && video?.videoWidth ? video : null,
    // 8.2 §7: what the model can ask for. `objects()` is the newest live result
    // without touching the camera; `detectNow()` runs one inference on demand so
    // "what do you see?" works even when the toggle is off.
    objects: () => ({
      running: detecting,
      objects: liveObjects,
      age_ms: liveMeta ? Math.round(performance.now() - liveMeta.at) : null,
      model: 'efficientdet-lite0-int8 (local)',
      source: 'desk',
      width: video?.videoWidth || 0,
      height: video?.videoHeight || 0,
    }),
    async detectNow() {
      if (!video?.videoWidth || el.classList.contains('screen-mode')) return null;
      if (!detector) {
        const once = createDeskDetector({ video });
        try {
          const result = await once.once();
          return { ...result, model: 'efficientdet-lite0-int8 (local)', source: 'desk',
            width: video.videoWidth, height: video.videoHeight, running: detecting };
        } finally {
          once.dispose();
        }
      }
      const result = await detector.once();
      liveObjects = result.objects;
      liveMeta = { at: result.at, ms: result.ms, fps: 0 };
      paintDetections();
      return { ...result, model: 'efficientdet-lite0-int8 (local)', source: 'desk',
        width: video.videoWidth, height: video.videoHeight, running: detecting };
    },
    detection: {
      enable: startDetection,
      disable: () => stopDetection(),
      get on() { return detecting; },
    } };
  controllers.set(root, controller);
  startCamera();
  return controller;
}
