// Local object detection for the desk camera.
//
// 8.2 §7: the boxes on the Deskview feed come from a model that runs *here*, in
// the WebView, not from a paid cloud vision call. MediaPipe's EfficientDet-Lite0
// (int8, COCO-80) is vendored under `ui/vendor/detect/` together with its WASM
// runtime, so enabling detection costs no network, no credentials and no money.
//
// What this is and is not:
//   * it reports the 80 COCO classes (person, cup, laptop, mouse, bottle, …);
//     it does not read text or identify a specific board. `vision.desk` still
//     does that on one deliberate frame;
//   * nothing here captures a frame unless Deskview already has a live camera
//     stream, and the frames are drawn into a scratch canvas that is overwritten
//     every tick. No image is stored, logged or sent anywhere;
//   * inference is CPU-only (XNNPACK). The WebGL delegate measured ~20x slower on
//     the test host and produced fewer detections, so it is deliberately unused.
//
// Cost on the four-core test host: warm inference 130-300 ms at a 480 px feed,
// i.e. 3-6 detections per second. The loop therefore runs at ~4 Hz instead of
// every frame, and the HUD keeps the last boxes for a moment so the feed looks
// steady rather than strobing.

const DETECT_MAX_W = 640; // the model letterboxes to 320 internally; more pixels only cost readback
const SCORE_THRESHOLD = 0.35; // below this, "is that a cup or a shadow" is noise
const MAX_RESULTS = 10;

let enginePromise = null;

async function loadEngine() {
  if (enginePromise) return enginePromise;
  enginePromise = (async () => {
    const base = new URL('../vendor/detect/', import.meta.url).href;
    const { FilesetResolver, ObjectDetector } = await import(new URL('vision_bundle.mjs', base).href);
    const fileset = await FilesetResolver.forVisionTasks(new URL('wasm/', base).href);
    const detector = await ObjectDetector.createFromOptions(fileset, {
      baseOptions: { modelAssetPath: new URL('model.tflite', base).href, delegate: 'CPU' },
      scoreThreshold: SCORE_THRESHOLD,
      runningMode: 'VIDEO',
      maxResults: MAX_RESULTS,
    });
    return detector;
  })();
  // A failed load (corrupt asset, no WASM SIMD) should not poison every later try.
  enginePromise.catch(() => { enginePromise = null; });
  return enginePromise;
}

/** A stable, reusable scratch canvas: allocating one per tick was garbage. */
function scratch() {
  const canvas = document.createElement('canvas');
  const ctx = canvas.getContext('2d', { willReadFrequently: false });
  return {
    draw(video) {
      const scale = Math.min(1, DETECT_MAX_W / video.videoWidth);
      const width = Math.max(1, Math.round(video.videoWidth * scale));
      const height = Math.max(1, Math.round(video.videoHeight * scale));
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
      }
      ctx.drawImage(video, 0, 0, width, height);
      return canvas;
    },
  };
}

function normalise(detections, width, height) {
  const objects = [];
  for (const detection of detections || []) {
    const cat = detection.categories?.[0];
    const box = detection.boundingBox;
    if (!cat || !box || !width || !height) continue;
    const label = String(cat.categoryName || cat.displayName || 'object').slice(0, 40);
    const confidence = Number(cat.score);
    const x = box.originX / width;
    const y = box.originY / height;
    const w = box.width / width;
    const h = box.height / height;
    // Same honesty rules as the server's vision boxes: finite, inside the frame,
    // and never a zero-area rectangle.
    if (![x, y, w, h, confidence].every(Number.isFinite)) continue;
    if (w <= 0 || h <= 0) continue;
    if (x + w <= 0 || y + h <= 0 || x >= 1 || y >= 1) continue;
    objects.push({
      label,
      confidence: Math.round(confidence * 1000) / 1000,
      box: [x, y, w, h].map((n) => Math.round(Math.max(0, Math.min(1, n)) * 1000) / 1000),
    });
  }
  // Highest confidence first, and a deterministic order for equal scores.
  objects.sort((a, b) => b.confidence - a.confidence || a.label.localeCompare(b.label));
  return objects.slice(0, MAX_RESULTS);
}

/**
 * Create a detector bound to one live video element.
 *
 * `onObjects(objects, meta)` fires after every inference; `onStatus(text)` gets
 * short human-readable progress ("loading model", "4 objects", errors).
 */
export function createDeskDetector({ video, onObjects = () => {}, onStatus = () => {} } = {}) {
  const canvas = scratch();
  let detector = null;
  let running = false;
  let disposed = false;
  let timer = 0;
  let busy = false;
  let lastResult = null; // { objects, at, ms }
  let stamp = 0;
  let frames = 0;
  let clockStart = 0;

  function stop() {
    running = false;
    clearTimeout(timer);
    document.removeEventListener('visibilitychange', onVisibility);
  }

  function onVisibility() {
    // A hidden window has no viewer; stop burning a core on it. The toggle stays
    // on so coming back resumes without a click.
    if (document.hidden) clearTimeout(timer);
    else if (running) schedule(0);
  }

  function schedule(delay) {
    clearTimeout(timer);
    if (!running || disposed) return;
    timer = setTimeout(tick, Math.max(0, delay));
  }

  async function tick() {
    if (!running || disposed) return;
    if (!video?.videoWidth || video.readyState < 2 || busy) {
      schedule(250);
      return;
    }
    busy = true;
    const started = performance.now();
    try {
      if (!detector) {
        onStatus('loading model');
        detector = await loadEngine();
        if (!running || disposed) return;
        onStatus('starting');
        clockStart = performance.now();
      }
      const frame = canvas.draw(video);
      stamp = Math.max(stamp + 1, Math.round(performance.now()));
      const result = detector.detectForVideo(frame, stamp);
      const objects = normalise(result?.detections, frame.width, frame.height);
      frames += 1;
      lastResult = { objects, at: performance.now(), ms: Math.round(performance.now() - started) };
      onObjects(objects, { ms: lastResult.ms, at: lastResult.at, fps: liveFps() });
    } catch (error) {
      // A model that cannot start must say so once, then stop pretending.
      onStatus(`detection stopped: ${String(error?.message || error).slice(0, 120)}`);
      running = false;
      return;
    } finally {
      busy = false;
    }
    const elapsed = performance.now() - started;
    schedule(Math.max(0, 240 - elapsed));
  }

  function liveFps() {
    const seconds = (performance.now() - clockStart) / 1000;
    return seconds > 0 ? Math.round((frames / seconds) * 10) / 10 : 0;
  }

  return {
    get running() { return running; },
    get last() { return lastResult; },
    async start() {
      if (disposed) throw new Error('the detector was disposed');
      if (running) return;
      running = true;
      document.addEventListener('visibilitychange', onVisibility);
      schedule(0);
    },
    stop,
    /** One inference on the current frame, for a model question ("what do you see?"). */
    async once() {
      if (disposed) throw new Error('the detector was disposed');
      if (!video?.videoWidth || video.readyState < 2) {
        throw Object.assign(new Error('The desk camera is not showing a frame yet.'), { code: 'not_supported' });
      }
      if (!detector) detector = await loadEngine();
      const started = performance.now();
      const frame = canvas.draw(video);
      stamp = Math.max(stamp + 1, Math.round(performance.now()));
      const result = detector.detectForVideo(frame, stamp);
      const objects = normalise(result?.detections, frame.width, frame.height);
      lastResult = { objects, at: performance.now(), ms: Math.round(performance.now() - started) };
      return { objects, ms: lastResult.ms, at: lastResult.at };
    },
    dispose() {
      disposed = true;
      stop();
    },
  };
}