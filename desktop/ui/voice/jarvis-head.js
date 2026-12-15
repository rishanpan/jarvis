// A local "Jarvis" detector head over the openWakeWord embedding chain.
//
// Why this exists: the bundled `hey_jarvis_v0.1.onnx` head scores a bare
// "Jarvis" at 0.000 and "Hey Jarvis" at 0.998 (measured on real Kokoro speech).
// It is trained for three syllables, so no threshold can recover a two-syllable
// name without drowning in false wakes. The embedding model underneath is
// phrase-agnostic, though: it maps 1.28 s of audio to 16 x 96 features whatever
// the words were.
//
// So this is a second, small classifier over exactly those features, trained on
// a multi-voice "Jarvis" corpus. It is
// local, offline, costs nothing per wake and streams no audio anywhere, which is
// what the wake word must do. The weights are int8 so the installer stays small.
//
// The input is the same 1536-float vector `WakeWord.step()` already builds for
// the openWakeWord head; nothing about the audio pipeline changes.

const HISTORY = 16;
const FEATURES = 96;

function decodeFloat32(base64) {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return new Float32Array(bytes.buffer);
}

function decodeInt8(base64) {
  const binary = atob(base64);
  const out = new Int8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) out[i] = (binary.charCodeAt(i) << 24) >> 24;
  return out;
}

export class JarvisHead {
  constructor(options = {}) {
    this.base = options.base || new URL('../vendor/wakeword/', import.meta.url).href;
    this.threshold = options.threshold ?? 0.7;
    this.ready = false;
    this.error = null;
    this.hidden = 0;
    this.w1 = null;
    this.b1 = null;
    this.w2 = null;
    this.b2 = 0;
    this.scale1 = 1;
    this.scale2 = 1;
  }

  async load() {
    if (this.ready) return this;
    // no-cache means revalidate, not skip: an upgrade that ships new weights must
    // not keep scoring with the version the WebView cached against the new code.
    const response = await fetch(new URL('jarvis-head.json', this.base).href, { cache: 'no-cache' });
    if (!response.ok) throw new Error(`no local Jarvis head (${response.status})`);
    const head = await response.json();
    // 1536 is the flattened history; 384 is the pooled form (mean, spread, early,
    // late) that keeps a coarse sense of frame order.
    if (head.input !== HISTORY * FEATURES && head.input !== 4 * FEATURES) {
      throw new Error('Jarvis head input does not match the embedding history');
    }
    this.hidden = Number(head.hidden) || 0;
    this.input = Number(head.input) || 1536;
    this.w1 = decodeInt8(head.w1.b);
    this.scale1 = Number(head.w1.scale) || 1;
    this.b1 = Float32Array.from(head.b1 || []);
    this.w2 = decodeInt8(head.w2.b);
    this.scale2 = Number(head.w2.scale) || 1;
    this.b2 = Number(head.b2) || 0;
    // Standardisation ships with the head: the raw embeddings sit at RMS ~16 and
    // saturate a tanh neuron before it has learned anything. Older head files
    // have no mu/sd and are used raw, which is what they were trained on.
    this.mu = head.mu ? new Float32Array(decodeFloat32(head.mu)) : null;
    this.sd = head.sd ? new Float32Array(decodeFloat32(head.sd)) : null;
    this.threshold = Number(head.threshold) || this.threshold;
    if (this.w1.length !== this.hidden * this.input || this.w2.length !== this.hidden) {
      throw new Error('Jarvis head weights are not the shape its metadata claims');
    }
    if (!this.b1 || this.b1.length !== this.hidden) {
      throw new Error('Jarvis head bias is not the shape its metadata claims');
    }
    // A head with means and no deviations used to throw a TypeError on this.sd,
    // and deviations without means silently skipped standardisation.
    if (Boolean(this.mu) !== Boolean(this.sd)) {
      throw new Error('Jarvis head ships means without deviations (or the reverse)');
    }
    if (this.mu && (this.mu.length !== this.input || this.sd.length !== this.input)) {
      throw new Error('Jarvis head standardisation is not the shape its metadata claims');
    }
    this.ready = true;
    return this;
  }

  /** @param {Float32Array} input 1536 floats, 16 embeddings x 96 */
  score(input) {
    if (!this.ready) return 0;
    const h = this.hidden;
    const mu = this.mu;
    const sd = this.sd;
    // A pooled head reads 384 frame statistics (mean, spread, early, late) rather
    // than the flattened 1536: a flat dense layer cannot tell frame order apart.
    const pooled = this.input === 384;
    const f = pooled ? 384 : 1536;
    let base = input;
    if (pooled) {
      const frames = this._frames || (this._frames = new Float32Array(1536));
      frames.set(input);
      base = this._pool || (this._pool = new Float32Array(384));
      for (let i = 0; i < 96; i += 1) {
        let sum = 0; let sq = 0; let early = 0; let late = 0;
        for (let t = 0; t < 16; t += 1) {
          const v = frames[t * 96 + i];
          sum += v; sq += v * v;
          if (t < 8) early += v; else late += v;
        }
        const mean = sum / 16;
        base[i] = mean;
        base[96 + i] = Math.sqrt(Math.max(0, sq / 16 - mean * mean));
        base[192 + i] = early / 8;
        base[288 + i] = late / 8;
      }
    }
    const x = mu ? this._norm || (this._norm = new Float32Array(f)) : base;
    if (mu) for (let i = 0; i < f; i += 1) x[i] = (base[i] - mu[i]) / sd[i];
    let sum = this.b2;
    for (let k = 0; k < h; k += 1) {
      let acc = this.b1[k];
      const base = k * f;
      for (let i = 0; i < f; i += 1) acc += x[i] * (this.w1[base + i] * this.scale1);
      const tanh = Math.tanh(acc);
      sum += tanh * (this.w2[k] * this.scale2);
    }
    return 1 / (1 + Math.exp(-sum));
  }
}

export default JarvisHead;
