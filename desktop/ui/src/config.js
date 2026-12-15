// Configuration resolution for the desktop app.
//
// Precedence, highest first:
//   1. window.__JARVIS_CONFIG__      — injected by the Tauri shell at boot
//   2. ./config.json (same origin)   — what the installer or a dev writes locally
//   3. localStorage['jarvis.config'] — last value the user saved in Settings
//
// No secret ever lives in the repo: the device token arrives from (1) or (2) or
// from the pairing screen, and is stored in localStorage only when the user pairs
// a device by hand. The installer-provisioned token is read from (1)/(2) each boot
// so revoking it on the server is enough to sign the app out.

const DEFAULT_CONFIG = {
  // Local test instance on the VPS; the release build overrides this with the
  // public HTTPS endpoint.
  apiBase: 'http://127.0.0.1:8760',
  // 8.0 P0-11: word-by-word caption reveal. Off = the whole reply at once.
  typewriter: true,
  // 8.0 P0-14: the short tone when listening starts (bundled, 0.42 s).
  listeningChime: true,
  wsPath: '/v1/ws',
  deviceToken: '',
  deviceName: 'desktop',
  // Voice defaults; Settings writes back here.
  pushToTalk: 'Alt+J',
  // Which voice route the client asks for: 'server' (the backend route, today
  // cloud) or 'local' (an in-app engine, not installed yet). The engine choice is
  // the backend's; this only says where the clip comes from.
  ttsProvider: 'server',
  // Loopback port of the on-device voice engine. 127.0.0.1 only.
  voicePort: 8790,
  wakeWord: false,
  // 7.2: the phrase, not just an on/off. It has to be one the bundled model can hear,
  // or turning hands-free on opens nothing: "Jarvis" scores 0.000 against this model and
  // needed transcript matching, which 8.0.1 does not do. 'hey jarvis' is the model's own
  // phrase, so it works offline, at no cost, out of the box. "Jarvis" is still a phrase a
  // user can choose, it just cannot wake him on its own.
  wakePhrase: 'hey jarvis',
  wakeThreshold: 0.55,
  micDeviceId: '',
  deskCameraId: '',
  monitorId: '',
  screenShare: false,
  units: 'metric',
  // F11: the theme, the persona and the voice are one choice, not three. The
  // theme drives the persona; the persona names the TTS voice the clip asks for.
  // `voice` is kept as the effective voice id so older call sites still read it.
  theme: 'jarvis',
  persona: 'jarvis',
  voice: 'am_onyx',
};

/** TTS voice per persona. Kokoro ids: am_* male, af_* female. */
export const PERSONA_VOICES = { jarvis: 'am_onyx', rose: 'af_heart' };

export function personaFor(theme) {
  return String(theme || '').toLowerCase() === 'rose' ? 'rose' : 'jarvis';
}

export function voiceFor(persona) {
  return PERSONA_VOICES[personaFor(persona)] || PERSONA_VOICES.jarvis;
}

function readLocalStorage() {
  try {
    const raw = localStorage.getItem('jarvis.config');
    return raw ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

export const config = { ...DEFAULT_CONFIG, ...readLocalStorage() };

export async function loadConfig() {
  let fromFile = {};
  try {
    const response = await fetch('./config.json', { cache: 'no-store' });
    if (response.ok) fromFile = await response.json();
  } catch {
    // No config.json is normal for a dev checkout; the defaults are localhost.
  }
  const injected = window.__JARVIS_CONFIG__ || {};
  Object.assign(config, fromFile, injected, readLocalStorage());
  // The injected/file token wins over a stale localStorage value: it is the one
  // the installer provisioned and the one the server can revoke.
  if (injected.deviceToken) config.deviceToken = injected.deviceToken;
  else if (fromFile.deviceToken) config.deviceToken = fromFile.deviceToken;
  config.apiBase = String(config.apiBase || '').replace(/\/+$/, '');
  return config;
}

export function saveConfig(patch) {
  Object.assign(config, patch);
  const { deviceToken, ...safe } = config; // never persist the provisioned token
  try {
    localStorage.setItem('jarvis.config', JSON.stringify(safe));
  } catch {
    // Private mode or a full quota: settings stay in memory for this session.
  }
}

export function hasToken() {
  return Boolean(config.deviceToken);
}
