// Boot: config -> auth -> socket -> events -> UI. One place that knows how the
// v6 protocol looks, so the 2.5 MB baseline stays untouched apart from the
// hooks it already exposes (JarvisUI.receive / setState / setAudioLevel).

import { loadConfig, config, saveConfig, personaFor, voiceFor, PERSONA_VOICES } from './config.js';
import * as api from './api.js';
import { Realtime } from './realtime.js';
import { Speaker } from './audio.js';
import { createVoice, splitSentences } from '../voice/index.js';
import { installUiTools, runTool, TOOL_NAMES } from './ui-tools.js';
import { desk, screen, identifyDeskFromVoice } from './desk.js';
import { installMapExtras } from './map-extras.js';
import { installFlightFeedFallback } from './flight-feed.js';
import { installOverlaySpace } from './overlay-space.js';
import { install as installUiState } from './ui-state.js';
import { openSpotify, openCloudDesktop } from './widgets.js';
import { openChat } from './chat-hud.js';
import { openPCWidget } from './pc-widget.js';
import { openNews } from './news.js';
import { installAnnotationGuard } from './annotate.js';
import { createTts } from './tts.js';
import { WakeListener } from './wake.js';
import { cleanPhrase, displayPhrase, isValidPhrase, phraseMode } from './wakephrase.js';
import { installPalette } from './palette.js';
import { installChrome } from './chrome.js';
import { greetingPrompt } from './greeting.js';
import { Teleprompter } from './teleprompter.js';
import { promptSecret, closeVaultEntry, looksLikeAValue } from './vault.js';
import {
  appConfig, bridgeBase, captureAppWindow, captureScreen, installBridgeShim, isTauri,
  listenShell, micPermission, notifyNative, openExternal, setAlwaysOnTop,
} from './tauri.js';

// First line in the console, deliberately before any await: if the packaged app
// ever opens blank, this line says whether the shell handed over its config or the
// page is running as a plain browser.
const injected = window.__JARVIS_CONFIG__ || null;
console.info('[jarvis] boot', {
  shell: Boolean(window.__TAURI_INTERNALS__ || window.__TAURI__),
  config: injected ? 'injected' : 'none',
  apiBase: injected?.apiBase || '(from config.json/localStorage)',
  deviceToken: injected?.deviceToken ? 'present' : 'absent',
  bridgeBase: injected?.bridgeBase || '(from bridge_base)',
  viewport: `${window.innerWidth}x${window.innerHeight}`,
});
window.addEventListener('error', (event) => {
  // A blank window is usually an exception before first paint; keep the reason
  // visible in the console and in the footer tooltip rather than only in DevTools.
  console.error('[jarvis] error', event.message, event.filename, event.lineno);
  const foot = document.querySelector('#jr-foot-link');
  if (foot) foot.title = `error: ${event.message}`;
});
window.addEventListener('unhandledrejection', (event) => {
  console.error('[jarvis] unhandled rejection', String(event.reason?.message || event.reason));
});

const UI = () => window.JarvisUI || {};
const notebook = { turns: [], tools: [] };
let socketReply = null;
let wireTurn = null;
let wireDone = false;
// The reply's text is final: turn.done arrived but the tail audio is still playing,
// so finishWireReply() has not run yet. A barge-in in that window must stop the sound
// without wiping text that has already been spoken.
let wireFinal = false;
// The turn whose audio is refused, or '*' for "everything until a new turn". A bare
// boolean outlived the turn that raised it: stopWireReply set it, beginAssistant was the
// only clear, and beginAssistant bailed while the latch was set and socketReply was not
// assigned yet. Every frame of the next turn was then dropped, turn.done included, and
// the turn could only end on the 120 s timer - the MSI's "never completed a turn".
let wireBlockedFor = null;
let wireSegment = null;
// One segment carries several binary frames, so the metadata from `speech.segment`
// outlives the first one; this flag marks the per-segment work (rate, words) as done.
let wireAttached = false;
const interruptedTurns = new Set();

// Bounded QA trace of the segment -> frame -> clock seam, so a failing run says where the
// caption's clock went instead of leaving the next reader to infer it. Only the last 240
// events are kept and nothing here runs unless a harness asks for them; a 40 s reply
// produces a handful of entries, not a log.
const wireTrace = [];
function traceWire(entry) {
  wireTrace.push({ at: Math.round(performance.now()), ...entry });
  if (wireTrace.length > 240) wireTrace.shift();
}
window.__jarvisWireTrace = (limit = 120) => wireTrace.slice(-limit);

/** Would this id's audio be refused? No id is refused only by the '*' latch. */
function wireRefuses(turnId) {
  if (!wireBlockedFor) return false;
  if (wireBlockedFor === '*') return !turnId;
  return !turnId || turnId === wireBlockedFor;
}

/** The turn that raised the latch is over: the latch dies with it. */
function releaseWireBlock(turnId) {
  if (!wireBlockedFor || wireBlockedFor === '*') return;
  if (!turnId || turnId === wireBlockedFor) wireBlockedFor = null;
}

// Last time the server said anything about a turn. A `typeText` the server accepted and then
// ignored leaves no event at all, which is what this timestamp exists to tell apart from a
// turn that is merely slow (run 48781050110: accepted at 3997 ms, silence for 60 s).
let wireEventAt = 0;

/** Resolve when the server has finished the turn we just interrupted, or at the cap.
 *
 * A `typeText` sent immediately after an `interrupt` is lost: the interrupt ends the running
 * turn on the server, and the request that follows it never becomes a turn. That is exactly how
 * "Who am I?" failed on three builds - the spec asks 2 s after launch, while the app's own
 * launch greeting is still streaming, so `ask()` interrupted the greeting and the question
 * vanished (trace: ask at 3997 ms, greeting segment at 5492, greeting turn.done refused as
 * "interrupted turn", nothing for the question). The interrupt's own end is the signal that the
 * wire is free again. */
function waitForWireQuiet(interruptedId, timeoutMs = 2000) {
  if (!interruptedId) return Promise.resolve(false);
  // The '*' latch names no turn, so nothing can report its end: wait only long enough to let
  // the interrupt land, not the full budget.
  const budget = interruptedId === '*' ? 600 : timeoutMs;
  return new Promise((resolve) => {
    const started = performance.now();
    const tick = () => {
      if (wireBlockedFor !== interruptedId) return resolve(true);
      if (performance.now() - started > budget) return resolve(false);
      return setTimeout(tick, 50);
    };
    return tick();
  });
}

function settleSocket(error, payload) {
  const request = socketReply;
  if (!request) return;
  socketReply = null;
  clearTimeout(request.timer);
  clearTimeout(request.kickoff);
  request.signal?.removeEventListener('abort', request.abort);
  if (error) request.reject?.(error);
  else request.resolve?.(payload);
}

function finishWireReply() {
  if (!wireDone || speaker.playing) return;
  const isVoice = Boolean(socketReply?.resolve);
  voice?.mic?.setMonitor(false);
  teleprompter.endStream();
  settleSocket(null, wireDone);
  // Nothing of this reply may survive into the next one: the segment metadata, or reply
  // 2's frames attach to reply 1's. The clock is cleared here and not by the frame path
  // (audio.js `push`), because a frame cannot tell the next reply from a pause in this
  // one. The published caption keeps its last reading; only the next reply republishes,
  // so a cleared clock cannot show up as a negative drift at the teardown.
  speaker.resetUtteranceClock();
  wireBlockedFor = null;
  wireDone = false;
  wireFinal = false;
  wireTurn = null;
  wireSegment = null;
  wireAttached = false;
  if (!isVoice) setState('standby');
}

function stopWireReply({ notifyServer = true } = {}) {
  const active = Boolean(socketReply || wireTurn || wireDone);
  if (wireTurn) {
    interruptedTurns.add(wireTurn);
    if (interruptedTurns.size > 50) interruptedTurns.delete(interruptedTurns.values().next().value);
  }
  if (active) wireBlockedFor = wireTurn || wireDone?.turn_id || socketReply?.turnId || '*';
  wireDone = false;
  wireTurn = null;
  wireSegment = null;
  wireAttached = false;
  if (active && notifyServer && realtime.features?.interrupt) realtime.emitCmd('interrupt');
  else if (active && notifyServer) realtime.emitCmd('idle');
  // Guarded by `active` because with nothing left to interrupt this used to wipe a
  // caption that had already been spoken: turn.done settles the reply, then a late
  // Escape or a follow-up reset it, and the caption visibly emptied after the reply
  // ("final reply reset the caption", 4 of 18 runs). Stopping the speaker and the
  // mic monitor stays unconditional: those are devices, not text, and leaving them
  // running is how stale audio gets through.
  if (active) {
    settleSocket(new DOMException('Interrupted', 'AbortError'));
    // Not when the text is already final and only its tail audio is playing: that is
    // the window the first guard missed. turn.done sets wireFinal while
    // finishWireReply() early-returns on a still-playing speaker, so `active` stays
    // true and a barge-in (a VAD blip is enough) cleared a caption that had been
    // spoken - 2 runs in 22 on 9532f34, measured. Gating the settle as well
    // was tried and rejected: it suppresses the follow-up restart too (4 of 14 runs
    // then timed out waiting for `listening`).
    if (!wireFinal) teleprompter.clear();
  }
  speaker.stop();
  voice?.mic?.setMonitor(false);
}
const teleprompter = new Teleprompter();
teleprompter.setSpeakerPlaying(() => speaker.playing > 0);
// The caption advances on played audio time, not on the wall clock (B-15).
teleprompter.setClock(() => speaker.clock());
// The local loop's phase, so a reply that never resolves names its stuck await in the
// caption state a probe reads (B-15, run 49021811728).
teleprompter.setReplyPhase(() => voice?.phase || null);
// The speaker's own end event, so a caption waiting for its last clip is not waiting for
// a timer: an occluded WebView2 throttles page timers to about one a minute (B-15, run
// 49027087576), while `onended` still fires. `whenDrained()` is a guard-wrapped promise,
// so this hands back an unsubscribe instead of leaving the callback registered.
teleprompter.setSpeakerIdle((done) => {
  let live = true;
  speaker.whenDrained().then(() => { if (live) done(); });
  return () => { live = false; };
});
// P0-11: the typewriter ships on; Settings can turn it off and the choice persists.
teleprompter.setTypewriter(config.typewriter !== false);
// Layout tests need a caption on demand; without one the strip is correctly invisible.
window.__jarvisCaptionShow = (text) => teleprompter.show(text);
// Test hook: hold the caption at the state it would show `seconds` into the reply's audio, using
// the real reveal and render path (no hand-set text). Used to capture the mid-word state Rishan
// asked to see, and by the typewriter test.
window.__jarvisCaptionAt = (seconds) => {
  const chars = teleprompter.wordsAt(Number(seconds));
  if (chars === null) return null;
  teleprompter.shown = chars;
  teleprompter.typing = false;
  teleprompter.el?.classList.add('active');
  teleprompter.render();
  return chars;
};
// No `__jarvisCaptionInstant` hook here any more: the `Teleprompter.show()` now
// lays the probe line out finished itself (wordTable cleared, shown = target.length,
// typing = false, publish for the probes), which is the right place for it. The
// geometry matrix still measures a finished paragraph, and layout probes call
// `__jarvisCaptionShow` like any other test aid.

window.__jarvisCaptionWords = (words) => teleprompter.setWords(words);
// Test aid, alongside the one above: the strip paces itself from the clip lengths
// the speaker reports per sentence, so a headless run with no audio device has to
// hand it the same numbers the audio path would. ui/tests/caption_behaviour.py uses
// this; it is not a user setting and nothing calls it at runtime.
window.__jarvisCaptionClip = (chars) => teleprompter.clip(chars);

