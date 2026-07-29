# Voice Answer — Code Guide

A section-by-section walkthrough of the whole codebase: what each part does,
**why it exists**, and **what it calls**. Read this alongside the `ARCHITECTURE`
docstring at the top of `voice_answer_bg.pyw`. Every class and function in the
source also has its own docstring — this guide is the map that ties them
together.

---

## 1. What the app is

**Voice Answer** captures a *question* — spoken (system audio), typed, live and
continuous, or from a screenshot — and answers it with an LLM (local Ollama
offline, or an OpenAI-compatible cloud API online). The answer streams to two
UIs at once: a small always-on-top **PC window** (Tkinter) and a **phone/browser
page** served over your LAN.

Single file, single process: `voice_answer_bg.pyw` (run with `pythonw`, no
console). Everything below lives in that file unless noted.

---

## 2. The big picture (data flow)

```
             ┌─────────── INPUT (a question) ───────────┐
  voice ───► WASAPI loopback ─► faster-whisper ─┐
  live  ───► WASAPI + Silero VAD ─► whisper ────┤
  typed ───► phone /ask or PC keyboard ─────────┼─► compose() ─► ask_llm()
  screen───► mss capture ─► RapidOCR ───────────┘        │           │
                                                          │           ▼
                                          topic + mode + follow-up   Ollama (offline)
                                          scaffolding into a prompt  or cloud API (online)
                                                                      │ (streamed)
                                                                      ▼
                                       STATE.update(answer=...) ◄─ on_delta(partial)
                                                │
                        ┌───────────────────────┴───────────────────────┐
                        ▼                                                ▼
              PC window (_refresh, 4x/s)                   phone page (poll, ~2x/s)
```

**One idea to hold onto:** there is a single shared object, `STATE`, that every
input writes to and both UIs read from. Nothing talks to a UI directly; it all
goes through `STATE`, which version-stamps every change so pollers cheaply
notice what changed.

---

## 3. Key objects

| Object | Type | Role |
|---|---|---|
| `CFG` | dict | Merged config (DEFAULT_CONFIG overlaid by `config.json`) |
| `STATE` | `State` | The single shared source of truth, read by both UIs |
| `CONTROLLER` | `Controller` | Holds current settings + every entry-point action |
| `LIVE` | `LiveEngine` | Continuous listen → transcribe → answer loop |
| `KEYS` | `KeyControl` | Global hold-keys (Right Ctrl = voice, Caps Lock = text) |
| `MOUSE` | `MouseControl` | Low-level mouse hook (mute / screenshot) |
| `WEB_SERVER` | `ThreadingHTTPServer` | Serves the phone page + `/state` + actions |

---

## 4. Section-by-section walkthrough

The file is laid out top-to-bottom in dependency order. Each `# ---- section ----`
banner in the source matches a heading here.

### 4.1 Imports & logging
Standard-library imports first, then optional third-party ones (`pyaudio`,
`faster_whisper`, `numpy`, `mss`, `rapidocr`, `onnxruntime`) guarded so a missing
optional dep degrades a feature instead of crashing the app. A `RotatingFileHandler`
writes `voice_answer.log` (pythonw has no console, so all diagnostics go there).

### 4.2 Config
- **`DEFAULT_CONFIG`** — the full default settings dict *and* the template
  written to `config.json` on first run. Every tunable lives here.
- **`load_config()`** — reads `config.json`, overlays it onto `DEFAULT_CONFIG`
  key-by-key (a **shallow** merge: a top-level key in `config.json` *replaces*
  the default entirely), warns about unknown keys (likely typos), and creates
  the file on first run. Returns `CFG`.
- Below it, dozens of module globals are derived from `CFG` (e.g.
  `WHISPER_MODEL_SIZE`, `ANSWER_MODES`, `ANSWER_MODE_TOKENS`, `LIVE_*`,
  `LIVE_VAD`, `SYSTEM_PROMPT`). `VA_*` environment variables can override a few.
- **`_detect_monitor_count()`** — uses `mss` to count physical monitors for the
  screenshot picker (index 0 is the virtual union, so count = len − 1).

### 4.3 Audio capture — `AudioRecorder`
Records Windows system audio via the **WASAPI loopback** device (whatever is
playing), for push-to-talk voice mode.
- `__init__` / `_get_loopback_device()` — pick the loopback device matching the
  default speaker. Calls PyAudio.
