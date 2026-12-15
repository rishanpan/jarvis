// Desk view and Screen view — the two windows where Jarvis looks at the world.
//
// Desk: a camera aimed at the desk. Hold an object up, press Identify (or ask
// "what is this?" in voice), and the frame goes to vision.desk. Results come
// back as floating research windows arranged around the screen, the way the
// inspo videos do it, rather than one big dialog.
//
// Screen: opt-in, always with a visible "Jarvis can see your screen" marker, and
// it stops when the window closes. Nothing is captured until the user presses
// the button — the contract in CLOUD-UI-CONTRACT.md forbids silent capture.

import { request } from './api.js';

const state = {
  screenStream: null,
  screenWindow: null,
};

function engine() {
  return {
    windowBox: window.windowBox,
    rect: window.rect,
    notify: window.notify,
    ui: window.JarvisUI || {},
  };
}

async function askVision(tool) {
  // The flow: vision.desk is a *server* tool. We ask it, and it asks us back
  // for one frame through `vision.frame` over the socket — so the image never
  // travels in this HTTP request and the server decides what it needs to see.
  // The schema accepts only {research, max_width}: an extra `question` is
  // rejected with "args.question is not a known field", so the free-text question
  // stays in the UI and the server answers with its own identification.
  const body = { args: { research: true } };
  try {
    const response = await request(`/v1/tools/${tool}`, { method: 'POST', body });
    if (!response?.ok) throw new Error(response?.error?.message || `${tool} could not finish`);
    return response.data || {};
  } catch (error) {
    if (String(error.status) === '404' || String(error.status) === '501') {
      throw new Error(
        'This build has no vision backend yet (vision.desk is not registered on the server). ' +
          'Nothing was uploaded.',
      );
    }
    throw error;
  }
}

// The server answers with ready-made `window.show` payloads (one per identified
// object, id `desk-<slug>`) plus normalised boxes for the overlay. We pass both
// through rather than inventing our own layout — that is what makes the desk look
// match the inspo videos.
async function applyVisionResult(data) {
  const ui = window.JarvisUI || {};
  if (Array.isArray(data.objects) && typeof ui.receive === 'function') {
    ui.receive({
      type: 'vision.objects',
      payload: { source: 'VISION / desk', width: data.width, height: data.height, objects: data.objects },
    });
  }
  const windows = Array.isArray(data.windows) ? data.windows : [];
  for (const windowPayload of windows.slice(0, 12)) {
    if (!windowPayload?.id) continue;
    if (typeof ui.receive === 'function') ui.receive({ type: 'window.show', payload: windowPayload });
    else floatResearch(windowPayload);
  }
  if (windows.length) {
    // Ask for the tiled look only after the windows exist.
    await window.JarvisBridge?.runTool?.('ui.arrange', { layout: 'grid' }).catch(() => {});
  } else if (data.sections) {
    floatResearch(data);
  }
  return { identification: data.identification || null, windows: windows.length };
}

function floatResearch(data) {
  const { windowBox, rect } = engine();
  if (typeof windowBox !== 'function') return;
  const sections = Array.isArray(data?.sections) ? data.sections : [];
  const title = String(data?.title || data?.summary || 'Desk result').slice(0, 80);
  // Three windows fanned across the right half, like the inspo: identity, specs,
  // sources. Empty ones are not opened — no placeholder cards.
  const windows = [
    { id: 'desk-object', title, geo: rect(58, 12, 30, 34), body: sections.slice(0, 3) },
    { id: 'desk-specs', title: `${title} — specs`, geo: rect(64, 44, 30, 30), body: sections.slice(3, 7) },
    { id: 'desk-sources', title: `${title} — sources`, geo: rect(70, 70, 26, 22), body: sections.slice(7) },
  ].filter((entry) => entry.body.length);

  for (const entry of windows) {
    const html = entry.body
      .map(
        (section) =>
          `<div class="jr-section"><b>${escapeHtml(section.label || '')}</b><p>${escapeHtml(
            String(section.text || '').slice(0, 1200),
          )}</p></div>`,
      )
      .join('');
    const box = windowBox(entry.id, entry.title, entry.geo, html, String(data?.source || 'VISION / SERVER'));
    box?.classList.add('jr-research-window');
  }
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (character) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[character]
  ));
}

// ------------------------------------------------------------------- desk view

function deskScene() {
  const root = document.querySelector('#workspace');
  const scene = window.JarvisDesk?.activeDesk(root);
  return scene?.el.isConnected ? scene : null;
}

export async function openDesk() {
  const scene = deskScene() || await window.JarvisUI?.showDeskview?.();
  return { open: Boolean(scene?.el?.isConnected) };
}

function visionPanels(data) {
  const id = data?.identification;
  const name = typeof id === 'string' ? id : id?.name || id?.label;
  const panels = [];
  if (name || data?.description) {
    const confidence = Number.isFinite(id?.confidence)
      ? ` · ${Math.round(id.confidence * 100)}% model confidence` : '';
    panels.push({ title: name || 'Desk analysis', rows: [
      { text: id?.category ? id.category + confidence : confidence.slice(3) },
      { text: data.description },
    ] });
  }
  const sections = (Array.isArray(data?.windows) ? data.windows : [])
    .flatMap(window => Array.isArray(window?.sections) ? window.sections : []);
  const sources = sections.filter(row => row?.url);
  if (sources.length) panels.push({ title: 'Sources', rows: sources });
  const details = (Array.isArray(data?.details?.text) ? data.details.text : []).map(text => ({text}));
  if (data?.details?.notes) details.push({ text: data.details.notes });
  for (const row of sections) {
    if (row?.text && !row.url && !['Identified', 'Read from the object'].includes(row.label)) details.push(row);
  }
  if (details.length) panels.push({ title: 'Visible details', rows: details });
  return panels;
}