function notify(text) {
  try {
    window.notify?.(text);
  } catch {
    /* baseline notify needs the DOM, which is there */
  }
}

function setState(state) {
  try {
    UI().setState?.(state);
  } catch {
    /* engine not ready */
  }
}

// V8.1 F02: the user's words get their own compact, always-expiring line.
//
// 8.0 fed user input through the baseline's `j18transcript`, which only started its
// 4.5 s timer when `temporary=true` — and `spoken=false` for user input. The result
// was a bordered, full-width box at z-900 that stayed on screen through unrelated
// views and covered menus (E02/E04). The spec keeps the user's utterance in history
// but shows it live in a small lower-centre line: two lines max, no border, gone once
// it is final or acknowledged. Nothing here can outlive its timer.
const userLine = (() => {
  let el = null;
  let timer = 0;
  const ensure = () => {
    if (el) return el;
    el = document.createElement('div');
    el.id = 'jr-user-line';
    el.className = 'jr-user-line';
    el.setAttribute('role', 'status');
    el.setAttribute('aria-live', 'polite');
    el.innerHTML = '<span></span>';
    document.body.append(el);
    return el;
  };
  const hide = () => {
    clearTimeout(timer);
    if (!el) return;
    // Emptying the text with the class, not 400 ms later: a chained timer could
    // lose its turn under a heavy frame, and F02's whole point is that the line
    // cannot outlive its hold. The opacity transition still fades the removal.
    el.classList.remove('active');
    el.dataset.state = 'idle';
    el.querySelector('span').textContent = '';
  };
  return {
    show(text, hold = 2200) {
      const line = String(text || '').trim();
      if (!line) return hide();
      const node = ensure();
      node.querySelector('span').textContent = line.slice(0, 280);
      node.dataset.state = 'partial';
      node.classList.add('active');
      clearTimeout(timer);
      timer = setTimeout(hide, hold);
    },
    settle() {
      if (!el) return;
      el.dataset.state = 'final';
      clearTimeout(timer);
      timer = setTimeout(hide, 1200);
    },
    clear: hide,
  };
})();

// Compatibility hook for the baseline's remaining transcript calls (cloud events,
// the legacy SpeechRecognition path). Assistant speech is owned by the teleprompter,
// so a temporary line is deliberately ignored here: rendering it again is exactly the
// duplicate caption F02 removes. User text and an empty string still route through.
window.__jarvisTranscript = (text, temporary = false) => {
  if (temporary) return;
  userLine.show(text);
};

function caption(text, spoken = false) {
  // The typewriter only ever types what Jarvis says, never the user's words.
  if (spoken) {
    lastSpokenAt = performance.now();
    // The turn has been acknowledged: the user's line is history now, not overlay.
    userLine.clear();
    // 'socket' owner: a spoken voice-loop reply owns the caption for this turn, so
    // the same words arriving again over the socket must not restart it.
    teleprompter.say(text, 'socket');
    return;
  }
  userLine.show(text);
}

// ------------------------------------------------------------------- speaker

// A local clip has no wire turn to end it, so its own end must not be undone by a
// late level callback: the baseline's setAudioLevel asserts SPEAKING for any level
// (index.html:1253). Muted after the local line settles, cleared by the next reply.
let levelsMuted = false;

const speaker = new Speaker({
  // The core only returns to standby when the last queued sentence has played,
  // otherwise a late PCM frame leaves it stuck in "speaking".
  onIdle: () => finishWireReply(),
  onLevel: (level) => {
    if (levelsMuted) return;
    try {
      UI().setAudioLevel?.(level);
    } catch {
      /* engine not ready */
    }
  },
});

// The voice loop synthesises one clip per sentence and pushes it straight into the
// speaker, so this wrapper is the one place that sees both a clip's audio and the
// characters that audio speaks. The clip carries its own count (`frame.chars`), because
// a shared queue can only lose that pairing: run 48695708046 measured a caption with
// 16.4 s of audio against a reply that played ~24.6 s (drift 8.2), and a clip frame whose
// count was missing booked its audio NOWHERE - neither the caption nor its timeline - so
// the rest of the text was mapped onto audio the reply did not have. Streaming socket
// frames have no count and keep their own behaviour (they spread the line over the
// scheduled seconds instead).
// 24 kHz, 16-bit mono = 48 000 bytes per second.
const pushFrame = speaker.push.bind(speaker);
speaker.push = (frame) => {
  const decoded = speaker.decode(frame.body);
  const duration = decoded.samples.length / decoded.rate;
  if (frame.clip) {
    // The frame's own count wins; the queue is the fallback for a producer that predates
    // it, and the remaining characters are the last resort, so no clip is ever unbooked.
    const own = Number(frame.chars);
    const count = (Number.isFinite(own) && own > 0 ? own : teleprompter.takeClip())
      || teleprompter.restChars();
    traceWire({ ev: 'frame', turn: null, owner: 'voice', chars: count, clock: speaker.clock() });
    teleprompter.audio(duration, count);
  } else {
    teleprompter.audio(duration);
  }
  return pushFrame({ ...frame, decoded });
};

// ------------------------------------------------------------------- voice in

// The voice loop is the (`voice/index.js`): one microphone session, adaptive
// VAD with pre-roll, wake word, sentence-pipelined TTS and barge-in. `audio.js`
// keeps only the PCM speaker, because the loop drives the playback queue.
let voice = null;
let pttHeld = false;
let pttIntent = 0;
let dockStarting = false;

// Created eagerly, started lazily: the QA (and the Settings panel) want to
// see the loop object before any microphone is opened, and the mic must stay
// closed until the user asks for it.
// ------------------------------------------------ listening feedback (P0-13, P0-14)
// The glow follows the microphone, not the assistant: it is on only while the mic is
// listening, its halo scales with the real level, and it fades in/out under 150 ms. The
// chime plays once at the *start* of a listen, whether the wake word, the dock or the
// hotkey started it, and it announces itself to the mic path so STT cannot hear it.
const CHIME_URL = './assets/listening-chime.wav';
let chimeContext = null;
let chimeBuffer = null;
let chimeLoading = null;
let listeningNow = false;

function setListeningGlow(on, level) {
  const body = document.body;
  if (!body) return;
  body.classList.toggle('jr-listening', Boolean(on));
  if (typeof level === 'number' && Number.isFinite(level)) {
    body.style.setProperty('--jr-mic', Math.max(0, Math.min(1, level)).toFixed(3));
  }
  if (!on) body.style.setProperty('--jr-mic', '0');
}

function loadChime() {
  // Order matters: the first call must start the fetch. (An earlier version returned
  // `Promise.resolve(null)` here and never loaded anything; the chime only played when a
  // later call happened to land after a previous load.)
  if (chimeBuffer) return Promise.resolve(chimeBuffer);
  if (chimeLoading) return chimeLoading;
  chimeLoading = (async () => {
    try {
      const response = await fetch(CHIME_URL);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const bytes = await response.arrayBuffer();
      chimeContext = chimeContext || new (window.AudioContext || window.webkitAudioContext)();
      chimeBuffer = await chimeContext.decodeAudioData(bytes);
    } catch (error) {
      // A missing chime is a quiet failure by design: listening still works.
      chimeLoading = null;
      console.warn('[jarvis] listening chime unavailable', short(error));
    }
    return chimeBuffer;
  })();
  return chimeLoading;
}

/** Play the listening chime. Returns false when switched off or not loaded yet.
 *  `window.__jrChimeUntil` is the mic-side guard: the loop must ignore input until then
 *  (or rely on echo cancellation), so the chime never becomes a transcript. */
function playChime() {
  if (config.listeningChime === false) return false;
  if (!chimeBuffer || !chimeContext) {
    loadChime().catch(() => {}); // never play a delayed cue over an active recording
    return false;
  }
  try {
    if (chimeContext.state === 'suspended') chimeContext.resume().catch(() => {});
    const source = chimeContext.createBufferSource();
    source.buffer = chimeBuffer;
    const volume = chimeContext.createGain();
    volume.gain.value = 0.32;
    source.connect(volume);
    volume.connect(chimeContext.destination);
    source.onended = () => { source.disconnect(); volume.disconnect(); };
    source.start();
    // Guard = the tone plus a 120 ms tail (three 2048-sample blocks at 48 kHz):
    // the VAD must not append blocks until then, or he wakes himself on his own chime.
    // Echo cancellation is a preference, never the mechanism — it is driver-dependent.
    window.__jrChimeUntil = performance.now() + chimeBuffer.duration * 1000 + 120;
    window.__jrChimePlays = (window.__jrChimePlays || 0) + 1;
    return true;
  } catch (error) {
    console.warn('[jarvis] chime could not play', short(error));
    return false;
  }
}

// Exposed for the listening-feedback test and for any future surface (miniplayer) that
// drives state without going through the voice loop.
window.__jarvisListeningChanged = (next) => listeningChanged(next);

function listeningChanged(next, cue = true) {
  const on = next === 'listening';
  if (on && !listeningNow) {
    setListeningGlow(true, 0);
    if (cue) playChime();
  } else if (!on && listeningNow) {
    setListeningGlow(false);
  }
  listeningNow = on;
}

// F11: one handle so the persona switch can retarget the TTS voice in place.
let ttsHandle = null;
// F07 diagnostics: the live score, throttled to two updates a second.
let wakeScoreShownAt = 0;

/**
 * Apply a persona (theme -> persona -> voice) and persist it. Called when the
 * theme changes and from the settings preview, so the visual theme and the voice
 * can never drift apart again.
 */
function applyPersona(theme, { persist = true } = {}) {
  const persona = personaFor(theme);
  const nextVoice = voiceFor(persona);
  // Persist the canonical theme, not whatever string the caller passed: a legacy
  // theme id ('default', '', 'gold') would otherwise be saved and replayed on boot.
  const canonical = persona === 'rose' ? 'rose' : 'jarvis';
  config.persona = persona;
  config.voice = nextVoice;
  ttsHandle?.setVoice?.(nextVoice);
  if (persist) saveConfig({ persona, voice: nextVoice, theme: canonical });
  const select = document.querySelector('#jr-set-persona');
  if (select) select.value = persona;
  return { persona, voice: nextVoice };
}