- `start(attempts=3)` — open the stream and begin buffering; retries the
  intermittent WASAPI `-9999` error by recreating PyAudio. Sets a COM apartment
  first (WASAPI requirement).
- `_callback()` — PortAudio audio-thread callback; appends PCM while recording.
- `stop()` — stop, measure peak/duration, then `downmix_for_whisper()` +
  `normalize_pcm()` and write a WAV; returns the path.
- `close()` — release stream + PyAudio on shutdown.

### 4.4 Audio helpers (module functions)
- **`find_loopback_device(pa)`** — same loopback lookup, used by live mode.
- **`downmix_for_whisper(raw, ch, rate)`** — stereo→mono and any rate→16 kHz
  (what Whisper wants). Pure numpy.
- **`normalize_pcm(raw)`** — boost quiet clips toward a target peak so soft
  speech transcribes better; leaves silence and already-loud audio alone.

### 4.5 Transcription — `Transcriber`
Wraps a **faster-whisper** model (CPU, int8). One instance, reused by voice and
live modes.
- `__init__` — load the model (slow; done once at startup).
- `warmup()` — one throwaway decode on silence so the *first real* question
  isn't slow (lazy init cost paid at startup).
- `transcribe(wav, beam_size, vocab)` — decode with a topic-biased
  `initial_prompt`, hallucination thresholds, then `merge_segments()` +
  `apply_corrections()`. Returns clean text.

### 4.6 Transcript cleanup (module functions)
- **`clean_transcript(text)`** — trim/collapse whitespace, drop known
  hallucinations ("Thanks for watching!", etc.).
- **`merge_segments(segments)`** — join Whisper segments, dropping
  low-confidence/no-speech ones and collapsing repetition loops.
- **`apply_corrections(text)`** — whole-word fix of common mishearings from the
  `corrections` map (e.g. "sequel"→"SQL", "get hub"→"GitHub").

### 4.7 Screenshot OCR (module functions)
- **`grab_screen(monitor)`** — capture a monitor as an RGB array via `mss`.
- **`ocr_image(arr)`** — extract text, preferring offline **RapidOCR**
  (onnxruntime), falling back to Tesseract. Used by "Screenshot → Ask".

### 4.8 The LLM clients — `ask_llm` / `_ask_ollama` / `_ask_online`
The heart of answering.
- **`ask_llm(text, style, engine, history, on_delta, usage, max_tokens)`** —
  builds the `messages` list (system prompt + `style` + follow-up `history` +
  the question), resolves the token cap, optionally logs the request (audit;
  never the key), then dispatches to the offline or online client. Streams via
  `on_delta(partial_text)`.
- **`_ask_ollama(...)`** — POST to local Ollama (`/api/chat`), parse the NDJSON
  stream, fill `usage` from the final chunk. Uses the shared keep-alive `HTTP`
  session.
- **`_ask_online(...)`** — POST to an OpenAI-compatible endpoint, parse the SSE
  `data:` stream. **Reasoning-model aware:** it tracks `reasoning_content` and
  `finish_reason`; if no answer text arrives (the token budget was spent
  "thinking"), it returns a helpful message instead of a raw dump. Returns HTTP
  errors as strings so they show in the UI.
- **`warm_up_llm()`** — ping Ollama with an empty prompt at startup so the model
  is resident (offline engine only).
- **`check_connections()`** — the "Check" button: probe Ollama's `/api/tags` and
  the online `/models` and report OK / not-pulled / key-rejected.

### 4.9 Small helpers
- **`level_word(peak)`** — audio peak → "SILENT/quiet/good" label.
- **`fmt_elapsed(secs)`** — seconds → "2.3s" / "1m 15s".
- **`timing_phrase(prep, label, answer)`** — builds the response-time line under
  each answer, e.g. `"heard in 1.2s · answered in 2.3s"`.

### 4.10 Shared state — `State`
The single source of truth. Thread-safe (one lock), `version`-stamped.
- `update(**kwargs)` — the *only* mutation path: set fields, bump `version`.
- `snapshot()` — an immutable dict copy; what `/state` returns and the PC window
  reads. Topics are already role-filtered.
- `add_history` / `clear_history` / `_load_history` / `_save_history` — the
  persisted Q&A history (survives restarts via `history.json`).

### 4.11 The brain — `Controller`
Holds current settings (role, topic, answer mode, engine, monitor, mute) and the
follow-up `context`. `busy` (under `_lock`) serialises answers so a manual action
and a live utterance never overlap. Grouped methods:
- **Setters** — `set_role`, `set_topic`, `set_answer_mode`, `set_engine`,
  `set_screenshot_monitor`, `set_muted`/`toggle_muted`, `set_mouse_control`.
  Each updates state and mirrors to `STATE`.
