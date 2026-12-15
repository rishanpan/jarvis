// The wake phrase, and what can actually hear it.
//
// Rishan wants to say "Jarvis". The bundled openWakeWord head is trained for
// "Hey Jarvis" and is measured, not assumed (qa fixtures, real Kokoro speech):
//
//   "Hey Jarvis"            0.998
//   "Jarvis" (bare)         0.000
//   "the weather in Delft"  0.000
//   "Jarvis, about..."      0.009
//
// A bare name produces no signal from that head, so no threshold can recover it.
// Three modes follow, and the app is honest about which one is listening:
//
//   model       — a phrase the bundled head was trained for ("hey jarvis").
//   local       — a bare "Jarvis": a small classifier (voice/jarvis-head.js) over
//                 the same offline embedding chain, trained on a multi-voice
//                 corpus. Still fully offline, still no audio leaves the machine.
//   transcript  — any other word. Matched against the transcript of speech the
//                 app is already transcribing (a turn with the mic open), because
//                 there is no offline model for an arbitrary word.

export const MODEL_PHRASES = ['hey jarvis', 'hey, jarvis', 'hi jarvis', 'ok jarvis'];

/** Lowercase, strip punctuation and collapse spaces: the form we compare in. */
export function normalisePhrase(text) {
  return String(text || '')
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s'-]/gu, ' ')
    .replace(/[\s'-]+/g, ' ')
    .trim();
}

/** A phrase worth persisting: at least two characters, at most 40. */
export function cleanPhrase(text) {
  return normalisePhrase(text).slice(0, 40);
}

export function isValidPhrase(text) {
  const phrase = cleanPhrase(text);
  return phrase.length >= 2 && /[\p{L}\p{N}]/u.test(phrase);
}

/** Which engine can hear this phrase. */
export function phraseMode(phrase) {
  const clean = cleanPhrase(phrase);
  if (MODEL_PHRASES.includes(clean)) return 'model';
  // 8.1: a bare "Jarvis" has a local detector of its own (voice/jarvis-head.js),
  // trained over the same offline embedding chain. Any other word still needs a
  // transcript, so it keeps the honest 'transcript' mode.
  if (clean === 'jarvis') return 'local';
  return 'transcript';
}

/**
 * Does this transcript start with the wake phrase?
 *
 * Leading words like "hey"/"ok" are allowed in front, so a custom "Jarvis" still
 * matches "Hey Jarvis, what's the time". The phrase must be at the start and whole:
 * "jar" does not match "Jarvis", and "the Jarvis project" does not match "Jarvis".
 */
export function matchesWakePhrase(text, phrase) {
  const wanted = cleanPhrase(phrase);
  if (!wanted) return false;
  const words = normalisePhrase(text).split(' ').filter(Boolean);
  if (!words.length) return false;
  const target = wanted.split(' ');
  const LEAD_IN = new Set(['hey', 'hi', 'ok', 'okay', 'yo', 'oi']);

  const at = (start) => target.every((word, i) => words[start + i] === word);
  if (at(0)) return true;
  // One polite lead-in only: "hey jarvis" for a "jarvis" phrase, not "hey hey".
  return LEAD_IN.has(words[0]) && at(1);
}

/** The phrase to show in Settings and the first-run copy. */
export function displayPhrase(phrase) {
  const clean = cleanPhrase(phrase);
  if (!clean) return 'Jarvis';
  return clean.replace(/\b\p{L}/gu, (c) => c.toUpperCase());
}