let analysis = null;
export async function identifyDeskFromVoice() {
  const scene = deskScene();
  const frame = scene?.cameraFrame();
  if (!frame) return null;
  if (analysis?.frame === frame) return analysis.promise;
  const status = scene.el.querySelector('#jr-desk-status');
  const button = scene.el.querySelector('#jr-desk-identify');
  status.textContent = 'Analyzing one camera frame…';
  button.disabled = true;
  const stillCurrent = () => scene.el.isConnected && scene.cameraFrame() === frame;
  const task = { frame, promise: null };
  analysis = task;
  task.promise = (async () => {
    try {
      const data = await askVision('vision.desk');
      if (!stillCurrent()) return null;
      scene.setDetections(data.objects);
      const panels = visionPanels(data);
      scene.setPanels(panels);
      status.textContent = panels.length ? 'Analysis ready · one frame' : 'No object identified. Try another angle.';
      return data;
    } catch (error) {
      if (stillCurrent()) status.textContent = error.message;
      return null;
    } finally {
      if (stillCurrent()) button.disabled = false;
      if (analysis === task) analysis = null;
    }
  })();
  return task.promise;
}

export function closeDesk() {
  deskScene()?.close();
  return { open: false };
}

// ----------------------------------------------------------------- screen view

export async function openScreen() {
  const { windowBox, rect } = engine();
  if (state.screenWindow?.isConnected) return { open: true };
  const html = `
    <div class="jr-screen-banner">Jarvis can see your screen — while this window is open</div>
    <div class="jr-desk"><video id="jr-screen-video" autoplay muted playsinline></video></div>
    <div class="jr-row">
      <button class="techbtn" id="jr-screen-share">Share screen</button>
      <button class="techbtn" id="jr-screen-look">Ask about this screen</button>
      <button class="techbtn" id="jr-screen-stop">Stop sharing</button>
    </div>
    <p class="jr-note" id="jr-screen-status">Nothing is captured until you press Share screen.</p>`;
  const box = windowBox('screen', 'Screen view', rect(52, 20, 44, 56), html, 'OPT-IN SCREEN SHARE');
  state.screenWindow = box;
  const video = box.querySelector('#jr-screen-video');
  const status = box.querySelector('#jr-screen-status');

  box.querySelector('#jr-screen-share').onclick = async () => {
    try {
      state.screenStream = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: false });
      video.srcObject = state.screenStream;
      video.play().catch(() => {});
      state.screenStream.getVideoTracks()[0].onended = () => {
        status.textContent = 'Sharing stopped.';
      };
      status.textContent = 'Sharing. Jarvis sees only the frame you ask about.';
    } catch (error) {
      status.textContent = `Screen share refused: ${error.message}`;
    }
  };
  box.querySelector('#jr-screen-look').onclick = async () => {
    if (!video.videoWidth) {
      status.textContent = 'Share a screen first.';
      return;
    }
    status.textContent = 'Reading the screen…';
    try {
      const data = await askVision('vision.screen');
      await applyVisionResult(data);
      status.textContent = 'Done.';
    } catch (error) {
      status.textContent = error.message;
    }
  };
  box.querySelector('#jr-screen-stop').onclick = () => closeScreen();
  const observer = new MutationObserver(() => {
    if (!box.isConnected) {
      observer.disconnect();
      state.screenStream?.getTracks().forEach((track) => track.stop());
      state.screenStream = null;
      state.screenWindow = null;
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
  return { open: true };
}

export function closeScreen() {
  state.screenStream?.getTracks().forEach((track) => track.stop());
  state.screenStream = null;
  state.screenWindow?.remove();
  state.screenWindow = null;
  return { open: false };
}

// Native capture, when the shell provides it. In the browser it is honest about
// not being able to see the app window itself.
export async function screenshot() {
  // The command: capture_screen({monitor}) -> JPEG base64 <=1600 px. We keep
  // it in memory and open it in a window rather than writing a file the user did
  // not ask for; the tool result carries the size so the model knows it worked.
  // Prefer the exact window crop; fall back to the full screen capture. Both are
  // only possible in the shell, and the honest `not_supported` stays for a browser
  // or when the window is covered.
  let base64 = '';
  let size = null;
  try {
    const app = await window.__jarvisCaptureApp?.();
    if (app?.base64) {
      base64 = app.base64;
      size = { width: app.width, height: app.height };
    }
  } catch {
    /* fall through to the screen capture */
  }
  if (!base64) {
    if (typeof window.__jarvisCapture !== 'function') {
      throw Object.assign(new Error('screen capture needs the desktop shell'), { code: 'unsupported' });
    }
    const shot = await window.__jarvisCapture();
    base64 = shot?.jpegBase64 || shot?.pngBase64;
    size = { width: shot?.width, height: shot?.height };
  }
  if (!base64) throw Object.assign(new Error('the shell returned no image'), { code: 'capture_failed' });
  const { windowBox, rect } = engine();
  const box = windowBox('screenshot', 'Screen capture', rect(20, 14, 56, 62),
    `<img alt="Screen capture" style="width:100%;height:auto;display:block" src="data:image/jpeg;base64,${base64}">`,
    'CAPTURED BY THE DESKTOP SHELL');
  return { width: size?.width, height: size?.height, window: box?.id };
}

export const desk = { toggle: (on) => (on ? openDesk() : closeDesk()), open: openDesk, close: closeDesk, identify: identifyDeskFromVoice };
export const screen = { toggle: (on) => (on ? openScreen() : closeScreen()), open: openScreen, close: closeScreen, screenshot };
