// Audio both ways: Kokoro PCM down, microphone WAV up.
//
// Down: the server streams pcm_s16le. 24 kHz was Kokoro's rate, but I'm choosing a
// new voice route (P0-2), so the rate is no longer a constant: a RIFF/WAVE frame states
// its own rate and header, and `setTtsRate()` lets the shell announce any engine that
// still sends bare PCM. Nothing here may assume Kokoro.
// Up: 16 kHz mono WAV, because /v1/utterance hands the bytes to OpenRouter's
// transcription endpoint, which wants a container, not bare PCM.

const TTS_RATE = 24000;
const STT_RATE = 16000;

export class Speaker {
  constructor({ onLevel, onIdle } = {}) {
    this.onLevel = onLevel || (() => {});
    this.onIdle = onIdle || (() => {});
    this.context = null;
    this.gain = null;
    this.analyser = null;
    this.nextTime = 0;
    this.playing = 0;
    this.sources = new Set();
    this.raf = 0;
    // Who is waiting for this utterance's queue to drain. The voice loop used to poll
    // `playing` with a timer; see `whenDrained()` for why that cannot be the only path.
    this.idleWaiters = new Set();
    // Caption clock: seconds of *audio* played for the current utterance, and the
    // schedule of the chunks that make it up.
    this.origin = 0;
    this.queueEnd = 0;
    this.timeline = [];
    // Which utterance the clock above belongs to. The caption records this at the start
    // of a reply and refuses a clock with a different id, so the previous reply's played
    // position cannot be read as this one's (B-15, run 49027087576: a sample at 1 ms with
    // the last turn's 11.287 s of audio).
    this.utterance = 0;
    // Announced rate for bare PCM; a WAV frame overrides it per frame.
    this.rate = TTS_RATE;
  }

  /** The rate to use for bare PCM frames. A WAV frame carries its own, so this is only
   *  the fallback — announce it once when a non-Kokoro engine starts streaming. */
  setTtsRate(hz) {
    const value = Number(hz);
    if (Number.isFinite(value) && value >= 8000 && value <= 192000) this.rate = value;
  }

  ensure() {
    if (this.context) return this.context;
    this.context = new (window.AudioContext || window.webkitAudioContext)();
    this.gain = this.context.createGain();
    this.gain.gain.value = 1;
    this.analyser = this.context.createAnalyser();
    this.analyser.fftSize = 256;
    this.gain.connect(this.analyser);
    this.analyser.connect(this.context.destination);
    return this.context;
  }

  // Prime playback from a real click/key on WebView2 and Chromium. A suspended
  // context otherwise leaves queued audio permanently "playing" without sound.
  async resume() {
    const context = this.ensure();
    if (context.state === 'suspended') await context.resume();
  }

  // One binary frame from the server.
  push(frame) {
    // No reset here. A frame cannot tell a new reply from a pause inside this one: this
    // used to reset whenever nothing was playing, which was right for the reply boundary
    // and wrong for every synthesis gap. The voice loop fetches one clip per sentence, so
    // a slow `/v1/audio/speech` drains the queue mid-reply; the clock then restarted at
    // sentence 2 (`scheduled` 0.42 instead of 0.84, `played` 0 instead of 0.42) while the
    // caption's `shown` stayed monotonic, freezing the text until the end. The turn knows
    // where a reply starts, so the resets live there: `finishWireReply`, and the start of
    // a reply in main.js (the socket's `state.beginAssistant` and the local `speak()`).
    const context = this.ensure();
    const { samples, rate } = frame.decoded || this.decode(frame.body);
    if (!samples.length) return 0;
    const buffer = context.createBuffer(1, samples.length, rate);
    buffer.copyToChannel(samples, 0);
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(this.gain);
    const start = Math.max(context.currentTime + 0.02, this.nextTime);
    source.start(start);
    this.nextTime = start + buffer.duration;
    this.sources.add(source);
    this.playing = this.sources.size;
    // A clock the caption can read: when this utterance actually started playing
    // and when the queued audio runs out. Wall-clock typing drifted; this does not.
    if (!this.origin) this.origin = start;
    this.queueEnd = this.nextTime;
    this.timeline.push({ start: start - this.origin, end: this.nextTime - this.origin, duration: buffer.duration });
    source.onended = () => {
      if (!this.sources.delete(source)) return; // stopped sources cannot touch a new turn
      this.playing = this.sources.size;
      if (!this.playing) {
        this.onLevel(0);
        this.onIdle();
        this.drainWaiters();
      }
    };
    if (!this.raf) this.meter();
    return buffer.duration;
  }

