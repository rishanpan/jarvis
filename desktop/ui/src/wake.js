// Always-listening wake word, using the openWakeWord port (voice/wakeword.js).
//
// Deliberately separate from src/audio.js: the wake detector wants a continuous
// 16 kHz stream and never records, while the utterance recorder starts only when
// the phrase fires. Two streams over one device is fine in Chromium/WebView2, and
// separating them means a detector crash cannot take the recorder with it.
//
// The score is printed to the console at debug level only: a wake word that logs
// every score in production is noise (and a tiny privacy leak on a shared screen).

// Loaded lazily: the wake word needs 3 ONNX models and onnxruntime-web. If any
// of that is missing (a trimmed build, a bad path), the app must still boot and
// just say "wake word unavailable" — a static import here once took the whole
// module graph down with a 404 for voice/wakeword.js.
let WakeWordModule = null;
async function loadDetectorModule() {
  WakeWordModule = WakeWordModule || (await import('../voice/wakeword.js'));
  return WakeWordModule;
}

import { cleanPhrase, matchesWakePhrase, phraseMode } from './wakephrase.js';

const TARGET_RATE = 16000;

export class WakeListener {
  constructor({ threshold = 0.55, phrase = 'Jarvis', onWake, onScore } = {}) {
    this.threshold = threshold;
    this.phrase = cleanPhrase(phrase);
    this.mode = phraseMode(this.phrase);
    this.onWake = onWake || (() => {});
    this.onScore = onScore || (() => {});
    this.detector = null;
    this.stream = null;
    this.context = null;
    this.node = null;
    this.armed = false;
    this.cooldownUntil = 0;
    this.buffer = new Float32Array(0);
  }

  async start() {
    if (this.armed) return true;
    if (this.mode === 'transcript') {
      // No model can hear this phrase: the caller matches transcripts instead
      // (matchTranscript) and the microphone stays closed until a turn.
      return false;
    }
    const { WakeWord } = await loadDetectorModule();
    this.detector = new WakeWord({
      threshold: this.threshold,
      phrase: this.phrase,
      onWake: (score) => this.fire(score),
      onScore: (score) => this.onScore(score),
    });
    await this.detector.load();
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1,
      },
    });
    this.context = new (window.AudioContext || window.webkitAudioContext)();
    const source = this.context.createMediaStreamSource(this.stream);
    this.node = this.context.createScriptProcessor(1024, 1, 1);
    this.node.onaudioprocess = (event) => this.push(event.inputBuffer.getChannelData(0));
    source.connect(this.node);
    this.node.connect(this.context.destination);
    this.armed = true;
    return true;
  }

  push(block) {
    if (!this.armed) return;
    const samples = this.resample(block, this.context.sampleRate);
    // Keep a small tail so a phrase split across two audio callbacks still
    // reaches the detector intact.
    const joined = new Float32Array(this.buffer.length + samples.length);
    joined.set(this.buffer);
    joined.set(samples, this.buffer.length);
    this.buffer = joined.length > TARGET_RATE ? joined.slice(joined.length - TARGET_RATE) : joined;
    try {
      this.detector.feed(samples);
    } catch {
      // Never let the detector take the microphone session with it.
    }
  }

  resample(input, rate) {
    if (rate === TARGET_RATE) return input;
    const ratio = rate / TARGET_RATE;
    const length = Math.floor(input.length / ratio);
    const out = new Float32Array(length);
    for (let i = 0; i < length; i += 1) out[i] = input[Math.floor(i * ratio)] || 0;
    return out;
  }

  /** Settings › Voice: change the phrase while running. */
  setPhrase(phrase) {
    this.phrase = cleanPhrase(phrase);
    this.mode = phraseMode(this.phrase);
    this.detector?.setPhrase(this.phrase);
    return this.mode;
  }

  /** Transcript path for phrases the model cannot hear. */
  matchTranscript(text) {
    if (this.mode !== 'transcript' || !this.armed) return false;
    if (!matchesWakePhrase(text, this.phrase)) return false;
    this.fire(1);
    return true;
  }

  fire(score) {
    const now = Date.now();
    // The phrase takes ~1.3 s of audio and the tail repeats; without the cooldown
    // one "hey jarvis" fires three or four times.
    if (now < this.cooldownUntil) return;
    this.cooldownUntil = now + 2500;
    this.onWake(score);
  }

  stop() {
    this.armed = false;
    this.node?.disconnect();
    this.stream?.getTracks().forEach((track) => track.stop());
    this.context?.close().catch(() => {});
    this.stream = null;
    this.node = null;
    this.context = null;
  }
}
