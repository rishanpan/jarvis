// Microphone capture, adaptive VAD and WAV encoding for the desktop voice loop.
//
// Why this is not in audio.js: the VAD here has to serve three different jobs at
// once — clip the onset of a word (pre-roll), decide when a turn ended, and
// detect barge-in over loudspeaker audio. One fixed threshold cannot do all
// three, so the floor is tracked and every threshold is relative to it.
//
// The capture graph is deliberately plain: ScriptProcessor at the device rate,
// resampled to 16 kHz for the wake word and for the WAV we upload. AudioWorklet
// would be tidier but adds a module load that WebView2 resolves differently from
// file:// in dev, and 43 ms blocks are plenty for VAD.

const STT_RATE = 16000;

export function encodeWav(samples, sampleRate = STT_RATE) {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const write = (offset, text) => {
    for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
  };
  write(0, 'RIFF');
  view.setUint32(4, 36 + samples.length * 2, true);
  write(8, 'WAVE');
  write(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  write(36, 'data');
  view.setUint32(40, samples.length * 2, true);
  for (let i = 0; i < samples.length; i += 1) {
    const clamped = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(44 + i * 2, clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff, true);
  }
  return new Blob([buffer], { type: 'audio/wav' });
}

export function decodeWav(bytes) {
  // Enough of RIFF for the fixtures and for the live smoke probe.
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const tag = (offset) => String.fromCharCode(...bytes.subarray(offset, offset + 4));
  if (tag(0) !== 'RIFF' || tag(8) !== 'WAVE') throw new Error('not a WAV');
  let offset = 12;
  let rate = 16000;
  let channels = 1;
  while (offset + 8 <= bytes.byteLength) {
    const id = tag(offset);
    const size = view.getUint32(offset + 4, true);
    if (id === 'fmt ') {
      channels = view.getUint16(offset + 10, true);
      rate = view.getUint32(offset + 12, true);
    } else if (id === 'data') {
      const count = Math.floor(Math.min(size, bytes.byteLength - offset - 8) / 2);
      const out = new Float32Array(Math.floor(count / channels));
      for (let i = 0; i < out.length; i += 1) {
        out[i] = view.getInt16(offset + 8 + i * channels * 2, true) / 32768;
      }
      return { samples: out, sampleRate: rate, channels };
    }
    offset += 8 + size + (size % 2);
  }
  throw new Error('no data chunk');
}

// Box-filter decimation. Speech band is under 4 kHz, so averaging whole input
// samples is the right filter here and it keeps the code short.
export function resampleTo16k(input, inputRate) {
  if (inputRate === STT_RATE) return input;
  const ratio = inputRate / STT_RATE;
  const length = Math.floor(input.length / ratio);
  const out = new Float32Array(length);
  for (let i = 0; i < length; i += 1) {
    const start = Math.floor(i * ratio);
    const end = Math.max(start + 1, Math.min(input.length, Math.floor((i + 1) * ratio)));
    let sum = 0;
    for (let j = start; j < end; j += 1) sum += input[j];
    out[i] = sum / (end - start);
  }
  return out;
}

export function rms(block) {
  let sum = 0;
  for (let i = 0; i < block.length; i += 1) sum += block[i] * block[i];
  return Math.sqrt(sum / block.length);
}

/** Fraction of adjacent samples that cross zero: ~0.006 for a 220 Hz tone,
 *  ~0.5 for white noise, 0.05-0.25 for voiced speech. */
export function zeroCrossings(block) {
  let count = 0;
  for (let i = 1; i < block.length; i += 1) {
    if ((block[i] >= 0) !== (block[i - 1] >= 0)) count += 1;
  }
  return count / block.length;
}

/**
 * A two-band split, cheap enough to run on every audio block (no FFT).
 *
 * Speech carries most of its energy between roughly 300 Hz and 2.5 kHz; a bass
 * note, a fan hum or a door thud sits below that, and keys, hiss and cymbals sit
 * above it. This is the first half of the barge-in gate: a loud steady tone must
 * not read as a person interrupting.
 */
export class BandSplit {
  constructor(rate, lowHz = 300, highHz = 2500) {
    this.lowA = 1 - Math.exp((-2 * Math.PI * lowHz) / rate);
    this.highA = 1 - Math.exp((-2 * Math.PI * highHz) / rate);
    this.lowY = 0;
    this.hpY = 0;
    this.hpX = 0;
  }

  analyse(block) {
    let total = 0;
    let low = 0;
    let high = 0;
    for (let i = 0; i < block.length; i += 1) {
      const x = block[i];
      total += x * x;
      // one-pole low-pass
      this.lowY += this.lowA * (x - this.lowY);
      low += this.lowY * this.lowY;
      // one-pole high-pass
      this.hpY = this.highA * (this.hpY + x - this.hpX);
      this.hpX = x;
      high += this.hpY * this.hpY;
    }
    const n = Math.max(1, block.length);
    total /= n;
    low /= n;
    high /= n;
    const mid = Math.max(0, total - low - high);
    return { total, low, high, mid, midRatio: total > 1e-9 ? mid / total : 0 };
  }
}

/**
 * One open microphone, one VAD, three consumers (wake word, turn capture,
 * barge-in). `open()` is idempotent so the settings pane and the hotkey can both
 * ask for it.
 */
export class VoiceMic {
  constructor(options = {}) {
    this.onLevel = options.onLevel || (() => {});
    this.onSpeechStart = options.onSpeechStart || (() => {});
    this.onSpeechEnd = options.onSpeechEnd || (() => {});
    this.onAudio16k = options.onAudio16k || (() => {}); // every block, for the wake word
    this.onUtterance = options.onUtterance || (() => {});
    this.onBargeIn = options.onBargeIn || (() => {});

    this.deviceId = options.deviceId || '';
    this.speechThreshold = options.speechThreshold ?? 0.018;
    this.floor = 0.004;
    this.started = 0;
    this.stream = null;
    this.context = null;
    this.node = null;

    // Capture state
    this.recording = false;
    this.manual = false; // push-to-talk: VAD may not end the clip
    // Always-listening mode turns this off: the wake word, not the VAD, decides
    // when a clip becomes an utterance. Anything else streams a quiet room to
    // paid STT all day.
    this.autoCapture = options.autoCapture === true;
    this.maxWait = 4;
    // F08: a flat 0.62 s endpoint cut sentences at a natural breath. The limit
    // now depends on how much the speaker has said: a short command keeps the
    // floor open through a 2 s mid-sentence pause, and only a long, clearly
    // finished utterance is closed quickly. Override with `pauseLimit`.
    this.endSilence = options.endSilence ?? 2.4; // pause after a short utterance
    this.endSilenceLong = options.endSilenceLong ?? 1.5; // after 8 s of speech
    this.longClip = options.longClip ?? 8;
    this.maxCapture = options.maxCapture ?? 60; // was a hard 20 s cut mid-word
    this.bands = null; // created on first block: needs the real sample rate
    this.chunks = [];
    this.silence = 0;
    this.samples = 0;
    this.spoke = false;
    this.preroll = [];

    // Barge-in state
    this.monitor = false;
    this.loudBlocks = 0;
    this.monitorSince = 0;
    this.capture16k = new Float32Array(0);

    // Speech-aware barge-in (F08): a steady loud tone is not an interruption.
    this.playbackFloor = 0.004; // echo/music residual while the reply plays
    this.envelope = []; // recent block RMS, oldest first
    this.qualifiedMs = 0; // how much speech-like audio has been heard
    this.lastQualifiedAt = 0;
    this.lastGapAt = 0;
  }

  async open() {
    if (this.stream) return this;
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('this webview has no microphone API');
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        deviceId: this.deviceId ? { exact: this.deviceId } : undefined,
        channelCount: 1,
        // AEC matters here: without it the assistant's own voice comes back
        // through the speakers and every reply is a self-barge-in.
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
    const Ctx = window.AudioContext || window.webkitAudioContext;
    this.context = new Ctx();
    if (this.context.state === 'suspended') await this.context.resume();
    const source = this.context.createMediaStreamSource(this.stream);
    this.node = this.context.createScriptProcessor(1024, 1, 1);
    this.started = performance.now();
    // Read the rate once, at setup: close() nulls this.context, and a callback already
    // queued on the audio thread then fires with nothing left to read
    // ("Cannot read properties of null (reading 'sampleRate')" in live_turn_regressions).
    const rate = this.context.sampleRate;
    this.node.onaudioprocess = (event) => {
      if (event.playbackTime === undefined) return;
      this.process(event.inputBuffer.getChannelData(0), rate);
    };
    source.connect(this.node);
    // A ScriptProcessor only runs when connected; a zero gain keeps it silent.
    const sink = this.context.createGain();
    sink.gain.value = 0;
    this.node.connect(sink);
    sink.connect(this.context.destination);
    return this;
  }

  get rate() {
    return this.context?.sampleRate || 48000;
  }

  process(block, rate) {
    // P0-14 chime gate (client half; main.js sets `window.__jrChimeUntil`).
    // While the listening tone plays, its tail must not reach the VAD, the pre-roll or the
    // 16 kHz stream we send to STT — otherwise the tone becomes a stray [unk] before the
    // first word, or (worse) an early clip start that eats that word. Drop whole blocks
    // until the guard passes; do not reset the clip, so push-to-talk keeps its place and
    // only loses the leading blocks.
    if (performance.now() < (window.__jrChimeUntil || 0)) return;
    const level = rms(block);
    // Noise floor: rises slowly, falls fast, so a fan spinning up does not
    // permanently deafen the detector and a quiet room re-arms it.
    this.floor = level > this.floor ? this.floor * 0.98 + level * 0.02 : this.floor * 0.7 + level * 0.3;
    this.floor = Math.min(0.05, Math.max(0.0015, this.floor));
    const threshold = Math.max(this.speechThreshold, this.floor * 2.8);
    const loud = level > threshold;
    this.onLevel(Math.min(1, (level / Math.max(threshold, 1e-3)) * 0.5));

    const pcm16k = resampleTo16k(block, rate);
    this.onAudio16k(pcm16k, rate);

    this.bands = this.bands || new BandSplit(rate);
    const band = this.bands.analyse(block);

    // Barge-in: only while the speaker is playing, and only after a short grace
    // so the first frame of our own audio cannot trigger it. A candidate must
    // (a) rise above the playback floor, (b) sit in the speech band, and
    // (c) last long enough with an envelope that moves like speech. A steady
    // tone, bass, keys and a cough each fail at least one test.
    if (this.monitor && !this.recording) {
      const now = performance.now();
      const graceOver = now - this.monitorSince > 220;
      // Track the room + our own playback residual while nothing is speaking.
      this.playbackFloor = this.playbackFloor * 0.98 + level * 0.02;
      this.playbackFloor = Math.min(0.08, Math.max(0.0015, this.playbackFloor));
      this.envelope.push(level);
      if (this.envelope.length > 10) this.envelope.shift();
      const meanEnv = this.envelope.reduce((a, b) => a + b, 0) / this.envelope.length;
      const mod = meanEnv > 1e-6
        ? Math.sqrt(this.envelope.reduce((a, b) => a + (b - meanEnv) ** 2, 0) / this.envelope.length) / meanEnv
        : 0;
      const zcr = zeroCrossings(block);
      // Voiced speech: most energy between 300 Hz and 2.5 kHz, and well more in
      // that band than above it. White noise is flat and fails both tests.
      const speechBand = band.midRatio > 0.4 && band.mid > band.high * 1.5 && zcr > 0.02 && zcr < 0.40;
      const aboveFloor = graceOver && level > Math.max(threshold, this.playbackFloor * 2.2);
      // A human interruption starts after a gap and then modulates; a music bed
      // does neither reliably at the same time.
      const hasGap = now - this.lastGapAt > 120;
      const speechy = aboveFloor && speechBand && (mod > 0.12 || hasGap);
      if (!loud || level < this.playbackFloor * 1.2) this.lastGapAt = now;
      if (speechy) {
        this.qualifiedMs += (block.length / rate) * 1000;
        this.lastQualifiedAt = now;
      } else if (now - this.lastQualifiedAt > 200) {
        this.qualifiedMs = 0;
      }
      if (this.qualifiedMs >= 400) {
        this.qualifiedMs = 0;
        this.monitor = false;
        this.envelope = [];
        // Include the blocks already heard; the interrupting words form the next turn.
        this.begin(false, 0.35);
        this.onBargeIn();
        return;
      }
    }

    if (!this.recording) {
      // Keep 300 ms of pre-roll so the first consonant is not lost.
      this.preroll.push(new Float32Array(block));
      const budget = Math.ceil((rate * 0.3) / block.length);
      while (this.preroll.length > budget) this.preroll.shift();
      if (loud && this.autoCapture) {
        this.begin(false);
        this.spoke = true;
      }
      return;
    }

    this.chunks.push(new Float32Array(block));
    this.samples += block.length;
    if (loud) {
      this.silence = 0;
      this.spoke = true;
    } else {
      this.silence += block.length / rate;

    }
    // Bound a wait for a follow-up separately from the hard speech duration.
    // Silence, key taps, and continuously loud input must all leave capture.
    const pauseLimit = this.samples / rate < this.longClip ? this.endSilence : this.endSilenceLong;
    if (!this.manual && this.spoke && this.silence > pauseLimit) this.finish();
    else if (!this.manual && !this.spoke && this.samples / rate > this.maxWait) this.finish();
    else if (this.samples / rate > this.maxCapture) this.finish();
  }

  begin(manual = false, prerollSeconds = 0.3, maxWait = 4) {
    if (!this.stream || this.recording) return false;
    this.maxWait = maxWait;
    this.recording = true;
    this.manual = manual;
    this.chunks = [];
    this.samples = 0;
    this.silence = 0;
    this.spoke = false;
    this.capture16k = new Float32Array(0);
    const keep = Math.max(0, Math.round((prerollSeconds * this.rate) / 1024));
    const preroll = keep ? this.preroll.slice(-keep) : [];
    for (const chunk of preroll) this.chunks.push(new Float32Array(chunk));
    this.preroll = [];
    this.onSpeechStart();
    return true;
  }

  /** Push-to-talk down. */
  hold() {
    return this.begin(true, 0.15);
  }

  /** Push-to-talk up: close the clip even if he never made a sound. */
  release() {
    if (this.recording) this.finish();
  }

  finish() {
    if (!this.recording) return;
    this.recording = false;
    const total = this.chunks.reduce((n, c) => n + c.length, 0);
    const joined = new Float32Array(total);
    let offset = 0;
    for (const chunk of this.chunks) {
      joined.set(chunk, offset);
      offset += chunk.length;
    }
    this.chunks = [];
    this.preroll = [];
    // Under 200 ms of audio is a keypress, not a request.
    if (!this.spoke || total / this.rate < 0.2) {
      this.onSpeechEnd(0);
      return;
    }
    this.onSpeechEnd((joined.length / this.rate) * 1000);
    this.onUtterance(encodeWav(resampleTo16k(joined, this.rate)));
  }

  cancel() {
    this.recording = false;
    this.manual = false;
    this.chunks = [];
    this.preroll = [];
    this.silence = 0;
    this.spoke = false;
    this.qualifiedMs = 0;
    this.envelope = [];
    this.setMonitor(false);
  }

  setMonitor(active) {
    this.monitor = Boolean(active);
    this.loudBlocks = 0;
    this.qualifiedMs = 0;
    this.envelope = [];
    this.lastGapAt = performance.now();
    this.monitorSince = performance.now();
    // Do not carry one session's room noise into the next reply's gate.
    if (!active) this.playbackFloor = 0.004;
  }

  close() {
    this.recording = false;
    this.monitor = false;
    this.chunks = [];
    this.preroll = [];
    this.node?.disconnect();
    this.stream?.getTracks().forEach((track) => track.stop());
    this.stream = null;
    this.node = null;
    this.context?.close().catch(() => {});
    this.context = null;
  }
}
