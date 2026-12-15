# Voice pipeline

This is the part I spent the most time on. Most of the effort went into making it *feel* responsive, which mostly comes down to getting the first audio out quickly.

## Listening (client)

- **Wake word**: openWakeWord's melspectrogram + embedding models, run in the browser with ONNX Runtime Web (WASM). The pretrained "hey jarvis" model plus a small classifier head I trained myself (`ui/vendor/wakeword/jarvis-head.json`). It runs fully offline.
- **Push-to-talk**: a global hotkey from the Rust shell (`hotkey://ptt-down` / `ptt-up`).
- A short chime plays when listening starts. The mic ignores input until the chime and a 120 ms tail are over, so Jarvis doesn't hear itself.

## Speech to text (server)

`JARVIS_STT_BACKEND=auto` uses **faster-whisper** on the server when a model is installed in `JARVIS_WHISPER_DIR`, and otherwise a cloud Whisper model through OpenRouter. There's also an optional loopback voice sidecar (`voice_sidecar.py`, port 8790) that runs the same engines next to the desktop app.

## Thinking

See the turn loop in [architecture.md](architecture.md). The model streams tokens, and the server cuts the stream into sentences as they complete.

## Text to speech

- `cloud`: Kokoro (`hexgrad/kokoro-82m`) through OpenRouter.
- `local`: **Piper** (`en_GB-alan-medium`, real-time factor around 0.17 on a 4-core VPS) or Kokoro ONNX (better voice, but about 10x the CPU).

Each sentence is synthesised on its own and streamed as `pcm_s16le`, so the first sentence plays while the rest is still being generated. `natural_speech.py` adds the pauses: 100 ms at a full stop and 50 ms at a comma, plus a small speed variation per sentence so it doesn't sound like a phone menu.

## Captions

`word_timing.py` gives every spoken word a start time (from the TTS timestamps when the engine provides them, otherwise estimated). The client's `teleprompter.js` reveals the caption word by word against the audio clock, so the text never runs ahead of the voice.

## Barge-in

Talking over Jarvis stops playback and cancels the remaining sentences of that turn.
