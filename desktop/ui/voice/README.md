# Voice loop (`app/ui/voice/`)

One microphone session, one state machine, one owner. WebView2 has no Web Speech
recognition, so everything here is ours.

```
mic.js        capture → adaptive-floor VAD → WAV (16 kHz mono); also the barge-in detector
              and the 16 kHz tap the wake word listens on
wakeword.js   onnxruntime-web + openWakeWord ("hey jarvis"): 3 ONNX models, 0.785 s
              window, 16-embedding decision every 80 ms
index.js      createVoice(): PTT, wake-triggered turn, /v1/utterance, sentence-pipelined
              /v1/audio/speech, barge-in, state callbacks
livetest.html the harness page the QA suite drives (not part of the product UI)
vendor/       wakeword models (3.6 MB) and ort 1.20.1 wasm (11 MB) — bundled, offline
```

## Contract

```js
import { createVoice } from '../voice/index.js';
const voice = createVoice({
  speaker,                 // { push({body}), stop(), playing }
  utterance: (wav) => api.utterance(wav),   // -> {transcript, turn}
  speech: (text) => api.speech(text),       // -> raw pcm Response (24 kHz s16le)
  command: (name, args) => realtime.emitCmd(name, args),
  onState, onLevel, onTranscript, onNotice,
  wakeWord: false,
});
await voice.start();        // opens the mic; loads the wake word in the background
voice.hold(); voice.release();   // push-to-talk
voice.setWakeEnabled(true);      // loads the models, gates VAD on the wake word
voice.stats;                     // {turns, wakes, bargeIns, lastFirstAudioMs, lastTurnMs}
```

`index.js` also exports `splitSentences()` and `stripWake()`.

## Behaviour worth knowing

- **Path for a spoken turn.** `POST /v1/utterance` returns text only (HTTP has no
  socket to stream pcm on), so the client synthesises the reply per sentence with
  2-deep prefetch. Typed turns keep the socket path, where the server streams pcm.
- **Wake word is "Hey Jarvis".** There is no bare-"Jarvis" model; a bare name
  scores 0.000. Push-to-talk covers that habit.
- **Auto-capture off in wake mode.** With the wake word armed, the VAD does not
  start a clip — otherwise a quiet room streams to paid STT all day.
- **Barge-in is local and immediate.** Three loud blocks (after a 220 ms grace,
  with AEC on) stop the speaker, send `cmd idle` so the server stops synthesising,
  and start capturing the words that interrupted — they are the next request.
- **First audio** is measured from the first sentence request to the first frame
  handed to the speaker, including network.
- **`onLevel` is microphone level**, and only that. In the app the baseline's
  `setAudioLevel()` means "the assistant is speaking" — it flips the core to
  SPEAKING — so `main.js` forwards this only while `speaker.playing`, where the
  number is barge-in feedback rather than input. Do not wire mic level straight
  into `setAudioLevel`, or the core claims to speak while it listens.
- **One microphone session.** `src/audio.js` keeps only the PCM `Speaker`; nothing
  else in the app may call `getUserMedia`, and a page load opens no device at all
  (guarded by `qa/test_app_integration.py::test_loading_the_app_never_opens_the_microphone`).

## Tests

`qa/test_voice_loop.py` (6, with a fake microphone playing real speech),
`qa/test_wakeword.py` (5, fixed clips in, decisions out),
`qa/live_voice_probe.py` (the same loop against the deployed service).