- **Prompt building** — `compose(text, source)` scaffolds the topic context +
  source label + answer-mode instruction around the raw question; `style()` and
  `mode_max_tokens()` supply the per-mode instruction and token cap;
  `vocab_hint()` supplies the topic-aware Whisper vocabulary; `recent_context()`
  / `remember()` manage the follow-up thread.
- **Actions** (each is an entry point the UIs/hooks call):
  `start_voice`/`stop_voice` → `_process_voice()` → `_answer()`;
  `answer_text(text, fresh)` (typed / phone `/ask`; `fresh` drops context);
  `answer_screenshot()` (OCR → `_answer`); `elaborate(kind)` and `reask()`
  (re-run the last question). `_action_start`/`_action_end` preserve live mode
  across a manual action.
- **`_answer(text, capture_label, source, extra, prep_secs, prep_label)`** — the
  shared final step for *every* input: `compose()` → `ask_llm()` (streaming into
  `STATE`) → `remember()` + `add_history()`, and builds the capture + timing
  lines. **Everything funnels through here.**

### 4.12 Voice activity — `VadGate`
Silero VAD (ONNX via onnxruntime, **no torch**) that decides "is this frame
speech?" for live mode, replacing a raw loudness threshold.
- `__init__` — load `silero_vad.onnx`; on any failure stay disabled (`ok=False`)
  so callers fall back to loudness. Never raises.
- `speech_prob(pcm, ch, rate)` — resample to 16 kHz mono (`_to_mono16k`), feed
  Silero its 512-sample chunks **with the required 64-sample context prepended**
  (input = 576; without this the model returns ~0 for *everything*), thread the
  recurrent state, return a speech probability (or `None` if disabled).
- `reset()` — clear state + buffers between utterances.

### 4.13 Continuous mode — `LiveEngine`
Owns the audio stream for a whole live session and answers each utterance.
- `start()` — build the `VadGate`, spawn `_run()` (the worker), wait for the
  stream to open.
