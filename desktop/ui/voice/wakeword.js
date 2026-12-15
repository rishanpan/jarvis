// Local wake word: openWakeWord's "hey jarvis" (v0.1) through onnxruntime-web.
//
// The three-model chain is openWakeWord's own: a melspectrogram front end, a
// Google-speech-embedding model, then a small classifier over 16 embeddings
// (1.28 s of audio). It is calibrated, not guessed: with int16-scaled input and
// the published `spec / 10 + 2` post-scaling, "Hey Jarvis" (Kokoro voice) peeks
// at 0.996 and an unrelated sentence stays at 0.00006 — see qa/test_wakeword.py,
// which runs this exact JS through Chromium and compares against a numpy
// reference.
//
// Everything runs on the client. Audio never leaves the machine until the phrase
// fires, which is the point of a wake word.
//
// 7.2: the phrase is a setting. `mode === 'model'` means this model can hear it
// ("hey jarvis"); `mode === 'transcript'` means it cannot (the default "Jarvis" —
// measured at 0.000 against this model) and the caller must match a transcript.

import { cleanPhrase, phraseMode } from '../src/wakephrase.js';

const RATE = 16000;
const FRAME = 160; // 10 ms mel hop
const WINDOW = 76; // mel frames per embedding
const EMB_STEP = 8; // mel frames between embeddings (80 ms)
const HISTORY = 16; // embeddings per decision (1.28 s)
const CONTEXT = 400; // mel model's analysis window, in samples
const SCORE_EVERY = EMB_STEP * FRAME; // 1280 samples = 80 ms

export const DEFAULT_THRESHOLD = 0.55;

export class WakeWord {
  /**
   * @param {object} options
   * @param {string} options.base     where the .onnx files live, e.g. './vendor/wakeword/'
   * @param {string} options.ortBase  where ort.wasm.min.js + .wasm live
   * @param {number} options.threshold
   */
  constructor(options = {}) {
    // Resolved against this module, not the document: the app loads the module
    // from app/ui/voice/ and a test page may sit anywhere else.
    this.base = options.base || new URL('../vendor/wakeword/', import.meta.url).href;
    this.ortBase = options.ortBase || new URL('../vendor/ort/', import.meta.url).href;
    this.threshold = options.threshold ?? DEFAULT_THRESHOLD;
    // What the user wants to say. Only a phrase this model was trained for can be
    // heard by it; anything else is matched against a transcript instead (see
    // src/wakephrase.js for the measurements behind that split).
    // The class default stays the model's own phrase so a bare `new WakeWord()` is
    // the detector it always was; the app passes the configured phrase in.
    this.phrase = cleanPhrase(options.phrase || 'hey jarvis');
    this.mode = phraseMode(this.phrase);
    this.onScore = options.onScore || (() => {});
    this.onWake = options.onWake || (() => {});

    this.ready = false;
    this.error = null;
    // `local` mode: a bare name the bundled head cannot hear. A small classifier
    // over the same embedding chain (jarvis-head.js), trained locally.
    this.head = null;
    this.buffer = new Float32Array(RATE * 3);
    this.filled = 0;
    this.sinceStep = 0;
    this.embeddings = [];
    this.hits = 0;
    this.lastWake = 0;
    this.steps = 0;
    this.peak = 0;
    // Inference is serialised: onnxruntime-web does not support two run() calls
    // on one session at once, and a dropped tick costs 80 ms of latency, which
    // no user can hear.
    this.chain = Promise.resolve();
    this.queued = 0;
  }