function makeVoice() {
  if (voice) return voice;
  const tts = createTts({
    provider: config.ttsProvider || 'server',
    // Loopback port of the on-device engine.
    port: config.voicePort || 8790,
    // F11: the persona's voice, sent end-to-end to the speech route.
    voice: config.voice || voiceFor(personaFor(config.theme)),
    onNotice: (text) => notify(text),
  });
  ttsHandle = tts;
  voice = createVoice({
    speaker,
    utterance: (wav, { signal }) => api.utterance(wav, {
      transcribeOnly: Boolean(realtime.features?.transcribe_only
        && realtime.socket?.readyState === WebSocket.OPEN && tts.provider === 'server'),
      signal,
    }),
    onRequest: (text, { signal }) => ask(text, { logged: true, voiceSignal: signal }),
    onSpoken: (text) => { try { window.addLog?.('Jarvis', text); } catch { /* history is optional */ } },
    // One seam for the voice route: Rishan is replacing the engine, so the client
    // asks for a clip and never names an engine. See ui/src/tts.js.
    speech: (text, options) => tts.clip(text, options),
    // Commands are flat frames; the bridge's emitCmd already knows that and the
    // server reads `name` at the top level.
    command: (name) => {
      if (name === 'interrupt') stopWireReply();
    },
    onState: (next) => {
      setState(next);
      listeningChanged(next, voice?.feedbackCue !== false);
    },
    // F07: a wake word nobody can inspect is a wake word nobody can trust. The
    // settings pane shows the last score against its threshold, so a phrase that
    // is not being heard says so instead of looking armed.
    onWakeScore: (score) => {
      const now = performance.now();
      if (now - wakeScoreShownAt < 500) return;
      wakeScoreShownAt = now;
      const el = document.querySelector('#jr-set-wake-live');
      if (!el) return;
      const detector = voice?.wake;
      const threshold = detector?.head?.threshold ?? detector?.threshold ?? config.wakeThreshold;
      el.textContent = `Listening: last score ${Number(score).toFixed(2)}, threshold ${Number(threshold).toFixed(2)}, engine ${detector?.mode || 'off'}. Say “${displayPhrase(config.wakePhrase)}” to test it.`;
    },
    onLevel: (level) => {
      // The glow follows the microphone while listening (P0-13); speech levels keep
      // their existing route below.
      if (listeningNow) setListeningGlow(true, level);
      // The baseline's setAudioLevel means "the assistant is speaking" — it flips
      // the core to SPEAKING. Feeding the microphone into it made the UI claim to
      // be speaking while it was listening, so mic levels only drive it during
      // playback (where the level is barge-in feedback).
      if (!speaker.playing) return;
      try {
        UI().setAudioLevel?.(level);
      } catch {
        /* engine not ready */
      }
    },
    onTranscript: (text) => {
      caption(text, false);
      try { window.addLog?.('You', text); } catch { /* history is optional */ }
    },
    onNotice: (text) => notify(text),
    wakeWord: Boolean(config.wakeWord),
    // Same phrase as config's default: an absent setting must not leave hands-free on a
    // phrase the bundled model cannot hear.
    wakePhrase: config.wakePhrase || 'hey jarvis',
    wakeThreshold: Number(config.wakeThreshold) || 0.55,
  });
  voice.deviceId = config.micDeviceId || '';
  // The loop speaks sentence by sentence through the same speaker; wrap its
  // speak() so the caption types exactly what is being synthesised. It synthesises
  // one clip per sentence, so the caption also needs each clip's character count:
  // without it the rate was `whole reply / first sentence's audio` and a long
  // answer typed itself out in 7 s against 37 s of speech.
  const speak = voice.speak.bind(voice);
  voice.speak = async (text, options) => {
    // A local reply owns the speaker from here. If a socket reply has already delivered
    // its final text (`wireDone`) and its audio is still playing, its deferred
    // finishWireReply() runs when THIS reply's first clip drains: it resets this
    // utterance's clock and ends the stream, so the sentence loop's remaining clips are
    // booked against a fresh timeline. That is B-15 on Windows (run 49009742563: target
    // 332, shown 110, scheduled frozen at clip one's 6.75 s, driver audio). Retire the
    // finished socket reply now, without telling the server to stop a turn that is over;
    // tell it only if a turn is genuinely still open.
    if (wireDone) stopWireReply({ notifyServer: false });
    else if (wireTurn) stopWireReply();
    // The local voice path's reply boundary: it synthesises one clip per sentence with a
    // fetch between them, so only this call can say "a new reply starts here".
    speaker.resetUtteranceClock();
    teleprompter.say(text, 'voice', { streaming: true });
    // The caption's seam, for the local path too: a wire trace used to hold only socket
    // turns, so the one path B-15 measures was invisible in the artifact.
    traceWire({ ev: 'segment', turn: null, owner: 'voice', chars: String(text || '').length,
      words: splitSentences(text).length });
    try { return await speak(text, options); }
    finally { if (!options?.signal?.aborted) teleprompter.endStream(); }
  };
  return voice;
}

async function ensureVoice() {
  const loop = makeVoice();
  if (loop.mic) return loop;
  await loop.start();
  return loop;
}

const currentVoice = () => makeVoice();

// Always-listening is opt-in and off by default: it opens the microphone at
// launch, which has to be Rishan's choice, not a default nobody noticed.
async function setAlwaysListening(on) {
  const loop = on ? await ensureVoice() : makeVoice();
  if (on && !loop?.mic) return false; // no microphone at all; onNotice already said so
  if (on) {
    const model = await loop.loadWake();
    if (!model) {
      notify('Wake word model did not load; push-to-talk still works.');
      loop.setWakeEnabled(false);
      return false;
    }
  }
  loop.setWakeEnabled(on);
  if (on) {
    const phrase = displayPhrase(config.wakePhrase);
    const mode = loop.wakeMode;
    notify(mode === 'model' || mode === 'local'
      ? `Listening for “${phrase}”.`
      : `Listening for “Hey Jarvis”. Use the mic button for other phrases.`);
  } else {
    notify('Always-listening off.');
  }
  return Boolean(on);
}

// The dock's microphone button, pointed at the real loop.
//
// Until now it ran the baseline's `voice()`, which built a
// `SpeechRecognition` — an API WebView2 does not have — so the button could only
// ever print "Speech recognition unavailable" and no voice turn ran on Windows.
// The loop in ../voice/index.js has worked all along: getUserMedia, RMS voice
// activity detection, 16 kHz WAV, POST /v1/utterance. This is the missing wire
// between the two, and the reason the string is now gone from the UI source.
function bindDockVoice() {
  const oneShot = async () => {
    const loop = currentVoice();
    if (dockStarting || loop.mic?.recording) {
      stopWireReply();
      loop.stop();
      return;
    }
    dockStarting = true;
    try {
      // Audio output and the cue are unlocked by the user's click. The actual
      // listening indication only happens after a microphone stream opens.
      speaker.resume().catch(() => {});
      chimeContext?.resume().catch(() => {});
      await ensureVoice();
      if (!loop.mic) return;
      loop.cancelWork();
      stopWireReply();
      loop.capture();
    } finally { dockStarting = false; }
  };
  window.JarvisVoice = () => {
    oneShot().catch((error) => notify(`Voice could not start: ${short(error)}`));
  };
  // `actions` is a lexical const in the baseline's classic script, so a module
  // cannot reach it by name; the dock looks up actions.voice at click time, so
  // replacing the entry is enough and leaves the rest of the table alone.
  try {
    window.eval('actions.voice = () => window.JarvisVoice()');
  } catch {
    /* the 8.0 UI calls window.JarvisVoice directly */
  }
}

async function startPushToTalk() {
  if (pttHeld) return false;
  pttHeld = true; // release may happen before getUserMedia returns
  const intent = ++pttIntent;
  speaker.resume().catch(() => {});
  chimeContext?.resume().catch(() => {});
  const loop = await ensureVoice();
  if (!pttHeld || intent !== pttIntent || !loop?.mic) {
    if (intent === pttIntent) {
      pttHeld = false;
      loop?.closeIfIdle();
    }
    return false;
  }
  loop.cancelWork();
  loop.mic.cancel();
  stopWireReply();
  return loop.hold();
}

function stopPushToTalk() {
  if (!pttHeld) return;
  pttHeld = false;
  voice?.release();
}

// ------------------------------------------------------------------ realtime

const realtime = new Realtime({
  onStatus: (status, detail) => {
    if ((status === 'offline' || status === 'blocked') && (socketReply || wireTurn)) {
      settleSocket(new Error('Connection lost during the reply'));
      stopWireReply({ notifyServer: false });
      setState('standby');
    }
    setLink(status, detail);
  },
  onHello: (payload) => {
    // Kept for tests and for the Settings panel: what this client told the server
    // it can do is worth being able to read back.
    window.__lastHello = payload;
    STATUS.build = payload.build || STATUS.build;
    STATUS.model = payload.model || STATUS.model;
    setLink('online');
    // First run: only once the app is actually online, and only once per profile.
    import('./firstrun.js')
      .then((module) => {
        if (module.shouldShowFirstRun()) setTimeout(() => module.openFirstRun({}), 1200);
      })
      .catch(() => {});
    // Boot is over: the greeting replaces the "connecting" caption, once per launch.
    if (!sessionStorage.getItem('jr-greeted')) {
      sessionStorage.setItem('jr-greeted', '1');
      // Time of day in Berlin, not a fixed "good morning" at 21:40 (V8.2 greetings).
      setTimeout(() => { if (!socketReply && !wireTurn && !voice?.busy && !voice?.mic?.recording) ask(greetingPrompt()).catch(() => {}); }, 600);
    }
  },
  onReset: () => {
    caption('Connection resumed with a gap; the view was reset.', true);
    UI().clear?.();
  },
  onAudio: (frame) => {
    // The metadata belongs to the whole segment, not to its first frame. Consuming it
    // here meant a second frame from an interrupted turn arrived with no turn id, so
    // both guards below fell through and the audio went into the speaker anyway.
    const meta = wireSegment;
    const first = Boolean(meta) && !wireAttached;
    if (meta) wireAttached = true;
    if (wireRefuses(meta?.turn_id) || (meta?.turn_id && interruptedTurns.has(meta.turn_id))) return;
    if (meta?.turn_id && wireTurn && meta.turn_id !== wireTurn) return;
    wireEventAt = performance.now();
    if (first) traceWire({ ev: 'frame', turn: meta?.turn_id || null, clock: speaker.clock() });
    levelsMuted = false; // a real reply owns the core again
    if (first && meta.sample_rate_hz) speaker.setTtsRate(meta.sample_rate_hz);
    if (first && meta.words?.length) teleprompter.setWords(meta.words, { partial: true });
    if (socketReply?.resolve && voice?.state !== 'speaking') {
      voice?.setState('speaking');
      voice?.mic?.setMonitor(voice.bargeIn);
    } else setState('speaking');
    try {
      speaker.push(frame);
    } catch (error) {
      notify(`Audio playback failed: ${short(error)}`);
    }
  },
  onEvent: (type, payload) => {
    routeEvent(type, payload);
  },
  onTool: async ({ name, args, deadlineMs }) => {
    // Native UI control: the server asks, the client acts, the answer goes back.
    const result = await runTool(name, args, deadlineMs);
    notebook.tools.push({ name, args, at: Date.now() });
    return result;
  },
});