  /** One frame -> float samples and the rate they were recorded at.
   *
   * A RIFF/WAVE frame states its own rate, so swapping the TTS engine needs no client
   * change; bare pcm_s16le falls back to the announced rate. Frames from the old build
   * are all bare PCM at 24 kHz, so this is additive, not a format change. */
  decode(bytes) {
    const ascii = (at) => String.fromCharCode(bytes[at], bytes[at + 1], bytes[at + 2], bytes[at + 3]);
    if (ascii(0) !== 'RIFF' || ascii(8) !== 'WAVE') return { samples: this.toFloat(bytes), rate: this.rate };
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    let rate = this.rate;
    for (let offset = 12; offset + 8 <= bytes.byteLength;) {
      const id = ascii(offset);
      const size = view.getUint32(offset + 4, true);
      if (id === 'fmt ' && offset + 16 <= bytes.byteLength) {
        rate = view.getUint32(offset + 12, true) || rate;
      }
      if (id === 'data') {
        const end = Math.min(bytes.byteLength, offset + 8 + size);
        return { samples: this.toFloat(bytes.subarray(offset + 8, end)), rate };
      }
      offset += 8 + size + (size % 2); // chunks are word-aligned
    }
    return { samples: this.toFloat(bytes.subarray(44)), rate };
  }

  toFloat(bytes) {
    const count = Math.floor(bytes.byteLength / 2);
    const view = new DataView(bytes.buffer, bytes.byteOffset, count * 2);
    const out = new Float32Array(count);
    for (let i = 0; i < count; i += 1) out[i] = view.getInt16(i * 2, true) / 32768;
    return out;
  }

  meter() {
    const bins = new Uint8Array(this.analyser.frequencyBinCount);
    const tick = () => {
      this.analyser.getByteTimeDomainData(bins);
      let peak = 0;
      for (let i = 0; i < bins.length; i += 1) peak = Math.max(peak, Math.abs(bins[i] - 128) / 128);
      this.onLevel(Math.min(1, peak * 2.2));
      this.raf = this.playing ? requestAnimationFrame(tick) : 0;
      if (!this.playing) this.onLevel(0);
    };
    this.raf = requestAnimationFrame(tick);
  }

  // Barge-in: stop immediately, drop the queue, tell the core.
  stop() {
    for (const source of this.sources) {
      source.onended = null;
      try { source.stop(); } catch { /* already stopped */ }
      source.disconnect();
    }
    this.sources.clear();
    this.playing = 0;
    // A stopped queue is a drained one: a caller awaiting `whenDrained()` must not
    // hang on a barge-in. It checks the loop's state itself and ends its reply there.
    this.drainWaiters('stopped');
    this.nextTime = 0;
    // Barge-in starts a fresh utterance clock.
    this.origin = 0;
    this.queueEnd = 0;
    this.timeline = [];
    this.utterance += 1;
    cancelAnimationFrame(this.raf);
    this.raf = 0;
    this.onLevel(0);
  }

  /** Seconds of audio in the current utterance that have actually played. */
  playedSeconds() {
    if (!this.context || !this.origin) return 0;
    const elapsed = this.context.currentTime - this.origin;
    // Provider timing is on decoded audio time, not network gaps between
    // chunks. An unplanned playback stall must also freeze the caption.
    return this.timeline.reduce((sum, chunk) => sum + Math.max(0, Math.min(
      chunk.duration, elapsed - chunk.start,
    )), 0);
  }