  async load() {
    // Two quick phrase switches used to race: whichever load settled last replaced
    // this.head, and a stale failure could leave ready=false under a working head.
    const gen = (this._loadGen = (this._loadGen || 0) + 1);
    const stale = () => gen !== this._loadGen;
    if (this.ready) return this;
    // The model is always loaded when the wake word is on: it is what makes
    // "Hey Jarvis" work hands-free. `mode` says whether the configured phrase is one
    // this model can hear; for any other phrase (`transcript`) the caller has to match
    // a transcript itself, and this class does no matching of its own.
    //
    // That caller no longer exists in 8.0.1: I removed the app-level
    // `onTranscript` match from main.js, and the toast at main.js:438-443 says so out
    // loud - "Listening for “Hey Jarvis”. Use the mic button for other phrases."
    // Restoring the match would not fix it either: `start()` builds the mic with
    // `autoCapture: false` and `setWakeEnabled` forces it back off, so no clip is ever
    // started by the VAD, `onTranscript` only runs after a turn has begun, and `fired()`
    // returns early while the mic is recording. So a custom phrase is not heard
    // hands-free today, and the shipped default is the one the model knows. The matcher
    // is still in wake.js (`matchesWakePhrase`) and in wakephrase.js, one call away if
    // hands-free custom phrases ever become worth a paid clip per utterance; this
    // comment used to claim the transcript was matched anyway, and it was wrong.
    const ort = await ensureOrt(this.ortBase);
    if (stale()) return this;
    ort.env.wasm.numThreads = 1; // no COOP/COEP headers on a plain file server
    ort.env.wasm.simd = true;
    // Relative paths inside a Tauri asset protocol resolve against the document.
    this.mel = await ort.InferenceSession.create(new URL('melspectrogram.onnx', this.base).href);
    this.emb = await ort.InferenceSession.create(new URL('embedding_model.onnx', this.base).href);
    if (stale()) return this;
    if (this.mode === 'local') {
      // The front end is shared; only the classifier differs, so a bare "Jarvis"
      // runs on the same offline pipeline at no per-wake cost.
      try {
        const { JarvisHead } = await import('./jarvis-head.js');
        const head = await new JarvisHead({ base: this.base }).load();
        if (stale()) return this;
        this.head = head;
      } catch (error) {
        this.error = `the local Jarvis head did not load: ${String(error?.message || error)}`;
        this.head = null;
      }
      // A dead detector that reports ready is worse than one that reports dead:
      // step() would fall through to this.wake, which local mode never builds.
      if (!this.head) {
        this.ready = false;
        return this;
      }
    } else {
      this.wake = await ort.InferenceSession.create(new URL('hey_jarvis_v0.1.onnx', this.base).href);
    }
    if (stale()) return this;
    this.ort = ort;
    this.ready = true;
    return this;
  }

  /** Feed 16 kHz mono float32 samples. Safe to call with any block size. */
  feed(samples) {
    if (!this.ready) return;
    const needed = this.buffer.length;
    if (samples.length >= needed) {
      this.buffer.set(samples.subarray(samples.length - needed));
      this.filled = needed;
      this.sinceStep += samples.length;
    } else {
      if (this.filled + samples.length > needed) {
        const drop = this.filled + samples.length - needed;
        this.buffer.copyWithin(0, drop, this.filled);
        this.filled -= drop;
      }
      this.buffer.set(samples, this.filled);
      this.filled += samples.length;
      this.sinceStep += samples.length;
    }
    while (this.sinceStep >= SCORE_EVERY) {
      this.sinceStep -= SCORE_EVERY;
      if (this.queued > 1) continue; // keep up with live audio, never queue a backlog
      this.queued += 1;
      this.chain = this.chain
        .then(() => this.step())
        .catch((error) => {
          this.error = String(error?.message || error);
        })
        .finally(() => {
          this.queued -= 1;
        });
    }
  }

  /** Resolves when every queued step has run (used by the offline test). */
  idle() {
    return this.chain;
  }

  /** Samples needed before the first embedding can be computed (0.785 s). */
  windowMinimum() {
    return WINDOW * FRAME + CONTEXT;
  }

  /** Samples needed before the first decision (0.785 s + 16 x 80 ms = 2.06 s). */
  minimum() {
    return this.windowMinimum() + (HISTORY - 1) * SCORE_EVERY;
  }

  async step() {
    const phraseAtStart = this.phrase;
    const need = this.windowMinimum();
    if (this.filled < need) return;
    const window = this.buffer.subarray(this.filled - need, this.filled);
    const spec = await this.melspectrogram(window);
    const embedding = await this.embed(spec);
    if (!embedding) return;
    this.embeddings.push(embedding);
    while (this.embeddings.length > HISTORY) this.embeddings.shift();
    if (this.embeddings.length < HISTORY) return;

    const input = new Float32Array(HISTORY * 96);
    this.embeddings.forEach((vector, index) => input.set(vector, index * 96));
    let score;
    if (this.head) {
      score = this.head.score(input);
    } else {
      const result = await this.wake.run({
        'x.1': new this.ort.Tensor('float32', input, [1, HISTORY, 96]),
      });
      score = Number(result['53'].data[0]);
    }
    this.steps += 1;
    this.peak = Math.max(this.peak, score);
    this.onScore(score);

    const now = performance.now();
    const threshold = this.head ? this.head.threshold : this.threshold;
    // The local head only counts a hit that starts the current utterance.
    if (score >= threshold) {
      this.hits += 1;
      // Two consecutive frames: a single spike is almost always a door slam.
      if (this.hits >= 2 && now - this.lastWake > 1500 && this.phrase === phraseAtStart) {
        this.lastWake = now;
        this.hits = 0;
        this.embeddings = [];
        this.onWake(score);
      }
    } else {
      this.hits = 0;
    }
  }