function routeEvent(type, payload) {
  const ui = UI();
  switch (type) {
    case 'addressee':
      if (payload.label === 'about_jarvis') setState('processing');
      break;
    case 'state.beginAssistant':
      wireEventAt = performance.now();
      if (payload.turn_id && interruptedTurns.has(payload.turn_id)) break;
      // A reply starts here, so the speaker's clock starts here too. This is the boundary
      // a frame cannot see: the previous reply's `origin` would otherwise still be running.
      speaker.resetUtteranceClock();
      // A fresh turn id means the turn that raised the latch is over. This used to break
      // out instead, which left the latch set with nothing downstream able to clear it.
      if (wireBlockedFor && payload.turn_id && payload.turn_id !== wireBlockedFor) wireBlockedFor = null;
      wireDone = false;
      wireTurn = payload.turn_id || null;
      wireFinal = false;
      wireSegment = null;
      wireAttached = false;
      speaker.stop();
      teleprompter.clear();
      setState('processing');
      document.querySelector('#w-response')?.remove();
      break;
    case 'state.appendAssistant': {
      wireEventAt = performance.now();
      if (wireRefuses(payload.turn_id) || interruptedTurns.has(payload.turn_id)
        || (wireTurn && payload.turn_id && wireTurn !== payload.turn_id)) break;
      // The released backend sends `delta`, not `text`. Never treat assistant
      // deltas as new user transcripts; they extend the same spoken caption.
      const delta = payload.delta ?? payload.text;
      if (typeof delta === 'string' && delta) {
        if (teleprompter.owner === 'socket') teleprompter.append(delta, 'socket');
        else teleprompter.say(delta, 'socket', { streaming: true });
      }
      if (Array.isArray(payload.words) && payload.words.length) teleprompter.setWords(payload.words, { partial: true });
      break;
    }
    case 'speech.segment':
      wireEventAt = performance.now();
      wireSegment = payload;
      wireAttached = false;
      traceWire({ ev: 'segment', turn: payload.turn_id || null, words: payload.words?.length || 0,
        rate: payload.sample_rate_hz || null, chars: payload.text?.length || null });
      break;
    case 'state.endAssistant':
      releaseWireBlock(payload.turn_id);
      break;
    case 'state.setMediaTab':
      break;
    case 'turn.done': {
      wireEventAt = performance.now();
      traceWire({ ev: 'turn.done', turn: payload.turn_id || null, clock: speaker.clock(),
        caption: window.__jarvisCaption || null });
      // The interrupted turn's own done: it is over, so the latch goes with it, and the
      // reply is still not shown (it was interrupted).
      if (payload.turn_id && wireBlockedFor === payload.turn_id) {
        traceWire({ ev: 'turn.done.refused', turn: payload.turn_id, why: 'the interrupted turn\'s own done' });
        wireBlockedFor = null;
        break;
      }
      const refusal = wireRefuses(payload.turn_id) || interruptedTurns.has(payload.turn_id)
        || (wireTurn && payload.turn_id && wireTurn !== payload.turn_id);
      if (refusal) {
        // Written down, not just dropped. Run 48696710139's first row waited 60 s for a turn
        // while this handler was quietly refusing the greeting's, and the trace could not tell
        // the two apart because the entry above is written before the guards.
        traceWire({ ev: 'turn.done.refused', turn: payload.turn_id || null,
          why: wireRefuses(payload.turn_id) ? 'latch'
            : (interruptedTurns.has(payload.turn_id) ? 'interrupted turn' : `wireTurn is ${wireTurn}`) });
        break;
      }
      const spoken = payload.spoken || payload.text || teleprompter.target;
      if (spoken) {
        teleprompter.finalize(spoken, payload.words);
        lastSpokenAt = performance.now();
        try { window.addLog?.('Jarvis', spoken); } catch { /* history is optional */ }
      }
      notebook.turns.push({
        at: Date.now(), cost: payload.cost_usd, ms: payload.ms,
        firstAudio: payload.first_audio_ms, tools: payload.tools || [], spoken,
      });
      if (payload.tools?.length) {
        try { window.addLog?.('Jarvis', `tool: ${payload.tools.join(', ')}`); } catch { /* optional */ }
      }
      wireDone = payload;
      wireFinal = true;
      finishWireReply();
      break;
    }
    // Server-driven research sections (notes/contract-changes.md). With no events the
    // layer draws nothing, which is the whole of P0-5.
    case 'research.start':
    case 'research.section':
    case 'research.done':
    case 'research.cancel':
      window.JarvisResearch?.apply(payload);
      break;

    case 'turn.error':
      if (wireRefuses(payload.turn_id) || interruptedTurns.has(payload.turn_id)) break;
      const message = payload.message || payload.code || 'Turn failed';
      const isVoice = Boolean(socketReply?.resolve);
      settleSocket(new Error(message));
      stopWireReply({ notifyServer: false });
      setState('standby');
      if (!isVoice) notify(message);
      break;
    case 'sys.cmdAck':
      if (payload.id === socketReply?.id && payload.status === 'rejected') {
        const error = new Error(payload.detail || payload.reason || 'Turn was rejected');
        const isVoice = Boolean(socketReply.resolve);
        settleSocket(error);
        setState('standby');
        if (!isVoice) notify(error.message);
      }
      break;
    case 'notification':
      notify(payload.text || 'Notification');
      break;
    case 'vision.objects':
      ui.receive?.({ type, payload });
      break;
    case 'vision.ocr':
    case 'vision.components':
    case 'circuit.analysis':
    case 'pcb.review':
      ui.receive?.({ type, payload });
      break;
    case 'window.show':
    case 'window.close':
    case 'map.navigate':
    case 'map.events':
    case 'vision.objects':
      ui.receive?.({ type, payload });
      break;
    default:
      break;
  }
}

// The baseline speaks through the browser's speechSynthesis. WebView2 has none, so
// every reply fired its onerror and showed "Browser speech unavailable" — visible
// on Rishan's first answer. Audio is the server's job (streamed PCM) or the voice
// loop's, so the only thing left for this hook to do is the core animation.
window.speakText = (text) => {
  const ms = Math.min(9000, 900 + String(text || '').length * 55);
  try {
    window.JarvisUI?.setState?.('speaking');
  } catch {
    /* engine not ready */
  }
  clearTimeout(window.__jrSpeakEnd);
  window.__jrSpeakEnd = setTimeout(() => {
    try {
      window.JarvisUI?.setState?.('standby');
    } catch {
      /* engine not ready */
    }
  }, ms);
};

// The baseline still has one path that opens its "Assistant response" card — the
// local-command fallback inside execute(). With the typewriter caption there is no
// room for a second centred box of the same words, so while a caption is on screen
// that card is removed on sight. (It is a HUD window, not data; nothing is lost.)
const responseWatcher = new MutationObserver(() => {
  const card = document.querySelector('#w-response');
  if (!card) return;
  if (document.querySelector('#jr-caption.active') || performance.now() - lastSpokenAt < 6000) {
    card.remove();
  }
});
let lastSpokenAt = 0;
responseWatcher.observe(document.body, { childList: true, subtree: true });

// --------------------------------------------------------------------- toasts

let toastStack = null;

function toast(text, kind = 'info') {
  // Short human line, full text behind Details. Truncating the only copy (the old
  // 120-character `short()`) is what made the sign-in failure unreadable.
  const full = String(text || '');
  if (!toastStack) {
    toastStack = document.createElement('div');
    toastStack.className = 'jr-toast-stack';
    document.body.append(toastStack);
  }
  const element = document.createElement('div');
  element.className = 'jr-toast';
  element.dataset.kind = kind;
  const line = document.createElement('p');
  line.className = 'jr-toast-line';
  line.textContent = full.length > 110 ? `${full.slice(0, 108)}…` : full;
  element.append(line);
  if (full.length > 110) {
    const details = document.createElement('button');
    details.type = 'button';
    details.className = 'jr-toast-details';
    details.textContent = 'Details';
    const body = document.createElement('pre');
    body.className = 'jr-toast-body';
    body.hidden = true;
    body.textContent = full;
    details.onclick = () => {
      body.hidden = !body.hidden;
      details.textContent = body.hidden ? 'Details' : 'Hide';
      element.dataset.open = String(!body.hidden);
    };
    element.append(details, body);
  }
  const doctor = document.createElement('button');
  doctor.type = 'button';
  doctor.className = 'jr-toast-details';
  doctor.textContent = 'Doctor';
  doctor.onclick = () => {
    element.remove();
    window.__jarvisDoctor?.();
  };
  element.append(doctor);
  toastStack.append(element);
  const dwell = full.length > 110 ? 9000 : 4200;
  setTimeout(() => {
    element.style.opacity = '0';
    element.style.transition = 'opacity 160ms ease';
    setTimeout(() => element.remove(), 180);
  }, dwell);
}

document.addEventListener('jarvis:toast', (event) => toast(event.detail?.text, event.detail?.kind));

// ------------------------------------------------------------------ link pill

let linkElement = null;
let bannerElement = null;

// ------------------------------------------------------------------- status
// One source of truth for "is Jarvis reachable", painted in the footer, the pill
// and the boot banner. Phases: starting → connecting → online | offline(reason).
// B-05: the old build sat on "Jarvis is starting." forever when the socket never
// answered, and the only clue was a footer word.
const STATUS = {
  phase: 'starting',
  detail: '',
  latency: null,
  model: '',
  build: '',
  since: performance.now(),
};

function statusLabel() {
  return {
    starting: 'STARTING',
    connecting: 'CONNECTING',
    online: 'ONLINE',
    offline: 'OFFLINE',
    blocked: 'DEVICE REFUSED',
  }[STATUS.phase] || 'UNKNOWN';
}

function statusDetail() {
  if (STATUS.phase === 'online') {
    return [
      STATUS.latency != null ? `${STATUS.latency} ms` : null,
      STATUS.model || null,
      STATUS.build ? `v${STATUS.build}` : null,
    ].filter(Boolean).join(' · ');
  }
  return STATUS.detail || '';
}

function renderStatus() {
  const foot = document.querySelector('#jr-foot-link');
  const line = statusDetail();
  if (foot) {
    foot.textContent = line ? `${statusLabel()} · ${line}` : statusLabel();
    foot.dataset.state = STATUS.phase;
    foot.title = line || statusLabel();
  }
  if (STATUS.phase === 'online') {
    linkElement?.remove();
    linkElement = null;
    if (bannerElement) bannerElement.hidden = true;
    return;
  }
  if (STATUS.phase === 'starting' || STATUS.phase === 'connecting') {
    // A boot that is still trying is not a failure yet: no alarm while connecting.
    if (bannerElement) bannerElement.hidden = true;
    return;
  }
  // Offline or refused: a banner that says what happened and offers the two actions
  // that can actually fix it.
  if (!bannerElement) {
    bannerElement = document.createElement('div');
    bannerElement.id = 'jr-boot-banner';
    bannerElement.setAttribute('role', 'alert');
    bannerElement.innerHTML = `
      <div class="jrb-copy"><b data-label>OFFLINE</b><span data-why></span></div>
      <div class="jrb-actions">
        <button type="button" class="techbtn" data-reconnect>Reconnect</button>
        <button type="button" class="techbtn" data-doctor>Run Doctor</button>
      </div>`;
    document.body.append(bannerElement);
    bannerElement.querySelector('[data-reconnect]').onclick = () => reconnect();
    bannerElement.querySelector('[data-doctor]').onclick = () => openDoctor();
  }
  bannerElement.hidden = false;
  bannerElement.dataset.state = STATUS.phase;
  bannerElement.querySelector('[data-label]').textContent = statusLabel();
  bannerElement.querySelector('[data-why]').textContent = line;
}

function setLink(status, detail = '') {
  STATUS.phase = status;
  STATUS.detail = detail;
  if (status !== 'online') STATUS.since = performance.now();
  renderStatus();
  // B-05: say what is happening, and take it away again when it is over. A boot
  // caption that never changes is what Rishan saw ("Jarvis is starting." forever).
  if (status === 'connecting' && !teleprompter.typing) {
    teleprompter.say('Connecting to Jarvis…');
  } else if (status === 'offline' || status === 'blocked') {
    teleprompter.clear();
  }
}

async function reconnect() {
  setLink('connecting', 'trying again…');
  try {
    const started = performance.now();
    const health = await api.health();
    STATUS.latency = Math.round(performance.now() - started);
    STATUS.model = health?.model || STATUS.model;
    STATUS.build = health?.build || STATUS.build;
    await api.ensureAccessToken(true);
    realtime.start();
  } catch (error) {
    setLink('offline', short(error));
  }
}

function openDoctor() {
  import('./doctor.js')
    .then((module) => module.openDoctor({ status: STATUS, api, config, reconnect, notify }))
    .catch((error) => notify(`Doctor unavailable: ${short(error)}`));
}

window.__jarvisDoctor = openDoctor;
window.__jarvisStatus = STATUS;

