// The one place the app asks for speech, so the voice route can change without
// touching playback, captions or the voice loop.
//
// Rishan's ruling (8 Dec): the Piper voice is not good enough and he is choosing a
// new route, so nothing here may tune an engine. The engine lives behind
// `/v1/audio/speech` on the server, and this file is the client seam: a provider is
// just `async (text) => Blob`, and `config.ttsProvider` picks one.
//
//   server  (default) the backend's route — today cloud, tomorrow on-device on the
//                     MSI; the client does not care which, it asks for a clip
//   local             reserved for an in-app engine (whisper-style sidecar). Until
//                     one ships it reports "unavailable" instead of silently
//                     falling back, so a missing engine looks like a missing
//                     engine and not like a bad voice.
//
// Playback, sentence splitting and caption timing stay in ./audio.js: a provider
// returns a clip and nothing else.

import * as api from './api.js';

/** The backend route. This is the only implementation that exists today. */
export async function serverTts(text, options = {}) {
  return api.speech(text, { voice: options.voice, signal: options.signal });
}

/**
 * The on-device engine, spoken to over the loopback contract published in
 * notes/sidecar-contract.md: GET /health, then POST /tts with Accept: audio/wav.
 *
 * The provider stays honest in all three states instead of guessing: engine not
 * running, engine running but its model not loaded (health carries the reason),
 * and ready. A missing engine must read as a missing engine, not as a bad voice.
 */
export async function localTts(text, { port = 8790, signal } = {}) {
  const base = `http://127.0.0.1:${port}`;
  let health;
  try {
    const probe = await fetch(`${base}/health`, { cache: 'no-store', signal });
    health = await probe.json();
  } catch {
    throw new Error('the on-device voice is not running');
  }
  const engine = health?.tts || {};
  if (!engine.ready) {
    throw new Error(`the on-device voice is ${engine.reason || 'still warming up'}`);
  }
  let response;
  try {
    response = await fetch(`${base}/tts`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'audio/wav' },
      body: JSON.stringify({ text, voice: engine.voice }),
      signal,
    });
  } catch {
    throw new Error('the on-device voice stopped while speaking');
  }
  if (!response.ok) {
    let detail = '';
    try {
      detail = (await response.json()).message || '';
    } catch {
      /* body was not the documented error shape */
    }
    throw new Error(detail || `the on-device voice failed (${response.status})`);
  }
  return response.blob();
}

const PROVIDERS = { server: serverTts, local: localTts };

/**
 * Resolve the configured provider.
 *
 * Unknown names fall back to the server route rather than throwing: a typo in a
 * config file must not leave the app mute. The fallback is reported once so it is
 * visible in the log instead of hidden.
 */
export function createTts({ provider = 'server', port, voice = '', onNotice = () => {} } = {}) {
  let currentVoice = voice;
  const name = String(provider || 'server');
  const chosen = PROVIDERS[name];
  if (!chosen) {
    onNotice(`Unknown voice provider "${name}", using the server voice.`);
  }
  const speak = chosen || serverTts;
  return {
    provider: chosen ? name : 'server',
    available: name === 'server' || Boolean(chosen),
    /** @returns {Promise<Blob>} one clip of speech for this text */
    clip: (text, options = {}) => speak(text, { port: port ?? 8790, ...options, voice: currentVoice || options.voice }),
    /** F11: switch the persona's voice without rebuilding the pipeline. */
    setVoice: (next) => { currentVoice = String(next || ''); },
    get voice() { return currentVoice; },
  };
}

export default createTts;
