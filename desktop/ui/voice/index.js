// The desktop voice loop: microphone, push-to-talk, "hey jarvis", speech out,
// barge-in. One object that owns the mic, so nothing else can fight it for the
// device.
//
// Path for a spoken turn (this is the only one /v1 can do): WAV up to
// /v1/utterance -> server transcribes and thinks -> reply text back -> we split
// it into sentences, synthesise two ahead through /v1/audio/speech and play them
// in order. Typed turns take the socket path in src/main.js, where the server
// streams pcm itself; both end up in the same Speaker queue.
//
// Barge-in is decided here, on the client, because it has to be immediate: the
// moment three loud blocks arrive mid-reply we stop the speaker, tell the server
// to stop synthesising (cmd idle), and start capturing the words that
// interrupted — those are the next request, not noise to be dropped.

import { VoiceMic } from './mic.js';
import { WakeWord, DEFAULT_THRESHOLD } from './wakeword.js';

export const SENTENCE = /(?<=[.!?…])\s+|\n+/;

/** "Hey Jarvis, turn the light on" -> "turn the light on".
 *
 * 7.2: the wake phrase is a setting, so the prefix to strip is the configured one
 * (plus the usual lead-in), not a hard-coded "hey jarvis".
 */
export function stripWake(text, phrase = 'jarvis') {
  const trimmed = String(text || '').trim();
  const words = String(phrase || 'jarvis')
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s'-]/gu, ' ')
    .trim()
    .split(/\s+/)
    .filter(Boolean)
    .map((word) => word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  if (!words.length) return trimmed;
  const body = words.join('\\s+');
  const match = trimmed.match(new RegExp(`^(?:(?:hey|hi|ok|okay|yo)\\s+)?(?:${body})\\b[\\s,.:;!?—-]*`, 'i'));
  return match ? trimmed.slice(match[0].length).trim() : trimmed;
}

export function splitSentences(text) {
  return String(text || '')
    .split(SENTENCE)
    .map((part) => part.trim())
    .filter(Boolean);
}

export function createVoice(options = {}) {
  return new VoiceLoop(options);
}

export class VoiceLoop {
  /**
   * @param {object} options
   * @param {object} options.speaker   {push(frame), stop(), speak(text), playing}
   * @param {(blob: Blob) => Promise<{transcript: string, turn: object}>} options.utterance
   * @param {(text: string) => Promise<Response>} options.speech  raw pcm response
   * @param {(name: string, args?: object) => void} options.command  socket command
   * @param {(state: string) => void} options.onState
   * @param {(level: number) => void} options.onLevel
   * @param {(text: string) => void} options.onTranscript
   * @param {(text: string) => void} options.onNotice
   * @param {(score: number) => void} options.onWakeScore
   */
  constructor(options = {}) {
    this.speaker = options.speaker;
    // Where speak() is right now: 'start', 'synth N', 'play N', 'done'. Published with
    // the caption so a reply that never resolves says which await it is sitting on
    // (B-15, run 49021811728: caption closed its eyes with `streaming: true` and no
    // way to tell a stuck fetch from a stuck playback poll).
    this.phase = 'idle';
    this.utterance = options.utterance || (async () => ({ transcript: '', turn: {} }));
    this.speech = options.speech;
    this.command = options.command || (() => {});
    this.onState = options.onState || (() => {});
    this.onLevel = options.onLevel || (() => {});
    this.onTranscript = options.onTranscript || (() => {});
    this.onNotice = options.onNotice || (() => {});
    this.onWakeScore = options.onWakeScore || (() => {});
    this.onRequest = options.onRequest;
    this.onSpoken = options.onSpoken || (() => {});
    this.generation = 0;
    this.turn = null;
    this.opening = null;
    this.session = false;

    this.wakeEnabled = Boolean(options.wakeWord);
    this.wakeThreshold = options.wakeThreshold ?? DEFAULT_THRESHOLD;
    // 7.2: which phrase wakes him. The default is "hey jarvis", the phrase the bundled
    // model was trained for. Any other phrase is not heard by the model on its own, and
    // 8.0.1 does not match transcripts, so such a phrase cannot wake him: pick one from
    // the model's list or hands-free opens nothing (config.js, wakeword.js `phraseMode`).
    this.wakePhrase = String(options.wakePhrase || 'hey jarvis');
    this.bargeIn = options.bargeIn !== false;
    this.alwaysListening = false;

    this.mic = null;
    this.wake = null;
    this.state = 'standby';
    this.busy = false;
    this.prefetch = null;
    this.queue = Promise.resolve();
    this.stats = { turns: 0, wakes: 0, bargeIns: 0, lastFirstAudioMs: null, lastTurnMs: null };
  }

  // ---------------------------------------------------------------- lifecycle

  /** Open the microphone first (it is what the user expects to fail), then the
   *  wake word in the background so a missing model never blocks push-to-talk. */
  async start() {
    if (this.mic) return this;
    if (this.opening) return this.opening;
    const generation = this.generation;
    const mic = new VoiceMic({
      deviceId: this.deviceId,
      autoCapture: false,
      onLevel: (level) => {
        if (!this.speaker?.playing) this.onLevel(level * 0.6);
      },
      onSpeechStart: () => {
        if (this.state === 'standby') this.setState('listening');
      },
      onSpeechEnd: (duration) => {
        if (!duration) {
          this.session = false;
          this.setState('standby');
          this.closeIfIdle();
        } else if (this.state === 'listening') this.setState('processing');
      },
      onUtterance: (wav) => this.run(wav),
      onBargeIn: () => this.interrupt({ capture: true }),
      onAudio16k: (block) => this.listen(block),
    });
    this.opening = (async () => {
      try {
        await mic.open();
        if (generation !== this.generation) mic.close();
        else this.mic = mic;
      } catch (error) {
        mic.close();
        if (generation === this.generation) {
          this.onNotice(`Microphone unavailable: ${String(error?.message || error).slice(0, 120)}`);
        }
      }
      if (this.mic && this.wakeEnabled) this.loadWake();
      return this;
    })().finally(() => { this.opening = null; });
    return this.opening;
  }

  loadWake() {
    // One load, awaited by every caller. Returning `this.wake` while its own `load()`
    // was still in flight handed the second caller an instance with `ready: false`, and
    // the caller treats truthiness as "loaded" (main.js `setAlwaysListening`): it then
    // told the user he was listening for a phrase against a model that had not armed.
    if (this.wake?.ready) return Promise.resolve(this.wake);
    if (this.wakeLoading) return this.wakeLoading;
    this.wakeLoading = (async () => {
      try {
        this.wake = new WakeWord({
          threshold: this.wakeThreshold,
          phrase: this.wakePhrase,
          onScore: (score) => this.onWakeScore(score),
          onWake: () => this.fired(),
        });
        await this.wake.load();
      } catch (error) {
        this.wake = null;
        this.onNotice(`Wake word model did not load; push-to-talk still works. (${String(error?.message || error).slice(0, 90)})`);
      }
      return this.wake;
    })().finally(() => { this.wakeLoading = null; });
    return this.wakeLoading;
  }

  /** Settings › Voice: the phrase can change while the app is running. */
  setWakePhrase(phrase) {
    // Fall back to the model's own phrase, not "Jarvis": an empty setting must not
    // leave hands-free on a phrase this build cannot hear.
    this.wakePhrase = String(phrase || 'hey jarvis');
    return this.wake?.setPhrase(this.wakePhrase) || null;
  }

  /** True when the phrase can only be matched in a transcript, not by the model. */
  get wakeMode() {
    return this.wake?.mode || null;
  }

  setWakeEnabled(enabled) {
    this.wakeEnabled = Boolean(enabled);
    // With the wake word armed the microphone is a listener, not a recorder:
    // the phrase opens the clip. Push-to-talk still works either way.
    if (this.mic) {
      this.mic.autoCapture = false;
    }
    if (this.wakeEnabled) this.loadWake();
    else this.closeIfIdle();
  }

  stop() {
    this.cancelWork();
    this.session = false;
    this.mic?.close();
    this.mic = null;
    this.setState('standby');
  }

  closeIfIdle() {
    if (this.wakeEnabled || this.session || this.busy || this.mic?.recording) return;
    this.mic?.close();
    this.mic = null;
  }

  cancelWork() {
    this.generation += 1;
    this.turn?.abort();
    this.turn = null;
    this.busy = false;
    this.speaker?.stop?.();
    this.mic?.setMonitor(false);
  }

  // An explicit dock click or a known wake word starts a short hands-free session.
  // PTT stays single-turn; no passive VAD audio is uploaded outside either path.
  capture({ manual = false, followUp = false, preroll = 0 } = {}) {
    if (!this.mic || this.mic.recording) return false;
    this.session = !manual;
    this.feedbackCue = !followUp;
    const started = this.mic.begin(manual, preroll, followUp ? 5 : 6);
    if (started) this.setState('listening');
    return started;
  }

  setState(state) {
    if (this.state === state) return;
    this.state = state;
    this.onState(state);
  }

  // ------------------------------------------------------------------ inputs

  /** Every 16 kHz block: only the wake word when nothing else is happening. */
  listen(block) {
    if (!this.wake || !this.wakeEnabled) return;
    if (this.busy || this.speaker?.playing || this.mic?.recording) return;
    this.wake.feed(block);
    if (this.state !== 'standby' && !this.mic?.recording) this.setState('standby');
  }

  fired(score) {
    if (this.busy || this.speaker?.playing || this.mic?.recording) return;
    if (!this.capture({ preroll: 0.45 })) return;
    this.stats.wakes += 1;
    this.onNotice(`Heard “${this.wakePhrase}”${score ? ` (${score.toFixed(2)})` : ''}`);
    this.wake?.reset();
  }

  hold() {
    return this.capture({ manual: true, preroll: 0.15 });
  }

  release() {
    if (this.mic?.recording && this.mic.manual) this.mic.release();
  }

  interrupt({ capture = false } = {}) {
    const active = this.busy || this.speaker?.playing;
    if (active) {
      this.stats.bargeIns += 1;
      this.cancelWork();
      this.command('interrupt', {});
    }
    if (capture) {
      // VoiceMic has already included the interrupting words in pre-roll.
      this.session = true;
      this.feedbackCue = false;
      this.setState('listening');
    }
    return Boolean(active);
  }

  // ------------------------------------------------------------------- turns

  /** The whole spoke-a-request path. Failures must always return to standby. */
  async run(wav) {
    if (this.busy) return null;
    this.busy = true;
    const generation = ++this.generation;
    const controller = new AbortController();
    this.turn = controller;
    const { signal } = controller;
    this.setState('processing');
    const started = performance.now();
    let answered = false;
    try {
      const result = await this.utterance(wav, { signal });
      if (generation !== this.generation) return null;
      const transcript = String(result?.transcript || '').trim();
      if (!transcript) {
        this.onNotice('I did not catch that.');
        return null;
      }
      const request = stripWake(stripWake(transcript, this.wakePhrase));
      if (!request) {
        answered = true; // just the wake word; open a fresh short capture
        return null;
      }
      this.onTranscript(request);
      this.stats.turns += 1;
      // New backend: STT completes first, and the same socket that handles typed
      // prompts can stream the answer and real word timings without another TTS pass.
      if (!result?.turn && this.onRequest) {
        await this.onRequest(request, { signal });
        answered = true;
      } else {
        const spoken = result?.turn?.spoken;
        const reply = (typeof spoken === 'string' && spoken.trim())
          || String(result?.turn?.text || '').trim();
        if (reply) {
          this.onSpoken(reply);
          await this.speak(reply, { signal });
          answered = true;
        }
      }
      this.stats.lastTurnMs = Math.round(performance.now() - started);
      return result;
    } catch (error) {
      if (!signal.aborted) this.onNotice(`Voice turn failed: ${String(error?.message || error).slice(0, 120)}`);
      return null;
    } finally {
      if (generation === this.generation) {
        this.turn = null;
        this.busy = false;
        this.mic?.setMonitor(false);
        this.setState('standby');
        if (this.session && answered && this.capture({ followUp: true })) {
          // Keep the same conversation open; a silent window exits automatically.
        } else {
          this.session = false;
          this.closeIfIdle();
        }
      }
    }
  }

  /**
   * Sentence-pipelined playback: synthesise the next sentence while the current
   * one is playing. Whole replies would add a second of dead air before the
   * first word; one call per word would waste the cache.
   */
  async speak(text, { signal } = {}) {
    const sentences = splitSentences(text);
    if (!sentences.length || !this.speech) return;
    if (signal?.aborted) return;
    this.phase = 'start';
    this.speaker?.stop?.();

    const started = performance.now();
    // One synthesis per sentence, ever: a Map of in-flight promises, not a
    // single-slot cache. The single slot made the prefetched sentence request
    // twice because the loop consumed it before the prefetch window looked.
    const pending = new Map();
    const synthAt = (index) => {
      if (!pending.has(index)) {
        pending.set(
          index,
          Promise.resolve().then(() => this.speech(sentences[index], { signal }))
            .then((response) => response.arrayBuffer())
            .then((buffer) => new Uint8Array(buffer)),
        );
      }
      return pending.get(index);
    };

    try {
      for (let index = 0; index < sentences.length; index += 1) {
        this.phase = `synth ${index}`;
        const current = await synthAt(index);
        if (signal?.aborted) return; // stopped while synthesis or decode was pending
        if (index === 0) {
          this.stats.lastFirstAudioMs = Math.round(performance.now() - started);
          this.setState('speaking');
          this.mic?.setMonitor(this.bargeIn);
        }
        // Keep only one more provider request in flight.
        if (index + 1 < sentences.length) synthAt(index + 1).catch(() => {});
        this.phase = `play ${index}`;
        this.speaker.push({ body: current, clip: true,
          chars: sentences[index].length + (index ? 1 : 0) });
        pending.delete(index);
        await this.waitForPlayback(signal);
        if (signal?.aborted || this.state !== 'speaking') break;
      }
    } finally {
      this.phase = 'done';
      if (!signal?.aborted) this.mic?.setMonitor(false);
    }
  }

  /** Resolves when the speaker queue drains (or barge-in clears it). */
  waitForPlayback(signal) {
    if (signal?.aborted || !this.speaker?.playing || this.state !== 'speaking') {
      return Promise.resolve();
    }
    // An event, not a poll. An occluded WebView2 throttles page timers to about once a
    // minute while `onended` keeps firing, and the old 80 ms poll then never ran again:
    // the last sentence sat in `play 2` with its audio already finished (B-15, run
    // 49027087576). `Speaker.whenDrained()` waits on the queue's own end and keeps the
    // long timeout only as a guard against a clock that never ends.
    if (typeof this.speaker?.whenDrained === 'function') {
      return this.speaker.whenDrained({ signal }).then(() => undefined);
    }
    // A shell without that event keeps the old poll, so this is additive.
    return new Promise((resolve) => {
      const started = performance.now();
      const tick = () => {
        if (signal?.aborted || !this.speaker?.playing || this.state !== 'speaking') return resolve();
        if (performance.now() - started > 120000) return resolve();
        setTimeout(tick, 80);
      };
      tick();
    });
  }
}
