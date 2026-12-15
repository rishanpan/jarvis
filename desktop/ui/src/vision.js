// `vision.frame`: one frame, on request, never a stream.
//
// `vision.desk` and `vision.screen` are server tools that ask the client for the
// picture first (UI-TOOLS.md §vision.frame). The server sends a normal tool.call
// with {source:"desk"|"screen", max_width}, and we answer with a JPEG small enough
// to fit one frame (<=256 KB after downscaling to max_width at quality 0.7).
//
// Privacy rules that matter more than the protocol:
//   * nothing is captured until the user opened the desk view or started a screen
//     share — the streams are the permission;
//   * screen frames only exist while a share is live, and a share is always the
//     user's own choice (Settings toggle or the Share button);
//   * no frame is stored, logged or attached to a turn: it goes to the server for
//     that one request and is dropped.

const MAX_BYTES = 256 * 1024;

function videoEl(id) {
  return document.querySelector(id);
}

// desk.js keeps its streams in module state; ask it for the live video element
// rather than reaching into its internals from here.
export function currentFrameSource(source) {
  const ids = source === 'screen'
    ? ['#jr-desk-share-video', '#jr-screen-video']
    : ['#jr-desk-video'];
  return ids.map(videoEl).find(video => video?.videoWidth) || null;
}

/** Wait briefly for a stream that was just started (open the view, then look). */
async function waitForFrameSource(source, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const video = currentFrameSource(source);
    if (video) return video;
    if (Date.now() >= deadline) return null;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
}

// One canvas for every capture: allocating a 1600 px canvas per attempt was garbage on the
// renderer's main thread, and this runs while a model turn is waiting for the frame.
let captureCanvas = null;

function draw(video, width) {
  const scale = Math.min(1, width / video.videoWidth);
  const canvas = captureCanvas || (captureCanvas = document.createElement('canvas'));
  canvas.width = Math.max(1, Math.round(video.videoWidth * scale));
  canvas.height = Math.max(1, Math.round(video.videoHeight * scale));
  canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
  return canvas;
}

/** JPEG the canvas without blocking the main thread.
 *
 * `toDataURL` encodes synchronously on the renderer's thread — measured at 110-300 ms per call
 * for a 1600 px desk frame here, and repeated up to four times by the shrink loop below, i.e. a
 * second of frozen UI inside one vision.frame request. `toBlob` hands the encode to the browser's
 * own path and resolves when it is done, so a turn can keep painting while the frame is made. */
function encode(canvas, quality) {
  return new Promise((resolve, reject) => {
    canvas.toBlob(async (blob) => {
      if (!blob) {
        reject(new Error('the frame could not be encoded'));
        return;
      }
      try {
        const bytes = new Uint8Array(await blob.arrayBuffer());
        let binary = '';
        const chunk = 0x8000; // keep String.fromCharCode's argument list small
        for (let i = 0; i < bytes.length; i += chunk) {
          binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
        }
        resolve(btoa(binary));
      } catch (error) {
        reject(error);
      }
    }, 'image/jpeg', quality);
  });
}

export async function captureFrame(args = {}) {
  const source = String(args.source || 'desk').toLowerCase();
  if (!['desk', 'screen'].includes(source)) {
    throw Object.assign(new Error("source must be 'desk' or 'screen'"), { code: 'invalid_arguments' });
  }
  const maxWidth = Math.min(1600, Math.max(320, Number(args.max_width) || 1024));

  // The model can open the view and ask for the frame in the same turn; the camera
  // needs a moment to deliver its first frame. Waiting is the difference between
  // "nothing to look at" and an answer about the desk.
  const video = currentFrameSource(source) || await waitForFrameSource(source, source === 'desk' ? 4000 : 1500);
  if (!video) {
    // Honest, and the server reads it out: no camera / no share is not a bug.
    throw Object.assign(
      new Error(source === 'desk'
        ? 'The desk camera is not open, so there is no frame to look at.'
        : 'No screen is being shared, so there is no frame to look at.'),
      { code: 'not_supported' },
    );
  }

  // Start at the requested width but at most 1200 px: a 1600 px frame at quality 0.7 reliably
  // overshoots the 256 KB cap, so the old loop burned three extra synchronous encodes to get back
  // under it. One encode, two at most, is what this needs.
  let canvas = draw(video, Math.min(maxWidth, 1200));
  let image = await encode(canvas, 0.7);
  for (const width of [Math.round(Math.min(maxWidth, 1200) * 0.8), 640]) {
    if (image.length * 0.75 <= MAX_BYTES) break;
    canvas = draw(video, Math.max(320, width));
    image = await encode(canvas, 0.62);
  }
  if (image.length * 0.75 > MAX_BYTES) {
    throw Object.assign(new Error('the frame is too large for one message'), { code: 'not_supported' });
  }
  return { image, width: canvas.width, height: canvas.height };
}