  /** Total audio queued for this utterance, in seconds. */
  scheduledSeconds() {
    return this.timeline.reduce((sum, chunk) => sum + chunk.duration, 0);
  }

  /** Chunk schedule relative to the utterance start, for caption mapping. */
  /**
   * Forget the finished utterance's clock.
   *
   * `stop()` does this, but `stop()` is the barge-in path. A reply that merely drains
   * never reaches it: onended -> onIdle -> finishWireReply(), which used to leave
   * `origin` pointing at reply 1's first sample and `timeline` holding reply 1's chunks.
   * Reply 2's frames were then appended to reply 1's timeline, so `scheduledSeconds()`
   * returned the session total and `playedSeconds()` opened at everything already
   * spoken - measured as `reply2 pushed scheduled=0.84 played=0.42` for one
   * 0.42 s chime, and 24.6 s of apparent caption drift in the MSI run.
   *
   * Deliberately not `stop()`: that would also drop `nextTime` and tear down a frame
   * still in flight. This only forgets the clock.
   */
  resetUtteranceClock() {
    this.origin = 0;
    this.queueEnd = 0;
    this.timeline = [];
    this.playing = this.sources.size;
    // A clock with a new id is a new utterance, whatever the caption still holds.
    this.utterance += 1;
  }

  /** Resolve when the queued audio has drained, from the audio graph and not a timer.
   *
   * The voice loop's `waitForPlayback()` polled `playing` every 80 ms. Chromium
   * throttles page timers to about once a minute when the window is occluded, and
   * Windows occludes the app during a long run; animation frames stop with them. B-15
   * measured the result (run 49027087576): the last sentence's audio ended, but
   * `playing` was only ever read by a timer that never ran, so the sentence loop sat in
   * `play 2` for 25 s, its `speak()` promise never resolved, `endStream()` never ran,
   * and the caption's own 300 ms settle timer was throttled by the same clock. The
   * caption read `shown 332/332`, `played == scheduled`, `playing: false`,
   * `streaming: true`, `voicePhase: "play 2"`.
   *
   * `onended` belongs to the audio graph, not to the timer queue, so it still fires in
   * that state. `timeoutMs` is a guard against a clock that never ends, never the
   * answer: it is the last resort, not the mechanism.
   */
  whenDrained({ signal, timeoutMs = 120000 } = {}) {
    if (!this.playing) return Promise.resolve('idle');
    if (signal?.aborted) return Promise.resolve('aborted');
    return new Promise((resolve) => {
      let timer = 0;
      const done = (why) => {
        this.idleWaiters.delete(done);
        signal?.removeEventListener?.('abort', onAbort);
        if (timer) clearTimeout(timer);
        resolve(why);
      };
      const onAbort = () => done('aborted');
      this.idleWaiters.add(done);
      signal?.addEventListener?.('abort', onAbort, { once: true });
      if (timeoutMs > 0) timer = setTimeout(() => done('timeout'), timeoutMs);
    });
  }

  /** Let every waiter know the queue is empty (or was stopped). */
  drainWaiters(why = 'idle') {
    for (const done of [...this.idleWaiters]) done(why);
  }

  clock() {
    return {
      id: this.utterance,
      played: this.playedSeconds(),
      scheduled: this.scheduledSeconds(),
      chunks: this.timeline.map(({ start, end, duration }) => ({ start, end, duration })),
      playing: this.playing > 0,
    };
  }

  async speak(text) {
    const { speech } = await import('./api.js');
    const response = await speech(text);
    const bytes = new Uint8Array(await response.arrayBuffer());
    this.push({ body: bytes });
  }
}

// ------------------------------------------------------------------ microphone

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