- `_run()` — **must** init COM before opening the WASAPI stream (it may be
  started from the phone's HTTP thread, which has no COM); then loop pulling
  utterances off `_q` and calling `_process()`.
- `_cb()` — the audio-thread callback: for each frame, ask `VadGate` whether it's
  speech (fallback: loudness), track silence/duration, and `_flush()` a finished
  utterance. Muting acts as an immediate end-of-utterance.
- `_flush()` — push the finished utterance onto `_q` (depth 1 — a newer question
  drops the older queued one) and reset the VAD state.
- `_process()` / `_process_locked()` — transcribe the utterance and answer it
  (streaming into `STATE`), applying topic/mode/engine/context and the timing
  split.
- `_maybe_reconnect()` — recover when the output device changes or the stream
  stalls (survives switching speakers/headsets).
- `stop()` — signal the worker to end (it closes the stream on its own thread).

### 4.14 Hold-keys — `KeyControl`
Global keyboard hooks (needs the `keyboard` package).
- `install()` — register press/release on the voice key (Right Ctrl) and text
  key (Caps Lock).
- Voice: `_voice_press`/`_voice_fired`/`_voice_release` — a *hold* (not a tap)
  past `HOLD_SECONDS` starts recording; release stops+sends.
- Text: `_text_press`/`_text_fired`/`_text_release` → `_enter_text_mode()` which
  captures keystrokes into a buffer (suppressed from other apps), Enter×2 sends
  via `_finish_text()` → `answer_text()`, Esc cancels.
- `start_text_mode`/`stop_text_mode` — the same from the PC button. `cleanup()`
  removes the hook on exit.

### 4.15 Mouse hook — `MouseControl`
A low-level `WH_MOUSE_LL` hook (ctypes, Windows-only) that binds two mouse
buttons to mute/unmute and **blocks** their normal action while enabled.
- `enable()`/`disable()` — install/remove the hook on its own thread (with a
  Windows message loop, required to keep the hook alive).
- `_proc()` — the hook callback: for the mapped mute button, drive
  `_mute_press`/`_mute_release`; short press = mute (or single/double-click
  actions via `_click`/`_mute_fire`), **hold** = Screenshot→Ask
  (`_long_fire` → `answer_screenshot`). Returns 1 to swallow the button.
- `_btn()` — decode a Windows message + mouseData into `(button, is_down)`.

### 4.16 Web server — `Handler` + `PHONE_HTML`
`PHONE_HTML` is the entire phone/browser UI (HTML/CSS/JS) baked into the process
as one string — **that's why UI changes need an app restart, not just a browser
refresh.** The JS polls `/state` ~2×/s and repaints; buttons POST to action
endpoints.
- `Handler.do_GET` — `/` serves `PHONE_HTML`; `/state` returns `STATE.snapshot()`.
- `Handler.do_POST` — dispatch to `CONTROLLER` actions: `/ask` (typed question;
  `?fresh=1` = standalone), `/role` `/topic` `/mode` `/engine` `/monitor`
  (setters), `/live` `/mute` `/reask` `/elaborate` `/screenshot` `/check`
  `/clear`. Heavy actions run in a daemon thread so the request returns fast.
- `get_lan_ip()` / `start_web_server()` — find the LAN IP, bind a port (trying a
  few if busy), serve in a background thread, write `PHONE_URL.txt`.

### 4.17 PC window — `ControlWindow`
The always-on-top Tk window (built in `__init__` from `_btn`/`_opt_row` helpers).
Its click handlers (`_kb_clicked`, `_shot_clicked`, `_toggle_mouse`,
`_check_clicked`, `restart`, …) call the same `CONTROLLER`/`KEYS`/`MOUSE`
entry points the phone does. `_refresh()` polls `STATE` ~4×/s and repaints every
label, colour, and dropdown so the PC window always mirrors whatever the phone or
hooks did. `run()` enters the Tk main loop on the main thread (where Tk and
WASAPI want to live).

### 4.18 Entry point — `load_models` + `main`
- `load_models(window)` — startup worker thread: build `AudioRecorder`, load
  `Transcriber`, `warmup()`, then `window.enable()` (flip `CONTROLLER.ready`).
- `main()` — start the web server, build the PC window, kick off model loading,
  register hotkeys + hold-keys (+ mouse control if configured), run the Tk loop,
  and tear everything down on exit.

---

## 5. Threading model

| Thread | What runs there | Why |
|---|---|---|
| **Main** | Tk event loop (`ControlWindow`) | Tk + WASAPI want the main thread |
| **Web** | `ThreadingHTTPServer` | Serve `/state` + actions without blocking |
| **Per-action** | `answer_text`/`screenshot`/`reask`/`elaborate` | Keep the web request fast |
| **Live worker** | `LiveEngine._run` | Owns the audio stream + its COM apartment |
| **Audio callback** | `_cb` / `_callback` | PortAudio's thread; must be fast |
| **Hook thread** | `MouseControl._run` | A low-level hook needs its own message loop |
| **Timers** | hold-key / click / long-press timers | Distinguish tap vs hold, single vs double |

Mutual exclusion: `Controller.busy` (under `Controller._lock`) guarantees only
one answer runs at a time. `State._lock` guards every field read/write.

---

## 6. Where to make common changes

| You want to… | Change |
|---|---|
| Add/edit a **topic** or **role** | `topics` / `roles` in `DEFAULT_CONFIG` *and* `config.json` |
| Add an **answer mode** | `answer_modes` (+ optional `answer_mode_tokens`) in both |
| Tune **live segmentation** | `live_silence_ms`, `live_vad`, `live_vad_threshold` |
| Change the **model** | `whisper_model`, `online_model`, `ollama_model` |
| Edit the **phone UI** | `PHONE_HTML` (then **restart** the app) |
| Add a **phone action** | a JS `fetch()` + a branch in `Handler.do_POST` + a `Controller` method |

> **Config is a shallow merge.** `config.json`'s `topics`/`roles`/`topic_vocab`
> *replace* the defaults wholesale, so add new entries to **both** `DEFAULT_CONFIG`
> (committed) and `config.json` (your active, git-ignored copy).

---

## 7. Tests

`test_voice_answer.py` (146 tests). Run: `python test_voice_answer.py`.
Covers pure logic (downmix, cleanup, prompt building, timing, config), the
streaming LLM clients against fake local HTTP servers, the VAD gate, the phone
endpoints, and the answer pipeline end-to-end. Gated extras: a real Whisper
decode (`VA_TEST_WHISPER=1`) and a real Ollama round-trip (auto-skips if not
running). `config.json` holds the API key and is **git-ignored** — never commit
it.