// -------------------------------------------------------------- text + voice

const LOOKS_AT_DESK = /\b(what(?:'s| is) this|what am i holding|identify this|look at this)\b/i;

async function ask(text, { logged = false, voiceSignal } = {}) {
  const question = String(text || '').trim();
  if (!question) return null;
  voiceSignal?.throwIfAborted();
  if (!voiceSignal) speaker.resume().catch(() => {});
  // A question about the thing in his hand is answered from the desk camera, not
  // from the model's imagination. If there is no frame, fall through to a normal
  // turn so he still gets an answer instead of a silent failure.
  if (LOOKS_AT_DESK.test(question)) {
    try {
      const seen = await identifyDeskFromVoice(question);
      if (seen) return { via: 'vision.desk', title: seen.title || seen.summary };
    } catch (error) {
      notify(`Desk view could not answer: ${short(error)}`);
    }
  }
  caption(question, false);
  if (!logged) {
    try {
      window.addLog?.('You', question);
    } catch {
      /* history is best-effort */
    }
  }
  setState('processing');
  try {
    voiceSignal?.throwIfAborted();
    // A socket turn streams state + audio; an HTTP turn does not. Prefer the
    // socket so the core actually animates, and fall back when it is down.
    if (realtime.socket?.readyState === WebSocket.OPEN) {
      // Only a reply that is still running needs an interrupt. `wireDone` means a reply
      // FINISHED, so including it here sent `interrupt` for a turn that was already over -
      // a command the server has no reason to like, and it was sent immediately before the
      // next `typeText`.
      let interruptedId = null;
      if (socketReply || wireTurn) {
        stopWireReply();
        interruptedId = wireBlockedFor;
        // ...and do not speak into the gap the interrupt leaves: a request sent straight
        // after it is swallowed by the server, which is how the first acceptance row failed
        // on three builds in a row.
        const quiet = await waitForWireQuiet(interruptedId);
        traceWire({ ev: 'ask.interrupt', id: interruptedId, quiet, waited: true });
      }
      // A request we are starting now owns the wire: whatever the previous interrupt
      // latched belongs to a turn that is over. Without this, the latch set by the
      // stopWireReply above outlives this turn's own audio.
      wireBlockedFor = null;
      const id = `ui-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
            // `directed` is the addressee hint: this turn came from a session the
      // user started (typed, push-to-talk, wake word or follow-up), so the server
      // must not ask "were you talking to me?" (F06).
      const accepted = realtime.emitCmd('typeText', { text: question, directed: true }, id);
      // Which route this question took, in the artifact. Run 48695708046's first row read
      // "never completed a turn" for a minute while everything else looked healthy, and
      // the two shapes that produce it - the socket refused the command and the client
      // answered over HTTP, or the socket took it and no turn.done ever came - are
      // indistinguishable from the symptom alone.
      traceWire({ ev: 'ask', id, accepted: Boolean(accepted),
        socket: realtime.socket?.readyState ?? null, chars: question.length });
      if (accepted) {
        // Old PCM after interruption remains blocked until beginAssistant for
        // this request. A fresh request without an interruption can accept audio
        // for legacy short replies that omit beginAssistant.
        if (voiceSignal) {
          return await new Promise((resolve, reject) => {
            const abort = () => stopWireReply();
            const timer = setTimeout(() => {
              settleSocket(new Error('Reply timed out'));
              stopWireReply();
              setState('standby');
            }, 120000);
            socketReply = { id, resolve, reject, signal: voiceSignal, abort, timer };
            voiceSignal.addEventListener('abort', abort, { once: true });
          });
        }
        const timer = setTimeout(() => {
          stopWireReply();
          setState('standby');
          notify('Reply timed out');
        }, 120000);
        socketReply = { id, timer };
        // A turn that never starts must not cost the caller its whole budget. The socket
        // accepted this command (runs 48695708046, 48696710139) and then said nothing at all
        // for the next 60 s, while the question that followed was answered normally. Keyed to
        // "the server said nothing since we sent it", not to turn ids: the server names its
        // own turns (`01a26517-...`) and never echoes ours, so an id comparison fires on every
        // healthy turn - measured on 48781050110, where it re-sent a question that had already
        // been answered and cleared the caption of the row that was measuring it.
        const sentAt = performance.now();
        const kickoff = setTimeout(() => {
          if (socketReply?.id !== id) return;
          if (wireEventAt >= sentAt) return;
          traceWire({ ev: 'ask.retry', id, after: 8000, lastEventAgo: Math.round(performance.now() - wireEventAt) });
          interruptedTurns.add(id);
          socketReply = null;
          clearTimeout(timer);
          ask(question, { logged: true }).catch(() => {});
        }, 8000);
        socketReply.kickoff = kickoff;
        return { via: 'socket', id };
      }
    }
    const result = await api.turn(
      question,
      {
        directed: true,
        wake: { word: displayPhrase(config.wakePhrase || 'jarvis'), addressed: true },
      },
      voiceSignal,
    );
    traceWire({ ev: 'ask', path: 'http-fallback', chars: question.length });
    voiceSignal?.throwIfAborted();
    const spoken = (typeof result.spoken === 'string' ? result.spoken : '') || result.text || result.reply || '';
    if (spoken) {
      try { window.addLog?.('Jarvis', spoken); } catch { /* history is optional */ }
      if (voiceSignal && voice) await voice.speak(spoken, { signal: voiceSignal });
      else { teleprompter.finalize(spoken); teleprompter.endStream(); }
    }
    setState('standby');
    return result;
  } catch (error) {
    if (error?.name !== 'AbortError' && !voiceSignal?.aborted) {
      setState('standby');
      if (!voiceSignal) notify(`Jarvis is unreachable: ${short(error)}`);
    }
    throw error;
  }
}

let researchLayer = null;
let researchOpening = null;

// One open at a time: a run arrives as several events in a row, and without this each apply
// saw a null layer, started its own open, and closed the one that was already drawing — the
// panels then appeared one at a time with the earlier ones thrown away.
function openResearchLayer() {
  if (researchOpening) return researchOpening;
  researchOpening = (async () => {
    const work = document.querySelector('.workspace');
    if (!work) throw new Error('no workspace');
    researchLayer?.close();
    const { openResearch } = await import('./research.js');
    researchLayer = openResearch({ root: work, notify, onClose: () => { researchLayer = null; } });
    return researchLayer;
  })().finally(() => {
    researchOpening = null;
  });
  return researchOpening;
}

function short(error) {
  return String(error?.message || error).slice(0, 120);
}

// The baseline owns the command bar and dock, but a typed sentence is not always
// a command. "open the map" is one. "open Deskview and tell me what you see" is a
// command *and* a question, and the question has to reach the model — the spoken
// path already behaves that way, because speech never passes through this handler.
// A word that asks for an answer instead of naming a view. Kept public: the QA
// harness pins it, and the mixed path below still needs it.
const CARRIES_A_QUESTION =
  /\b(and|then|what|why|how|who|which|when|where|tell|describe|explain|summari[sz]e|compare|understand|mean|see|look|say|says|saying|think)\b/i;

// The views the baseline's local table actually draws. Anything outside this list
// is not ours to claim: a place, a filter, a condition or a clause belongs to the
// model. Before this, "open the map in Amsterdam" matched the local table's map
// branch, drew a generic map and never reached the model, so the place was lost;
// 13 desktop-path rows failed exactly that way (B1-008, B2-002, ...).
const LOCAL_VIEWS = [
  'map', '3d map', 'three dimensional map', 'news', 'market', 'briefing',
  'flights', 'flight', 'aircraft', 'air traffic', 'planes', 'vision', 'camera',
  'research', 'settings', 'documents', 'document viewer', 'history', 'server',
  'deskview', 'desk', 'dock', 'clock', 'connection doctor', 'doctor',
].join('|');

const EXACT_LOCAL = [
  // "open the map", "show me the news", "hide flights", "hide the dock"
  new RegExp(
    `^(?:open|show|hide)\\s+(?:me\\s+)?(?:the\\s+|my\\s+|your\\s+)?(?:${LOCAL_VIEWS})(?:\\s+please)?$`,
  ),
  // "theme rose", "rose theme"
  /^(?:theme\s+(?:rose|red|jarvis|blue)|(?:rose|red|jarvis|blue)\s+(?:theme|appearance))(?: please)?$/,
  // nothing to name, so nothing to lose
  /^(?:clear|clear everything|clear the workspace|close all(?: views| windows)?|goodnight|standby|go to sleep|help)(?: please)?$/,
  /^(?:test|try)\s+(?:the\s+)?(?:voice|speech)(?: (?:animation|preview))?(?: please)?$/,
];

const LEADING_POLITE = /^(?:please|jarvis|hey jarvis|hey|ok|okay)[\s,]+/;
const TRAILING_POLITE = /[\s,]+(?:please|now|for now|for me)$/;

/** Lowercase, drop a closing question mark, strip politeness at either end. */
function normaliseCommand(text) {
  let value = String(text || '').toLowerCase().trim();
  if (/\?$/.test(value)) return null; // a question is never a command
  value = value.replace(/\s+/g, ' ').trim();
  let previous;
  do {
    previous = value;
    value = value.replace(LEADING_POLITE, '').replace(TRAILING_POLITE, '');
    value = value.replace(/[\s.,!;:]+$/g, '').trim();
  } while (value !== previous);
  return value;
}

/**
 * True only when the sentence is nothing but an exact local command, e.g.
 * "open the map" or "theme rose". Any extra content — a place, a filter, a
 * condition, "says …", a second clause — makes it a model turn.
 */
export function isCommandOnly(text) {
  const value = normaliseCommand(text);
  if (!value) return false;
  return EXACT_LOCAL.some((rule) => rule.test(value));
}
window.__jarvisIsCommandOnly = isCommandOnly;

// Run the baseline's command table for the command half of a sentence, but stop
// its catch-all line ("That command is local: …") speaking over the answer the
// model is about to give. Only that one sentence is dropped.
// `quiet` is the mixed-sentence case: the model turn logs the whole sentence once,
// so the local half must not put a shorter line or a canned reply in history.
// A command with nothing after it is the whole turn, so it keeps its own history
// line and gets a spoken one — see sayLocal().
function runLocalPart(text, { quiet = true } = {}) {
  const reply = window.reply;
  const log = window.addLog;
  const animate = window.speakText;
  let said = '';
  window.reply = (line) => {
    const value = String(line ?? '');
    // The pattern table's fallback sentence answers nothing; it is not a reply.
    if (/^that command is local/i.test(value)) return;
    said = value;
    if (quiet) return;
    // reply() also fires the animation-only speech hook; a spoken local turn owns
    // the core's state, so the hook would flip it to standby mid-clip.
    window.speakText = () => undefined;
    reply?.(value);
  };
  window.addLog = (...args) => { if (!quiet) log?.(...args); };
  try {
    window.execute?.(text);
  } finally {
    window.reply = reply;
    window.addLog = log;
    window.speakText = animate;
  }
  return said;
}

// A command-only turn has no server `turn_id`, so there is no streamed PCM for it and
// the browser's own speechSynthesis is absent in WebView2: the action would complete in
// silence. It gets its own line through the same speech seam a reply uses.
//
// Deliberately NOT `voice.speak()`: that path is the *server turn's* loop, and it starts
// by retiring the open wire reply and resetting the utterance clock. Used for a local
// line it blocked on the previous turn for 30+ s (B1-015/B1-021 t1 measured 36.6/36.3 s
// first audio) — the clip itself is 0.8-1.6 s from the same endpoint, timed here. A local
// confirmation also has no business interrupting the server's turn, so it takes the
// clip-and-play part only, and gives up on audio (keeping the caption) after 4 s.
const LOCAL_SPEECH_TIMEOUT_MS = 4000;

async function sayLocal(text) {
  const value = String(text || '').trim();
  if (!value) return;
  // The caption is the record a local turn leaves, so it types first and never waits
  // for audio. Settings > "Animate replies" off means no audio for any reply.
  caption(value, true);
  let speechOn = true;
  try { speechOn = localStorage.getItem('jarvis-speech') !== '0'; } catch { /* storage optional */ }
  if (!speechOn) return;

  const started = performance.now();
  const deadline = new Promise((resolve) => setTimeout(() => resolve('timeout'), LOCAL_SPEECH_TIMEOUT_MS));
  try {
    if (!ttsHandle) makeVoice(); // builds the tts seam and caches it; no microphone
    const clip = ttsHandle?.clip?.(value);
    if (!clip) return;
    const raced = await Promise.race([clip.then((blob) => blob.arrayBuffer()).then((b) => new Uint8Array(b)), deadline]);
    if (raced === 'timeout') {
      traceWire({ ev: 'local_speech', ms: null, chars: value.length, outcome: 'timeout' });
      return;
    }
    speaker.resume?.();
    // The socket path says beginAssistant -> speaking -> drain -> standby. A local
    // line has no assistant stream, so it says the same thing itself: without the
    // closing standby the footer stayed SPEAKING and the harness's pre-turn wait
    // burned its 30 s cap.
    setState('speaking');
    speaker.push({ body: raced, clip: true, chars: value.length });
    let settled = false;
    const settle = () => {
      if (settled || wireTurn) return; // a real turn owns the state now
      settled = true;
      traceWire({ ev: 'local_speech', ms: null, chars: 0, outcome: 'settled' });
      levelsMuted = true;
      try { window.JarvisUI?.setState?.('standby'); } catch { /* engine not ready */ }
      // Long enough to cover any trailing level callbacks; a real reply unmutes first.
      setTimeout(() => { levelsMuted = false; }, 3000);
    };
    // The level feed re-asserts SPEAKING for every audio level, so the standby must
    // come after the clip has really ended, not before it starts playing. The drain
    // event is that end; ask for it once playback has had a tick to begin.
    setTimeout(() => { speaker.whenDrained?.({})?.then?.(settle); }, 60);
    // A speaker with no output device never drains, and state('speaking') cancels its
    // own auto-revert, so a silent machine would keep the footer SPEAKING and the next
    // turn would pay the 30 s wait. This lands after any real clip of this length.
    setTimeout(settle, Math.min(15000, 2500 + value.length * 90 + 2500));
    const ms = Math.round(performance.now() - started);
    window.__jrLocalSpeechMs = ms;
    // In the artifact the run reads: a local turn is otherwise invisible at the wire.
    traceWire({ ev: 'local_speech', ms, chars: value.length, outcome: 'played' });
  } catch (error) {
    traceWire({ ev: 'local_speech', ms: null, chars: value.length, outcome: String(error?.message || 'error') });
  }
}

// A local half may be painted before the model answers only when what follows it
// is a question *about that view* — "open Deskview and tell me what you see".
// If the rest of the sentence carries a place, a filter or a condition, painting
// the default view first is wrong on screen: "Show me Amsterdam on the map" would
// flash the home city and then move, and B1-008 is judged on the frame it sees.
// Those go to the model alone, which changes the camera once.
const LOCAL_PREFIX = new RegExp(
  `^((?:open|show|hide)\\s+(?:me\\s+)?(?:the\\s+|my\\s+|your\\s+)?(?:${LOCAL_VIEWS}))`
  + '\\s*(?:,)?\\s+(?:and|then)\\s*(?:tell|explain|describe|say|read|summari[sz]e|let me know'
  + '|what|which|how|why|who|when|where|show me what)\\b',
);

/** The part of a sentence that is safe to run locally before the model, or null. */
export function localPrefix(text) {
  const value = String(text || '').toLowerCase().replace(/\s+/g, ' ').trim();
  const match = LOCAL_PREFIX.exec(value);
  if (!match) return null;
  // Only the exact phrase itself is painted: anything that narrows a view is the
  // model's to apply.
  return isCommandOnly(match[1]) ? match[1] : null;
}
window.__jarvisLocalPrefix = localPrefix;

function wireCommandBar() {
  const form = document.querySelector('#cmdform');
  if (!form) return;
  // Replace the baseline's `form.onsubmit` instead of racing it. A submit runs
  // at-target listeners in registration order, so the capture listener that used
  // to live here always arrived after the baseline had already executed the text
  // — which is how a question like "who am I?" could also paint a local view.
  form.onsubmit = (event) => {
    event.preventDefault();
    const input = document.querySelector('#cmdinput') || form.querySelector('input');
    const text = (input?.value || '').trim();
    if (!text) return;
    if (input) input.value = '';
    if (isCommandOnly(text)) {
      // Instant and free, as before, but now it says what it did.
      sayLocal(runLocalPart(text, { quiet: false }));
      return;
    }
    // A bare view open with a question attached: paint the view now, then ask the
    // whole sentence so no clause is dropped. A sentence that names a place, a
    // filter or a condition is not pre-painted, so the camera moves once.
    const prefix = localPrefix(text);
    if (prefix) runLocalPart(prefix);
    window.showCommand?.(false); // the baseline's handler used to close the bar for us
    // History keeps the whole sentence, once: `runLocalPart` logs nothing.
    ask(text, { logged: false }).catch(() => {});
  };
}

// -------------------------------------------------------------- the engaged class
// `.desktop.engaged` is what docks the core (bottom-right, 127 px) and hides the
// clock. The baseline sets it from `windowBox` and a few close paths only, so a view
// that appends itself — Deskview, the map — left the class off and the core stayed
// centred directly over the camera. That was Rishan's "the orb sits over my face in
// Deskview": the feed was fine, the core had simply never been told to move.
//
// One observer instead of a call in every view: the class is derived from what the
// workspace actually contains, so a new surface cannot forget it again.
function watchEngaged() {
  const desktop = document.querySelector('.desktop');
  const work = document.querySelector('.workspace');
  if (!desktop || !work) return;
  const sync = () => {
    const occupied = work.children.length > 0;
    desktop.classList.toggle('engaged', occupied);
    desktop.classList.toggle('idle', !occupied);
  };
  new MutationObserver(sync).observe(work, { childList: true });
  sync();
}

// Push-to-talk: hold the hotkey, speak, release. Chosen over a toggle because a
// desk app gets mis-triggered by a toggle.
function wirePushToTalk() {
  const match = String(config.pushToTalk || 'Alt+J').toLowerCase().split('+');
  const key = match.at(-1);
  const needsAlt = match.includes('alt');
  let active = false;
  window.addEventListener('keydown', async (event) => {
    if (event.key === 'Escape' && (voice?.busy || voice?.mic?.recording || socketReply || speaker.playing)) {
      pttHeld = false;
      pttIntent += 1;
      stopWireReply();
      voice?.stop();
      setState('standby');
      return;
    }
    if (active || event.repeat) return;
    if (event.key.toLowerCase() !== key) return;
    if (needsAlt && !event.altKey) return;
    // A synthetic or window-targeted event has no matches(); only real element
    // targets can be text fields we should ignore.
    if (event.target instanceof Element && event.target.matches('input,textarea')) return;
    active = true;
    event.preventDefault();
    try {
      await startPushToTalk();
    } catch (error) {
      notify(`Microphone unavailable: ${short(error)}`);
    }
  });
  window.addEventListener('keyup', (event) => {
    if (event.key.toLowerCase() !== key) return;
    active = false;
    stopPushToTalk();
  });
}

// ------------------------------------------------------------------- settings

// ---------------------------------------------------------------------- drive
// The only honest source of Drive state is the tool itself: the host names the
// backend that answered, and this build has no in-app OAuth flow. The panel says
// "Connect Google Drive", explains where the consent runs, and leaves the button
// disabled rather than pretending.
async function driveState() {
  try {
    const result = await api.callTool('drive_list', { path: '' });
    const data = result?.data || result || {};
    return {
      // Only a real Google backend counts as connected; a placeholder answer does not.
      connected: String(data.backend || '').toLowerCase() === 'google',
      entries: Array.isArray(data.entries) ? data.entries : [],
      error: null,
    };
  } catch (error) {
    // B-16: Drive with no credentials answers `not_configured` with a sentence, not
    // fixture files. Show that sentence as the "not connected" reason, not as a fault.
    const detail = error?.body?.detail;
    const message = typeof detail === 'string' ? detail : detail?.message;
    const notConfigured = detail?.code === 'not_configured';
    return { connected: false, entries: [], error: message || String(error?.message || error), notConfigured };
  }
}

async function paintDrive(statusEl, noteEl, button) {
  const state = await driveState();
  if (state.connected) {
    statusEl.textContent = 'Connected';
    noteEl.textContent = state.entries.length
      ? `Jarvis can read and write its Drive folder (${state.entries.length} item${state.entries.length === 1 ? '' : 's'} at the top level).`
      : 'Jarvis can read and write its Drive folder.';
    button.hidden = true;
    return;
  }
  statusEl.textContent = 'Not connected';
  noteEl.textContent = state.notConfigured && state.error
    ? state.error
    : state.error
      ? `Drive status unavailable: ${state.error.slice(0, 120)}`
      : 'Jarvis reads and writes a “Jarvis” folder in Google Drive. The Google sign-in runs once on the Jarvis host (consent screen); this app cannot start it yet, so the button stays disabled rather than doing nothing.';
  button.hidden = false;
  button.disabled = true;
  button.title = 'Google sign-in is completed on the Jarvis host, not in the app.';
}

// ------------------------------------------------------------------- spotify
// BUG-26: the server's sentence tells the user to press a Connect Spotify button
// in Settings (CONTRACTS §Spotify 8.2), so the button has to exist and has to do
// what the sentence says. The panel reads the server's own answer: configured
// means there is a sign-in URL to open, and a missing Client ID leaves the button
// disabled with the missing list beside it, rather than enabled and dead.
function andList(items) {
  const list = items.filter(Boolean).map(String);
  if (list.length === 0) return '';
  if (list.length === 1) return list[0];
  return `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`;
}

function apiMessage(error) {
  const detail = error?.body?.detail;
  const message = typeof detail === 'string' ? detail : detail?.message;
  return String(message || error?.message || error || '').replace(/\s+/g, ' ').trim();
}

// Signed-in is a different fact from configured, and only the tool knows it: with
// no refresh token `spotify.state` answers `not_configured`.
async function spotifySignedIn() {
  try {
    const result = await api.callTool('spotify.state', {});
    return result?.ok !== false;
  } catch {
    return false;
  }
}

async function paintSpotify(statusEl, noteEl, button) {
  let state;
  try {
    state = await api.spotifyConnect();
  } catch (error) {
    const message = apiMessage(error);
    statusEl.textContent = 'Unavailable';
    noteEl.textContent = message
      ? `Spotify sign-in is unavailable from this server: ${message.slice(0, 160)}`
      : 'Spotify sign-in is unavailable from this server.';
    button.hidden = true;
    return;
  }
  const missing = Array.isArray(state?.missing) ? state.missing.filter(Boolean) : [];
  if (!state?.configured || !state?.url) {
    statusEl.textContent = 'Not configured';
    noteEl.textContent = missing.length
      ? `The server is missing ${andList(missing)}. ${state?.instructions || ''}`.trim()
      : (state?.instructions || 'The server has no Spotify Client ID yet, so there is nothing to open.');
    button.hidden = false;
    button.disabled = true;
    button.textContent = 'Connect Spotify';
    button.title = missing.length
      ? `Add ${andList(missing)} on the Jarvis host first.`
      : 'The server is not configured for Spotify yet.';
    return;
  }
  const signedIn = await spotifySignedIn();
  statusEl.textContent = signedIn ? 'Signed in' : 'Ready to connect';
  noteEl.textContent = signedIn
    ? 'Jarvis can play, pause, queue and skip in your Spotify account. Connect again to switch accounts.'
    : 'Sign-in opens in your browser. Come back to Settings when Spotify says it worked.';
  button.hidden = false;
  button.disabled = false;
  button.textContent = signedIn ? 'Reconnect Spotify' : 'Connect Spotify';
  button.title = '';
  button.onclick = async () => {
    if (button.dataset.busy === '1') return;
    button.dataset.busy = '1';
    const label = button.textContent;
    button.disabled = true;
    button.textContent = 'Opening…';
    try {
      // A fresh link, because the state behind the older one expires after 10 minutes.
      const fresh = await api.spotifyConnect();
      if (!fresh?.url) throw new Error(fresh?.instructions || 'the server did not return a sign-in link');
      // The default browser, so the user's existing Spotify session is the one used.
      const opened = await openExternal(fresh.url);
      if (!opened) window.open(fresh.url, '_blank', 'noopener');
      statusEl.textContent = 'Sign-in opened';
      noteEl.textContent = `Finish the sign-in in your browser, then reopen Settings. If nothing opened, this is the link: ${fresh.url}`;
    } catch (error) {
      noteEl.textContent = `Could not start the Spotify sign-in: ${apiMessage(error).slice(0, 160)}`;
      button.disabled = false;
    } finally {
      button.textContent = label;
      delete button.dataset.busy;
    }
  };
}

function addSettingsSection() {
  // The baseline Settings window is built on demand; append our block when it
  // opens instead of forking its markup.
  const observer = new MutationObserver(() => {
    const settings = document.querySelector('#w-settings .winbody');
    if (!settings || settings.dataset.jrWired) return;
    settings.dataset.jrWired = '1';
    const block = document.createElement('div');
    block.className = 'jr-settings';
    block.innerHTML = `
      <h4>Connection</h4>
      <div class="jr-row"><span>API</span><code>${config.apiBase}</code></div>
      <div class="jr-row"><span>Status</span><b id="jr-set-link">…</b></div>
      <div class="jr-row"><span>Diagnostics</span><button class="techbtn" id="jr-set-doctor" type="button">Run Connection Doctor</button></div>
      <div class="jr-row"><span>Server</span><button class="techbtn" id="jr-set-server" type="button">Open Server tab</button></div>
      <h4>Voice</h4>
      <label class="jr-row"><span>Push to talk</span><input id="jr-set-ptt" value="${config.pushToTalk}"></label>
      <label class="jr-row"><span>Typewriter captions</span><input id="jr-set-typewriter" type="checkbox" ${config.typewriter === false ? '' : 'checked'}></label>
      <p class="jr-note">Off shows the whole reply at once, without the word-by-word reveal.</p>
      <label class="jr-row"><span>Listening chime</span><input id="jr-set-chime" type="checkbox" ${config.listeningChime === false ? '' : 'checked'}></label>
      <p class="jr-note">A short tone when Jarvis starts listening, so he never has to guess it is on.</p>
      <h4>Persona and voice</h4>
      <label class="jr-row"><span>Assistant</span><select id="jr-set-persona">
        <option value="jarvis">JARVIS</option>
        <option value="rose">Rose</option>
      </select></label>
      <div class="jr-row"><span>Speak a sample</span><button class="techbtn" id="jr-set-preview" type="button">Preview voice</button></div>
      <p class="jr-note" id="jr-set-voice-note"></p>
      <h4>Wake word</h4>
      <label class="jr-row"><span>Listen for the wake word</span><input id="jr-set-wake" type="checkbox" ${config.wakeWord ? 'checked' : ''}></label>
      <label class="jr-row"><span>Wake word</span><input id="jr-set-phrase" type="text" maxlength="40" value="${displayPhrase(config.wakePhrase)}" placeholder="Jarvis" spellcheck="false"></label>
      <label class="jr-row"><span>Sensitivity</span><input id="jr-set-threshold" type="range" min="0.3" max="0.9" step="0.05" value="${Number(config.wakeThreshold) || 0.55}"><b id="jr-set-threshold-value">${(Number(config.wakeThreshold) || 0.55).toFixed(2)}</b></label>
      <p class="jr-note" id="jr-set-threshold-note"></p>
      <p class="jr-note" id="jr-set-wake-note"></p>
      <p class="jr-note" id="jr-set-wake-live"></p>
      <label class="jr-row"><span>Microphone</span><select id="jr-set-mic"><option value="">Default</option></select></label>
      <label class="jr-row"><span>Desk camera</span><select id="jr-set-desk"><option value="">Default (first camera)</option></select></label>
      <p class="jr-note" id="jr-set-devices">Device names appear after the app is allowed to use the camera and microphone.</p>
      <p class="jr-note" id="jr-set-micperm">Microphone permission: unknown</p>
      <h4>Privacy</h4>
      <label class="jr-row"><span>Screen share</span><input id="jr-set-screen" type="checkbox" ${config.screenShare ? 'checked' : ''}></label>
      <p class="jr-note">Screen frames leave this machine only when you press “Ask about this screen”.</p>
      <h4>Google Drive</h4>
      <div class="jr-row"><span>Drive</span><b id="jr-set-drive">Checking…</b></div>
      <p class="jr-note" id="jr-set-drive-note">Jarvis keeps its files in a “Jarvis” folder in your Drive.</p>
      <button class="techbtn" id="jr-set-drive-connect" disabled>Connect Google Drive</button>
      <h4>Spotify</h4>
      <div class="jr-row"><span>Spotify</span><b id="jr-set-spotify">Checking…</b></div>
      <p class="jr-note" id="jr-set-spotify-note">Jarvis plays, pauses and skips in your Spotify account.</p>
      <button class="techbtn" id="jr-set-spotify-connect" disabled>Connect Spotify</button>
      <h4>Danger</h4>
      <button class="techbtn jr-danger" id="jr-set-disconnect">Disconnect this device</button>`;
    settings.append(block);
    // Drive state is probed, not assumed: one real tool call decides the panel.
    paintDrive(
      block.querySelector('#jr-set-drive'),
      block.querySelector('#jr-set-drive-note'),
      block.querySelector('#jr-set-drive-connect'),
    ).catch(() => {});
    paintSpotify(
      block.querySelector('#jr-set-spotify'),
      block.querySelector('#jr-set-spotify-note'),
      block.querySelector('#jr-set-spotify-connect'),
    ).catch(() => {});
    block.querySelector('#jr-set-doctor').onclick = () => openDoctor();
    block.querySelector('#jr-set-server').onclick = () => window.JarvisServer?.open();
    // 8.0 P0-14: the chime switch, applied live and remembered.
    const chimeBox = block.querySelector('#jr-set-chime');
    chimeBox.addEventListener('change', () => {
      config.listeningChime = chimeBox.checked;
      saveConfig({ listeningChime: chimeBox.checked });
    });
    // 8.0 P0-11: one switch for the typewriter, applied live and remembered.
    const typewriterBox = block.querySelector('#jr-set-typewriter');
    typewriterBox.addEventListener('change', () => {
      const on = typewriterBox.checked;
      teleprompter.setTypewriter(on);
      saveConfig({ typewriter: on });
    });
    block.querySelector('#jr-set-ptt').onchange = (event) => {
      saveConfig({ pushToTalk: event.target.value });
      notify('Push-to-talk updated');
    };
    // Wake phrase: persisted, applied live, and described honestly — the offline
    // model can only hear "hey jarvis", so a custom word is matched in a transcript.
    const phraseInput = block.querySelector('#jr-set-phrase');
    const thresholdInput = block.querySelector('#jr-set-threshold');
    const thresholdValue = block.querySelector('#jr-set-threshold-value');
    const wakeNote = block.querySelector('#jr-set-wake-note');
    const describeWake = () => {
      const phrase = displayPhrase(config.wakePhrase);
      const mode = phraseMode(config.wakePhrase);
      wakeNote.textContent = mode === 'model'
        ? `The offline model hears “${phrase}”. Nothing leaves this laptop while it listens.`
        : mode === 'local'
          ? `A local detector hears “${phrase}”, offline: the small head runs on this laptop and no audio is sent anywhere.`
          : `“Hey Jarvis” and “Jarvis” are both heard offline. “${phrase}” needs a transcript, so it cannot wake him hands-free.`;
      wakeNote.dataset.mode = mode;
    };
    describeWake();

    phraseInput.onchange = async (event) => {
      const typed = event.target.value;
      if (!isValidPhrase(typed)) {
        event.target.value = displayPhrase(config.wakePhrase);
        notify('A wake word needs at least two characters.');
        return;
      }
      const phrase = cleanPhrase(typed);
      saveConfig({ wakePhrase: phrase });
      event.target.value = displayPhrase(phrase);
      voice?.setWakePhrase?.(phrase);
      describeWake();
      notify(`Wake word set to “${displayPhrase(phrase)}”.`);
      if (config.wakeWord) await setAlwaysListening(true).catch(() => {});
    };
    phraseInput.onkeydown = (event) => {
      if (event.key === 'Enter') phraseInput.blur();
    };

    thresholdInput.oninput = () => {
      const value = Number(thresholdInput.value);
      thresholdValue.textContent = value.toFixed(2);
      saveConfig({ wakeThreshold: value });
      if (voice) {
        voice.wakeThreshold = value;
        voice.wake?.setThreshold?.(value);
      }
    };

    const thresholdNote = block.querySelector('#jr-set-threshold-note');
    // The local head's threshold was chosen on held-out voices and is part of the
    // model, not a taste setting: a slider that writes a value the detector then
    // ignores is a lie either way round, so it is locked and shown instead.
    if (phraseMode(config.wakePhrase) === 'local') {
      thresholdInput.disabled = true;
      thresholdInput.title = 'The local “Jarvis” detector uses the threshold it was calibrated with.';
      if (thresholdNote) {
        thresholdNote.textContent = 'The local “Jarvis” detector uses the threshold it was calibrated with.';
      }
    }
    const personaSelect = block.querySelector('#jr-set-persona');
    const voiceNote = block.querySelector('#jr-set-voice-note');
    const describePersona = () => {
      const persona = config.persona || personaFor(config.theme);
      const name = persona === 'rose' ? 'Rose' : 'JARVIS';
      voiceNote.textContent = `${name} speaks with ${config.voice || voiceFor(persona)}. Switching the theme switches this too.`;
    };
    personaSelect.value = config.persona || personaFor(config.theme);
    describePersona();
    personaSelect.onchange = () => {
      const persona = personaSelect.value;
      const theme = persona === 'rose' ? 'rose' : 'jarvis';
      // The legacy UI owns the visual class; applying the persona here keeps the
      // voice and the theme in lockstep in both directions.
      // The wrapped setTheme applies the persona and persists it; calling
      // applyPersona here too would write the config twice per switch.
      UI().setTheme?.(theme);
      if (!UI().__jrPersonaWrapped) applyPersona(theme);
      describePersona();
      notify(`${persona === 'rose' ? 'Rose' : 'JARVIS'} selected.`);
    };
    block.querySelector('#jr-set-preview').onclick = async () => {
      const persona = config.persona || personaFor(config.theme);
      const sample = persona === 'rose'
        ? 'Hello Rishan. This is Rose, with the new voice.'
        : 'Systems online. This is JARVIS, with the new voice.';
      try {
        // Stop the reply in progress first: without this, a preview clicked
        // mid-answer queued behind it and spoke the previous voice.
        if (voice) { voice.stop?.(); await voice.speak(sample); }
        else notify('The voice is not ready yet.');
      } catch (error) {
        notify(`The voice could not speak: ${short(error)}`);
      }
    };

    block.querySelector('#jr-set-wake').onchange = async (event) => {
      const on = await setAlwaysListening(event.target.checked);
      event.target.checked = on;
      saveConfig({ wakeWord: on });
    };
    block.querySelector('#jr-set-screen').onchange = (event) => {
      // The toggle is a request, not a state: the capture only starts if the user
      // accepts the OS picker, and stopping is immediate.
      saveConfig({ screenShare: event.target.checked });
      if (event.target.checked) {
        screen.toggle(true).catch(() => {});
      } else {
        screen.toggle(false);
      }
    };
    // Fill the pickers with real devices. Labels are empty until permission has
    // been granted at least once, which is why this runs on open and not at boot.
    (async () => {
      const note = block.querySelector('#jr-set-devices');
      try {
        const devices = await navigator.mediaDevices.enumerateDevices();
        const fill = (select, kind, chosen, label) => {
          if (!select) return;
          const items = devices.filter((d) => d.kind === kind);
          select.replaceChildren(new Option(label, ''));
          for (const item of items) {
            const name = item.label || `${kind === 'audioinput' ? 'Microphone' : 'Camera'} ${items.indexOf(item) + 1}`;
            select.append(new Option(name, item.deviceId));
          }
          if (chosen && !items.some((d) => d.deviceId === chosen)) select.value = '';
          else if (chosen) select.value = chosen;
        };
        fill(block.querySelector('#jr-set-mic'), 'audioinput', config.micDeviceId, 'Default (first microphone)');
        fill(block.querySelector('#jr-set-desk'), 'videoinput', config.deskCameraId, 'Default (first camera)');
        note.textContent = devices.some((d) => d.label)
          ? 'Devices are read locally; nothing is sent anywhere.'
          : 'Names are hidden until the app is allowed to use the camera and microphone.';
      } catch (error) {
        note.textContent = `Could not list devices: ${String(error.message || error).slice(0, 80)}`;
      }
    })();
    // The shell suppresses the Windows prompt, so it can only report
    // "auto_granted"; Windows Settings can still refuse at call time. Say that
    // rather than claiming the microphone definitely works.
    (async () => {
      const line = block.querySelector('#jr-set-micperm');
      if (!line) return;
      const state = await micPermission();
      line.textContent = state === 'auto_granted'
        ? 'Microphone permission: granted by the app (Windows can still refuse in Settings › Privacy › Microphone)'
        : `Microphone permission: ${state}`;
    })();
    block.querySelector('#jr-set-mic').onchange = (event) => {
      saveConfig({ micDeviceId: event.target.value });
      // One session at a time: close the loop, and the next hold/utterance opens
      // it again on the chosen device.
      voice?.stop?.();
      voice = null;
      pttHeld = false;
      notify('Microphone updated');
    };
    block.querySelector('#jr-set-desk').onchange = (event) => {
      saveConfig({ deskCameraId: event.target.value });
      notify('Desk camera updated');
    };
    block.querySelector('#jr-set-disconnect').onclick = () => {
      realtime.stop();
      api.setDeviceToken('');
      saveConfig({ deviceToken: '' });
      setLink('offline', 'disconnected');
      notify('Device disconnected. Pair again to reconnect.');
    };
    const link = block.querySelector('#jr-set-link');
    if (link) link.textContent = document.querySelector('#jr-foot-link')?.dataset.state || 'unknown';
  });
  observer.observe(document.body, { childList: true, subtree: true });
}

// ----------------------------------------------------------------------- boot

async function boot() {
  // Published first, deliberately: these are the entry points a user (and the
  // Windows acceptance suite) reaches for, and they must exist while the app is
  // still reading its config.
  window.JarvisServer = {
    open: () => import('./server.js')
      .then((module) => module.openServer({ notify }))
      .catch((error) => notify(`Server tab unavailable: ${short(error)}`)),
  };
  // P0-5: the research layer is the only thing that draws research panels, and it draws
  // nothing at all until a section carries data.
  window.JarvisResearch = {
    open: () => openResearchLayer().catch((error) => notify(`Research unavailable: ${short(error)}`)),
    apply: (event) => {
      if (researchLayer) researchLayer.apply(event);
      else openResearchLayer().then((layer) => layer?.apply(event)).catch(() => {});
    },
    close: () => {
      researchLayer?.close();
      researchLayer = null;
    },
    get sections() {
      return researchLayer?.sections;
    },
  };
  window.JarvisFirstRun = {
    open: () => import('./firstrun.js').then((module) => module.openFirstRun({ onClose: () => {} })),
  };
  window.JarvisBridge = {
    ask,
    tools: TOOL_NAMES,
    runTool,
    config,
    realtime,
    speaker,
    notebook,
    // The caption's own queue, for the harness only: the voice loop synthesises one clip
    // per sentence and comes back through here, and a test without a TTS server can only
    // reproduce a multi-sentence reply by driving these two hooks directly.
    teleprompter,
    voice: currentVoice,
    microphone: () => voice?.mic || null,
  };
  await loadConfig();
  // F11: one theme -> persona -> voice switch. Wrapping the legacy UI's setTheme
  // means a theme change from anywhere (the palette, a tool, the settings pane)
  // also retargets the voice, and re-applies the saved pairing on boot.
  const uiRoot = UI();
  if (uiRoot && typeof uiRoot.setTheme === 'function' && !uiRoot.__jrPersonaWrapped) {
    const baseSetTheme = uiRoot.setTheme.bind(uiRoot);
    uiRoot.setTheme = (theme) => {
      const applied = baseSetTheme(theme);
      applyPersona(theme);
      return applied;
    };
    uiRoot.__jrPersonaWrapped = true;
  }
  applyPersona(config.theme || personaFor(config.theme), { persist: false });
  teleprompter.setTypewriter(config.typewriter !== false);
  // The shell knows the real endpoint (and, later, holds the token); a browser
  // knows neither and keeps the file/localStorage config.
  const shellConfig = await appConfig();
  if (shellConfig?.apiBase) config.apiBase = String(shellConfig.apiBase).replace(/\/+$/, '');
  config.hasDeviceToken = Boolean(shellConfig?.hasDeviceToken || config.deviceToken);
  window.__jarvisConfig = config;
  if (isTauri()) {
    installBridgeShim(await bridgeBase());
    window.__jarvisCapture = captureScreen;
    window.__jarvisCaptureApp = captureAppWindow;
    window.__jarvisNative = { notify: notifyNative, alwaysOnTop: setAlwaysOnTop, mic: micPermission };
    await listenShell({
      pttDown: () => startPushToTalk().catch((error) => notify(`Microphone unavailable: ${short(error)}`)),
      pttUp: () => stopPushToTalk(),
      // Tray clicks only forward the click; the state is ours.
      toggleMic: () => window.JarvisVoice?.(),
      toggleScreenShare: () => screen.toggle(true),
    });
  }
  window.__jarvisDesk = desk;
// Vault entry (the vault design notes). Deliberately an owner entry point, like
// `window.__jarvisDoctor`, and not a command-bar verb: the dialog collects a secret,
// and a command bar that can open it from a spoken sentence is one transcription away
// from putting a secret in a transcript. The broker route is not built yet; until it exists
// this returns `saved: false` with the HTTP status instead of pretending.
window.__jarvisVault = { promptSecret, close: closeVaultEntry, looksLikeAValue };
  window.__jarvisScreen = screen;
  // The contract expects these on JarvisUI (openView, closeView, arrange,
  // mapNavigate, setLayer, trackFlight, screenshot); the module owns the bodies.
  installUiTools();
  // The core is alive before the network is, and the caption says what is actually
  // happening instead of parking on "Jarvis is starting." forever.
  setState('standby');
  setLink('connecting', 'reaching the server…');
  // 15 s cap: whatever is still trying by then is reported as offline, with the
  // banner's Reconnect and Run Doctor.
  setTimeout(() => {
    if (STATUS.phase !== 'online') {
      setLink('offline', 'No answer after 15 s. Check the network, then Reconnect.');
      teleprompter.clear();
    }
  }, 15000);

  addSettingsSection();
  // Before the first map: the aircraft layer asks the bridge, and the API feed
  // answers when there is no bridge (BUG-27).
  installFlightFeedFallback();
  installMapExtras();
  installPalette();
  installChrome();
  wireCommandBar();
  installOverlaySpace(); // P0-4: caption lane + core dock, before the first frame
  // V8.1 F04: the workspace store exists before a token does; `ui.state.get` must be
  // answerable on an unpaired client too, so it is not behind the pairing check.
  installUiState({ profile: { theme: config.theme || 'jarvis', persona: config.persona || 'jarvis', voice_id: config.voice || null } });
  // Wave 2 widgets: the view registry points at these hooks, so the model and the
  // dock open the exact same window (F04).
  Object.assign(window.JarvisUI = window.JarvisUI || {}, { showChat: openChat, showPCWidget: openPCWidget, showSpotify: openSpotify, showCloudDesktop: openCloudDesktop, showNews: openNews, showLiveNews: openNews });
  installAnnotationGuard();
  wirePushToTalk();
  bindDockVoice();
  watchEngaged();
  // P0-14: the chime is 0.42 s and must land on the *start* of a listen, so warm it now
  // rather than on the first wake word: a fetch + decode there swallows its own tone.
  if (config.listeningChime !== false) loadChime().catch(() => {});

  if (!config.deviceToken && !isTauri()) {
    // No setup screen by design; but say what is missing instead of failing mute.
    // In the shell the token is sealed in Rust and never reaches this layer, so
    // this branch only fires for a browser without a config.json.
    setLink('offline', 'no device token');
    notify('No device token yet — this build is not paired.');
    return;
  }
  try {
    // Health first: it gives the footer a real latency and model, and it is the
    // cheapest proof that the host is reachable before we exchange a token.
    const started = performance.now();
    const health = await api.health();
    STATUS.latency = Math.round(performance.now() - started);
    STATUS.model = health?.model || '';
    STATUS.build = health?.build || '';
    setLink('connecting', `authenticating with v${STATUS.build || '?'}…`);
    await api.ensureAccessToken();
  } catch (error) {
    // The full chain, not a 120-character cut: the toast keeps it behind Details.
    const detail = String(error?.message || error);
    setLink('offline', `sign-in failed: ${detail}`);
    notify(`Sign-in refused. ${detail}`);
    return;
  }
  realtime.start().catch((error) => setLink('offline', short(error)));
  if (config.wakeWord) setAlwaysListening(true).catch(() => {});

  // The tour waits for a real connection (see onHello): a welcome card over an
  // offline app — or over a QA harness — is noise, and as a full-screen overlay it
  // swallowed the first clicks.
}

document.addEventListener('jarvis:ui-request', (event) => {
  // Keep the prototype's outbound channel working for anything it still emits,
  // but send it over our authenticated socket.
  const { type, payload } = event.detail || {};
  if (type && realtime.socket?.readyState === WebSocket.OPEN) realtime.emit(type, payload);
});

boot().catch((error) => setLink('offline', short(error)));