function resampleTo16k(input, inputRate) {
  if (inputRate === STT_RATE) return input;
  const ratio = inputRate / STT_RATE;
  const length = Math.floor(input.length / ratio);
  const out = new Float32Array(length);
  for (let i = 0; i < length; i += 1) {
    const start = Math.floor(i * ratio);
    const end = Math.min(input.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    for (let j = start; j < end; j += 1) sum += input[j];
    out[i] = end > start ? sum / (end - start) : input[start] || 0;
  }
  return out;
}

export class Microphone {
  constructor({ onLevel, onUtterance, onSpeechStart, onSpeechEnd, deviceId } = {}) {
    this.onLevel = onLevel || (() => {});
    this.onUtterance = onUtterance || (() => {});
    this.onSpeechStart = onSpeechStart || (() => {});
    this.onSpeechEnd = onSpeechEnd || (() => {});
    this.deviceId = deviceId || '';
    this.stream = null;
    this.context = null;
    this.node = null;
    this.chunks = [];
    this.recording = false;
    this.silence = 0;
    this.spoke = false;
  }

  async open() {
    if (this.stream) return;
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        deviceId: this.deviceId ? { exact: this.deviceId } : undefined,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1,
      },
    });
    this.context = new (window.AudioContext || window.webkitAudioContext)();
    const source = this.context.createMediaStreamSource(this.stream);
    // 2048 samples at 48 kHz ≈ 43 ms per callback: enough resolution for VAD,
    // and ScriptProcessor is the one API WebView2 has always had.
    this.node = this.context.createScriptProcessor(2048, 1, 1);
    // Read the rate once, at setup: close() nulls this.context, and a callback already
    // queued on the audio thread then fires with nothing left to read (live_turn_regressions
    // caught it as "Cannot read properties of null (reading 'sampleRate')").
    const rate = this.context.sampleRate;
    this.node.onaudioprocess = (event) => this.process(event.inputBuffer.getChannelData(0), rate);
    source.connect(this.node);
    this.node.connect(this.context.destination); // silent: we never write to it
  }

  process(block, rate) {
    let sum = 0;
    for (let i = 0; i < block.length; i += 1) sum += block[i] * block[i];
    const rms = Math.sqrt(sum / block.length);
    this.onLevel(Math.min(1, rms * 8));
    if (!this.recording) {
      if (rms > 0.02) {
        // Always-listening VAD: speech starts the clip, silence ends it.
        this.start();
        this.spoke = true;
        this.onSpeechStart();
        this.chunks.push(new Float32Array(block));
      }
      return;
    }
    this.chunks.push(new Float32Array(block));
    if (rms > 0.015) {
      this.silence = 0;
      this.spoke = true;
    } else {
      this.silence += block.length / rate;
      // 900 ms of quiet closes the utterance; 15 s hard cap matches the server.
      if (this.spoke && this.silence > 0.9) this.finish();
    }
  }

  start() {
    this.recording = true;
    this.chunks = [];
    this.silence = 0;
    this.spoke = false;
  }

  // Push-to-talk: ignore the VAD until released.
  hold() {
    this.start();
    this.spoke = true;
    this.paused = true;
  }

  release() {
    this.paused = false;
    if (this.recording) this.finish();
  }

  finish() {
    if (!this.recording) return;
    this.recording = false;
    const total = this.chunks.reduce((n, c) => n + c.length, 0);
    if (total < 1600) {
      this.chunks = [];
      return;
    }
    const joined = new Float32Array(total);
    let offset = 0;
    for (const chunk of this.chunks) {
      joined.set(chunk, offset);
      offset += chunk.length;
    }
    this.chunks = [];
    const wav = encodeWav(resampleTo16k(joined, this.context.sampleRate));
    this.onSpeechEnd();
    this.onUtterance(wav);
  }

  close() {
    this.recording = false;
    this.chunks = [];
    this.node?.disconnect();
    this.stream?.getTracks().forEach((track) => track.stop());
    this.stream = null;
    this.node = null;
    this.context?.close().catch(() => {});
    this.context = null;
  }
}