  async melspectrogram(samples) {
    // int16 scale is what the model was trained on; the /10+2 post-scaling is
    // openWakeWord's (utils._get_melspectrogram).
    const fed = new Float32Array(samples.length);
    for (let i = 0; i < samples.length; i += 1) fed[i] = samples[i] * 32768;
    const out = await this.mel.run({
      input: new this.ort.Tensor('float32', fed, [1, fed.length]),
    });
    const raw = out.output.data; // [1, 1, frames, 32]
    const frames = out.output.dims[2];
    const spec = new Float32Array(frames * 32);
    for (let i = 0; i < spec.length; i += 1) spec[i] = raw[i] / 10 + 2;
    return { data: spec, frames };
  }

  async embed(spec) {
    if (spec.frames < WINDOW) return null;
    // Last WINDOW frames: the decision always describes the newest audio.
    const chunk = new Float32Array(WINDOW * 32);
    chunk.set(spec.data.subarray((spec.frames - WINDOW) * 32, spec.frames * 32));
    const out = await this.emb.run({
      input_1: new this.ort.Tensor('float32', chunk, [1, WINDOW, 32, 1]),
    });
    return out.conv2d_19.data.slice(0, 96);
  }

  /** Change the phrase without a restart. Loads the model only when it is needed. */
  setPhrase(phrase) {
    const next = cleanPhrase(phrase);
    if (!next || next === this.phrase) return this.mode;
    const previous = this.mode;
    this.phrase = next;
    this.mode = phraseMode(next);
    if (this.mode !== previous) {
      // A different engine hears this phrase: drop the loaded one and build the
      // right one now. Leaving ready=false until something else called load()
      // meant the microphone was silently deaf after a switch.
      this.ready = false;
      this.head = null;
      this.wake = null;
      this.embeddings = [];
      this.hits = 0;
      this.error = null;
      this.reloading = this.load().catch((error) => {
        this.error = String(error?.message || error);
        return this;
      });
    }
    return this.mode;
  }

  /** The setting and the running value are the same value, in every mode. */
  setThreshold(value) {
    const next = Number(value);
    if (!Number.isFinite(next)) return this;
    this.threshold = next;
    if (this.head) this.head.threshold = next;
    return this;
  }

  reset() {
    this.filled = 0;
    this.sinceStep = 0;
    this.embeddings = [];
    this.hits = 0;
  }
}

/**
 * Run one complete utterance through the detector and return the peak score.
 * This is the honest way to test a neural wake word: fixed audio in, score out.
 */
export async function scoreClip(wake, samples16k) {
  wake.reset();
  wake.peak = 0;
  // Half a second of silence in front so the first embedding window is real,
  // and a full second behind, because 16 embeddings span 1.28 s after the
  // 0.76 s window — a short clip has not finished loading the history.
  const padded = new Float32Array(samples16k.length + RATE + RATE / 2);
  padded.set(samples16k, RATE / 2);
  // Step in real time: one 80 ms tick per 1280 samples, awaited, which is also
  // how the live loop behaves (a step finishes before the next one is due).
  for (let offset = 0; offset < padded.length; offset += SCORE_EVERY) {
    wake.feed(padded.subarray(offset, Math.min(padded.length, offset + SCORE_EVERY)));
    await wake.idle();
  }
  await wake.idle();
  return wake.peak;
}

async function ensureOrt(ortBase) {
  if (window.ort) return window.ort;
  const url = new URL('ort.wasm.min.js', ortBase).href;
  await new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = url;
    script.onload = resolve;
    script.onerror = () => reject(new Error(`could not load ${url}`));
    document.head.append(script);
  });
  if (!window.ort) throw new Error('onnxruntime-web did not define window.ort');
  // The wasm binary sits next to the loader; say so instead of relying on the
  // bundler's default path, which is wrong inside a Tauri asset URL.
  window.ort.env.wasm.wasmPaths = ortBase;
  return window.ort;
}
