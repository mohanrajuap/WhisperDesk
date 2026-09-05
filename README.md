# Voice Answer — system audio → local & cloud LLMs

> **New here? Read [GETTING_STARTED.md](GETTING_STARTED.md)** for a clean,
> step-by-step install-and-use guide. This README is the full reference.

**Voice Answer** is a small Windows app. Press one key (from any app —
Teams, Zoom, a browser) to start recording whatever your PC is playing, press
it again to stop. The app transcribes the audio with a local Whisper model or
a cloud STT provider, then sends the text to a local Ollama model or a cloud
LLM and shows the answer in a window. Everything can run fully offline.

```
[System audio: Teams/any app]  ->  WASAPI loopback capture
     ->  faster-whisper (speech → text, on CPU)
        or  ElevenLabs Scribe / Deepgram / Fish Audio / OpenAI-compatible
     ->  Ollama local LLM  or  DeepSeek/Kimi/Gemini (cloud)
        ->  Answer shown on screen
```

## Recommended models (CPU-only, modest laptop)

**Speech-to-text — faster-whisper `base` (int8).**
Runs on CPU with no GPU. Because transcription happens *after* you stop
recording (not live), `base` gives a good accuracy/speed balance. Use `tiny`
if it feels slow, or `small` for better accuracy if you can wait a bit longer.
Set with the `VA_WHISPER_MODEL` environment variable.

**LLM — Llama 3.2 3B (`llama3.2:3b`, Q4) via Ollama.**
One of the best small models that runs comfortably on CPU with ~8 GB RAM.
Good alternatives, in rough order of capability vs. weight:

| Model | Ollama name | Notes |
|-------|-------------|-------|
| Llama 3.2 3B | `llama3.2:3b` | Solid default, ~8 GB RAM |
| Qwen 2.5 3B | `qwen2.5:3b` | Strong reasoning/multilingual |
| Phi-4-mini (3.8B) | `phi4-mini` | Good on tight 8 GB machines |
| Gemma 3 4B | `gemma3:4b` | Well-rounded |
| Llama 3.2 1B | `llama3.2:1b` | Fastest / lowest RAM, weaker |

Set with `VA_OLLAMA_MODEL`.

## Setup (one time)

1. **Install Python 3.10+** (from python.org). During install, check
   "Add Python to PATH".

2. **Install Ollama** (the local LLM runtime) from https://ollama.com/download,
   then pull a model in a terminal:
   ```
   ollama pull llama3.2:3b
   ```
   Ollama runs automatically in the background and serves a local API at
   `http://localhost:11434`.

3. **Install the Python packages.** In the folder with these files:
   ```
   pip install -r requirements.txt
   ```
   `PyAudioWPatch` provides the Windows WASAPI loopback capture; `faster-whisper`
   is the speech-to-text; `keyboard` enables the global hotkey.

## Run it

```
pythonw voice_answer_bg.pyw
```

Or use one of the launcher batch files (see *Launch modes* below).

- Wait for the button to turn green ("Start Recording") — the Whisper model
  loads on first launch (and downloads once, ~150 MB for `base`).
- **Press `Ctrl+Alt+R` from anywhere** (or click the button) to start recording
  your system audio.
- Press it again to stop. The transcript and the LLM's answer appear in the
  window.

The window stays on top so you can see it over Teams/Zoom.

## PC control + phone display (`voice_answer_bg.pyw`)

`voice_answer_bg.pyw` puts the **recording control on the PC** and shows the
**answer on your phone**. On the PC you get a small always-on-top Record/Stop
button *and* a global hotkey; the transcript and answer appear only on the phone
(the phone page has no controls — it's display-only). Four launch modes:
normal, hidden, GUI, and premium. The PC window is invisible to Teams/Zoom
screen-share capture.

### Launch modes

`voice_answer_bg.pyw` has four launch modes, selectable via command-line
arguments or the batch files:

| Mode | How to launch | What runs |
|------|---------------|-----------|
| **Normal** | `pythonw voice_answer_bg.pyw` or `Start Voice Answer.bat` | `ControlWindow` (PC controls, always-on-top) **+** `PhoneGuiWindow` (background sync, hidden from capture) |
| **GUI** | `Start Voice Answer (GUI).bat` or `--gui` | `PhoneGuiWindow` only — the phone-like GUI on the PC, hidden from capture |
| **Hidden** | `Start Voice Answer (hidden).bat` or `Start Voice Answer (stealth).bat` or `--hidden` | `ControlWindow` only, hidden (withdraw); drive from phone + hotkeys |
| **Premium** | `Start Voice Answer (premium).bat` or `--premium` | `PremiumWindow` (world-class desktop UI) with optional hidden start |
| **Stealth exe** | `Start Voice Answer (stealth hidden).bat` | `dist/RuntimeBroker.exe --hidden` (PyInstaller one-file, no console) |

The three stealth/hidden launchers are:
- **`Start Voice Answer (stealth).bat`** → `pythonw voice_answer_bg.pyw --hidden`
- **`Start Voice Answer (hidden).bat`** → `pythonw voice_answer_bg.pyw --hidden`
- **`Start Voice Answer (stealth hidden).bat`** → `dist/RuntimeBroker.exe --hidden`

Or double-click **`make_shortcut.vbs`** once to put a **"Voice Answer"**
icon on your Desktop. Set `"start_hidden": true` in `config.json` to make
every launch hidden.

When hidden, press **`Ctrl+Alt+W`** any time to show the window again (also
configurable as `hotkey_show`). The phone URL is still written to
`PHONE_URL.txt`.

**Hidden-from-capture GUI** — the `PhoneGuiWindow` uses
`SetWindowDisplayAffinity` with `WDA_EXCLUDEFROMCAPTURE` so it is **invisible
to Teams/Zoom screen-share capture** (DXGI Desktop Duplication). It shows
normally on your desktop but vanishes from any app sharing your screen. The
real top-level OS HWND is used (via `GetAncestor`) so the protection applies
reliably even through Tk's embedded handle.

**Premium mode** (`--premium`) offers a world-class desktop GUI with the same
recording, transcription, and answer functionality. It can also start hidden.

**On the PC control window you also get:**
- **Check connections** — tests both engines at once and shows the result:
  whether Ollama is running and the model is pulled (offline), and whether the
  online provider is reachable and the key is accepted. Also available on
  the phone via the **Check connections** button, and it never spends tokens.
- **Restart** — relaunches the app cleanly in a fresh process (handy after
  changing `config.json`, or to clear an intermittent audio-device glitch)
  without you having to find and kill it first.
- **Mute** — mutes the audio sent to the model. While muted, voice recording
  is blocked and live mode stops feeding the model (a red **MUTED** badge
  shows on the phone). Click again to unmute. Available on the PC and phone.
  In **live mode**, muting also flushes the question you just captured: unmute
  to let a question play, then mute, and that question is answered even if you
  mute immediately (no need to wait for the usual 1s silence gap).

### Mouse mute control

Tick **"Mouse mute"** on the PC window (or `"mouse_control": true` in
`config.json`) to control mute/unmute with mouse buttons:

Two ways to use it, set in `config.json`:

- **Single-button mode** (`"mouse_single_button": true`) — one button does both:
  a **single click mutes**, a **double-click unmutes** (using
  `mouse_mute_button`). Tune the double-click window with
  `mouse_double_click_ms` (default 450). Note: a single click mutes after that
  window elapses (so it can tell a single click from a double).
- **Two-button mode** (`"mouse_single_button": false`) — one button **mutes**,
  another **unmutes**:
  ```json
  "mouse_control": true,
  "mouse_mute_button": "x",
  "mouse_unmute_button": "x2",
  "mouse_single_button": false
  ```
  Button names: `left`, `right`, `middle`, `x` (side-back), `x2` (side-forward).
  The side buttons (`x`/`x2`) are best — their normal back/forward action
  rarely matters.
- When the toggle is **on**, those buttons drive mute/unmute **and their normal
  action is blocked** (a low-level Windows hook swallows them), so pressing the
  side button won't also trigger browser back/forward. When the toggle is
  **off**, the hook is removed and the buttons behave completely normally.
- **Hold the mute button** (default 700 ms, `mouse_longpress_ms`) to trigger
  **Screenshot -> Ask** instead of muting — capture the screen, OCR it, and send
  it to the model without touching the keyboard. A short press still mutes as
  usual; set `mouse_longpress_ms` to `0` to disable the shortcut.
- To also block the buttons inside an app that's running **as administrator**,
  start Voice Answer as administrator too (Windows UIPI).
- Use `map_mouse.py` to assign buttons interactively: `python map_mouse.py`,
  press the button for mute then the one for unmute, and it writes them into
  `config.json`.

On startup it creates **`PHONE_URL.txt`** next to the script with an address
like `http://192.168.1.23:8600`. Open that on your phone's browser (same Wi-Fi
as the PC) and leave the page open — it updates automatically.

**Use it — two input modes, both controlled on the PC:**

- **Voice:** hold **Right Ctrl** for 2 seconds → it starts recording your system
  audio (badge/mode shows VOICE). Release Right Ctrl → it transcribes and sends
  to the LLM. (You can also click **Start/Stop** on the PC window or press
  `Ctrl+Alt+R`.)
- **Text:** two ways to start — hold **Caps Lock** 2 seconds, **or click the
  "Start Keyboard" button** on the PC window. Then type your question; your
  keystrokes are captured by this app only (blocked from other apps and not shown
  anywhere on the PC). To send, **click "Stop & Send"** (or press **Enter twice**).
  Press **Esc** to cancel.
- The current **mode** (IDLE / VOICE / TEXT / PROCESSING) is shown on the PC
  window and on the phone. The transcript/typed text and the answer appear on the
  phone.
- **Double-tap Right Ctrl** (two quick presses) focuses the **Ask** text bar
  on the PC window, so you can type a question with the keyboard when clicking
  the bar is awkward — type, then press **Enter** to send.
- `Ctrl+Alt+Q` — quit (or close the window / end the `pythonw` task).

> The laptop **FN key cannot be used** — it's handled inside the keyboard
> hardware and never reaches Windows, so no software can detect it. That's why
> text mode uses Caps Lock.
>
> If, in text mode, your typing still leaks into other apps, run the app **as
> administrator** (blocking keystrokes globally needs elevated rights).

### Settings: `config.json`

All settings live in **`config.json`** next to the app (created automatically on
first run). Edit it and **restart** the app to apply. The hold time defaults to a
quick **0.8 seconds** — lower it for faster triggering, raise it if it fires by
accident.

```json
{
  "voice_key": "right ctrl",
  "text_key": "caps lock",
  "hold_seconds": 0.8,
  "enters_to_send": 2,
  "whisper_model": "base",
  "ollama_model": "llama3.2:3b",
  "ollama_url": "http://localhost:11434/api/chat",
  "web_port": 8600,
  "hotkey_toggle": "ctrl+alt+r",
  "hotkey_quit": "ctrl+alt+q"
}
```

- `hold_seconds` — how long to hold Right Ctrl / Caps Lock before it activates
  (e.g. `0.5` for very fast, `1.5` for safer).
- `enters_to_send` — how many Enter presses end typing in text mode.
- `voice_key` / `text_key` — any key name the `keyboard` library understands
  (e.g. `right ctrl`, `right shift`, `scroll lock`, `pause`).
- `whisper_model` — `tiny` (fastest) / `base` / `small` (most accurate). For
  English use the English-only variants for a real accuracy bump at the same
  speed: **`base.en`** or **`small.en`** (recommended). They download on first
  use.
- `whisper_beam_size` — decoding beam width for voice/text transcription
  (default `5`). Higher = more accurate, a little slower (fine post-recording).
- `live_beam_size` — beam for live mode (default `1`, kept fast for short
  utterances).
- `whisper_vad` — drop non-speech with Silero VAD (default `false`; can clip
  very short questions if enabled).
- `audio_normalize` — boost quiet captures toward a target volume before
  transcription (default `true`); helps when system audio is low.
- `corrections` — a `{"misheard": "correct"}` map applied to the transcript to
  fix Whisper's common tech mis-hearings (e.g. `sequel` → `SQL`, `get hub` →
  `GitHub`, `cube control` → `kubectl`). Whole-word, case-insensitive. Add your
  own domain terms.
- `topic_vocab` — extra Whisper vocabulary added **only when the matching topic
  is selected**, so domain words in that area transcribe better (e.g. picking
  **SQL** primes it for `SELECT`, `LEFT JOIN`, `HAVING`; **Kubernetes** for
  `kubectl`, `pod`, `ingress`). A `{"Topic": "comma, terms"}` map — extend it
  for your own topics.

**Ask from the phone.** There's a text box at the top of the answer area — type
a question or follow-up and hit **Ask** (or Enter). It runs through the same
topic/mode/engine pipeline, so you can drive the whole app from your phone
without touching the PC.

**Follow-up chat.** Questions are threaded: the last few exchanges
(`context_turns`, default 3) are sent along, so "and what about a tuple?" is
understood in context. Use **Clear** to start a fresh conversation. (More turns
= better memory but more tokens per question.)

The **Answer** on the phone also has follow-up buttons — **Example**, **Explain
more**, and **Simpler** — that re-ask the last question for a worked example, a
fuller explanation, or a beginner-friendly version.

**Audit what's sent.** Set `"log_requests": true` in `config.json` to log every
outgoing LLM request (endpoint, model, params, and the full messages) to
`voice_answer.log`. The API key lives in the HTTP header and is **never** logged.

More phone niceties:
- **Scrollable answer** — the answer uses a scrollable `tk.Text` widget
  instead of a fixed label. Mouse wheel scrolls through long answers. During
  streaming, your scroll position is preserved so mid-stream scrolling is not
  reset. When the answer finishes, it scrolls to the top so you see the
  beginning. Precision trackpad/wheel deltas are accumulated so slow scrolls
  still work.
- **Code blocks** — commands, code, and SQL render in a monospace card with
  their own **Copy** button; explanation stays as normal prose.
- **A− / A+** buttons resize the answer text (remembered on that device).
- **History persists** across restarts (saved to `history.json`, git-ignored).
- The capture line shows the **token count** for each answer (both engines), so
  you can see your usage.
- **Minimize PC / Restore PC** — one button on the phone page hides the PC's
  GUI window (the always-on-top mirror, which has no natural minimize button);
  the same button then reads **Restore PC** and brings it back. The window
  keeps its hidden-from-screen-share protection while minimized.
- **Kill app** — stops Voice Answer on the PC straight from the phone. It asks
  for a passcode first (`kill_passcode` in `config.json`, default `1234`), so
  a stray tap can't kill it.

The log rotates automatically, and a typo'd key in `config.json` is now logged
as a warning (previously it was silently ignored).

The log file (`voice_answer.log`) now rotates automatically (1 MB × 3), so it
never grows without bound.
- `ollama_keep_alive` — how long Ollama keeps the model loaded in RAM after an
  answer (`30m`, `2h`, `-1` = forever). Removes the model-reload stall after
  the app has been idle.
- `max_answer_tokens` — hard cap on answer length; `0` = unlimited. Shorter
  caps mean faster answers (pairs well with Interview mode).
- `llm_temperature` — sampling temperature for both engines. Low (`0.3`,
  the default) keeps answers factual and consistent; raise toward `0.8` for
  more creative phrasing.
- `llm_stall_secs` — online-API stall watchdog (default `30`). If a provider
  sends no data for this long (queued/congested API), the app abandons the
  stream with a clear "stopped responding" message instead of hanging in
  "processing" for minutes. Race mode builds on it: losers stay streaming as
  hot standby for ~12s after the first token (a winner that dies right after
  starting is replaced automatically), and once a winner finishes the
  remaining losers are force-aborted — a dead provider can never delay the
  answer, the race returns the moment a winner is decided.
- `whisper_language` — force the transcript language (e.g. `en`); `""` = auto-
  detect (slower, can guess wrong). Note: cloud STT engines treat this as a
  loose hint — Hinglish speech can still come back in Devanagari script.
- `stt_always_english` — when `true` (default), any transcript that arrives in
  a non-Latin script (e.g. Devanagari from Hinglish speech) is converted to
  natural English with one small online call before it reaches the screen or
  the LLM. Pure-English speech never triggers it, and any failure keeps the
  original text.
- `whisper_vocab` — comma-separated technical terms given to Whisper as a
  vocabulary hint so commands like `grep` / `chmod` / `kubectl` and SQL terms
  transcribe correctly. Add your own domain words.
- `context_turns` — how many previous Q&A pairs are sent back to the LLM so
  follow-ups like "explain that more" work; `0` disables.
- `history_max` — how many past answers the phone page keeps in its History
  list.

### Topics (helps with cut-off questions)

Pick a **Topic** on the PC dropdown or the phone dropdown, and the app
automatically adds that context before your question — e.g. choosing **Unix
commands** sends "This is a question about Unix/Linux shell commands…" ahead of
whatever you asked. This keeps answers on-domain and greatly helps when a spoken
question gets half-captured because recording started late. The selection stays
in sync between PC and phone.

Add or edit topics in `config.json` under `"topics"` — each entry is
`"Topic name": "context sentence added before the question"`. Set `"default_topic"`
to whichever should be selected at startup. An empty context (`""`, like
"General") adds nothing.

**Picked the wrong topic?** After an answer, change the **Topic** on the phone
and tap **"Re-ask last question with this topic"** — it resends your most recent
question to the model with the new topic (and current mode/engine), so you don't
have to record or type it again.

**Built-in programming-language topics:** Python, Java, JavaScript, TypeScript,
C, C++, C#, Go, Rust, Ruby, PHP, Swift, Kotlin, HTML/CSS, React, Docker/DevOps,
and Git — plus the original Unix / SQL / Shell / Programming topics. Picking one
tells the model to answer in that language's idioms, and the matching keywords
are also in `whisper_vocab` so the language names transcribe correctly.

**DevOps / support topics:** Kubernetes, CI/CD, Terraform, Ansible, Jenkins,
AWS, Azure, Linux admin, SWIFT and MT messages (SWIFT financial messaging) — in
addition to Docker/DevOps and SQL/Unix/Shell.

**Testing topics:** Selenium, TestNG, Maven, Cucumber — for test-automation questions.

### Speech-to-Text providers (local Whisper or cloud STT APIs)

The **STT** dropdown (PC window + phone) picks the transcription engine.
**Local Whisper (offline)** is the existing faster-whisper implementation —
unchanged, private, always available. Cloud providers send the *same
recording* to a hosted model; useful to compare recognition quality on
identical audio (the transcript, not the answer, is what changes).

A cloud provider appears in the dropdown **only after its api_key is set**
in `config.json` (restart once after editing):

```json
"stt_provider": "local",
"stt_providers": {
  "openai":      {"base_url": "https://api.groq.com/openai/v1",
                  "model": "whisper-large-v3-turbo", "api_key": "..."},
  "elevenlabs":  {"api_key": "...", "model": "scribe_v2", "diarize": false},
  "deepgram":    {"api_key": "...", "model": "nova-3"},
  "assemblyai":  {"api_key": "..."},
  "fishaudio":   {"api_key": "sk-fish-..."}
}
```

- **openai** is the generic **OpenAI-compatible** adapter — point `base_url`
  at OpenAI, Groq, Together, or a self-hosted `/v1/audio/transcriptions`
  server (any key value works for a keyless local server).
- **elevenlabs** (Scribe), **deepgram** (Nova-3), **assemblyai**, and
  **fishaudio** (ASR) are dedicated adapters using each API's native
  request/response format (they differ, so each has its own adapter).
- Every cloud adapter gets the app's `whisper_vocab`/topic vocabulary as the
  provider's keyterm/keyword/word-boost equivalent, applies the same
  tech-term corrections map to the result, and returns word timestamps and
  speaker labels when the API provides them.
- If transcription fails (bad key, network, rate limit), the message shows
  on the phone/PC and **the recording is kept** — its path is in the message,
  so you can retry with another provider (switch the STT dropdown and
  re-ask with Re-ask).

Everything else is untouched: audio recording, the answer pipeline, both
engines (Ollama/online), and the UI all work exactly the same with any STT
provider selected.

#### Live verification (2026-09) and the demo tools

The regression suite (see *Tests*) checks every adapter against a fake
server; this table is real API calls made from a Windows machine with the
same code paths the app uses. Keys live in `config.json` only (git-ignored —
never in the repo, logs, or the commands below).

| STT provider | Live result |
| --- | --- |
| **Local Whisper** (base, CPU) | Works offline — 0.15–0.30 s on a 2.5–10 s clip; transcripts matched the cloud engines word-for-word on clean audio |
| **ElevenLabs Scribe** | **Verified live** — US-English, Indian-English (en-IN) and Hinglish clips transcribed correctly; word timestamps + confidence returned; ~1–2 s per question |
| **Fish Audio** | **Verified live** (after credits were added to the account) — clean transcripts of real speech in ~1–2 s. Its silence/noise hallucination (the classic endless "no no no", seen on a muted 66 s clip) is now caught by the cloud junk guard |
| **OpenAI-compatible** (Groq etc.) | Not live-tested (no key configured); request format covered by fake-server tests |
| **Deepgram / AssemblyAI** | Not live-tested (no key configured); adapters covered by fake-server tests |

Answer-provider note from the same day: DeepSeek answers in 3–6 s when
healthy, and Gemini measured 1.5–2.4 s in the morning — but that evening
Google's `gemini-flash-lite-latest` became overloaded (HTTP 503 "high
demand", then 30 s silences). The stall watchdog + race failover kept
answers flowing from DeepSeek/Kimi the whole time, and the Gemini config
now points at `gemini-3.1-flash-lite` (the 2.5 family returns "no longer
available to new users" on this key), verified live at 5–10 s per answer.

Also verified end-to-end: Hinglish speech transcribed in mixed Devanagari
was converted to natural English by `stt_always_english` before display,
and the hallucination guard blocked a 150-word "no no no" transcript from
ever reaching the LLM.

Five small tools (in the repo root; run from the app folder) replay any
provider live before you commit to it:

- `python _live_stt_probe.py elevenlabs` — transcribe the sample clip
  `_test_speech16k.wav` (git-ignored) with any configured STT provider
  (`elevenlabs`, `deepgram`, `fishaudio`, ...) and print the full result:
  text, language, word timestamps, speakers.
- `python _interview_demo.py gemini` — full voice→text→answer chain: Windows
  TTS speaks an interview question, ElevenLabs Scribe transcribes it, and
  the named online provider (`DeepSeek`, `Gemini`, `Kimi`) answers through
  `Controller._answer` — exactly the production path.
- `python _accent_demo.py` — Indian-accent head-to-head: the Edge neural
  voice Neerja (en-IN) speaks the question; Scribe vs local Whisper on the
  same clip; Gemini answers. Needs `pip install edge-tts` (dev-only, not an
  app dependency).
- `python _e2e_test.py` — live end-to-end: TTS English *and* Hinglish
  clips → real ElevenLabs STT → always-English conversion → race-mode
  answer, timing every stage.
- `python _smoke_test.py` — full-app smoke: 16 live checks across config,
  both engines (Ollama + online), race, STT, the phone-server endpoint
  battery, state/history and whisper device switching.

The scripts read keys from `config.json` and never log or print them; demo
audio (`_test_speech*`, `_demo_out.txt`) is git-ignored. If a transcription
fails the app keeps the recording and names its path, so you can retry with
another provider. Because testing keys were pasted in chat, rotate them from
the provider dashboards when convenient.

### Roles

A **Role** dropdown groups the topics so the Topic list stays short and
relevant:

- **Developer** — the programming-language topics.
- **Support** — SQL, Unix, Shell scripting, SWIFT / MT messages, Docker/DevOps,
  Kubernetes, CI/CD, Terraform, Ansible, Jenkins, AWS, Azure, Linux admin, Git.
- **Testing** — Selenium, TestNG, Maven, Cucumber, SQL, General.

Pick a role (PC or phone, kept in sync) and the **Topic** dropdown rebuilds to
just that role's topics. Edit the groups in `config.json` under `"roles"` (each
is `"Role name": ["Topic", ...]`) and set `"default_role"`. Any topic name that
doesn't exist is ignored, so the lists are safe to edit.

### Mode (answer style)

A second dropdown, **Mode**, controls *how* the model answers — independent of
topic. Built in:

- **General** — normal answers.
- **Crisp Interview** — short and crisp: direct answer in 1–2 sentences, stop.
  No preamble, no restating the question, no extra points. For speaking aloud.
- **Normal Interview** — concise: direct answer first, then 2–3 short points.
  Keep it brief; avoid long explanations or big code dumps unless essential.
- **Study** — detailed and educational: explains the concept with an example so
  you can learn it well.

Selectable on both PC and phone, kept in sync. Edit them in `config.json` under
`"answer_modes"` (each is `"Name": "instruction added to the system prompt"`),
and set `"default_answer_mode"` for startup.

### Engine: Offline (Ollama) or Online (race of DeepSeek / Kimi / Gemini)

An **Engine** dropdown (PC + phone) switches where answers come from:

- **Offline (local)** — your local Ollama model. Fully private, no internet.
- **Online (race)** — sends the question to all configured online providers
  simultaneously and returns the first response. DeepSeek is the default; Kimi
  and Gemini are hot standbys. Faster/smarter, but the question leaves your
  machine and needs internet + API keys.

Configure providers in `config.json`:

```json
"engine": "online",
"online_provider": "DeepSeek",
"online_providers": {
  "DeepSeek": {
    "api_url": "https://api.deepseek.com/v1/chat/completions",
    "api_key": "...",
    "model": "deepseek-v4-flash"
  },
  "Kimi": {
    "api_url": "https://api.moonshot.ai/v1/chat/completions",
    "api_key": "...",
    "model": "kimi-k2.7-code-highspeed"
  },
  "Gemini": {
    "api_url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "api_key": "...",
    "model": "gemini-3.1-flash-lite"
  }
},
"race_providers": ["Gemini", "DeepSeek", "Kimi"]
```

The `race_providers` list controls which providers compete. A provider that
returns first is used; the others are cancelled after a short standby window.
If a provider fails or stalls, it's replaced by the next fastest responder.
Only the LLM step changes — speech is always transcribed locally (Whisper or
cloud STT). The format is OpenAI-compatible, so any provider with a
`/v1/chat/completions` endpoint works.

### Speed & streaming

- **Answers stream live** — text appears on the phone word-by-word as the
  model generates it (both offline and online engines), instead of waiting
  for the full reply.
- **Model stays warm** — on startup (and when switching the engine to
  Offline) the Ollama model is preloaded and kept in RAM per
  `ollama_keep_alive`, so the first question doesn't pay a load stall.
- **Faster transcription** — captured audio is downmixed to mono 16 kHz
  before Whisper (instead of stereo 48 kHz), and silent clips skip Whisper
  entirely.
- **History on the phone** — previous questions and answers stay in a
  scroll-back list below the current answer (`history_max` entries). A **Copy**
  button copies the current answer; **Clear** empties the history (and the
  follow-up context) from the phone.
- **Follow-ups work** — the last Q&A is sent along with your next question
  (`context_turns`), so "explain that more" refers to the previous answer.
- **Cleaner input for the LLM** — transcripts are scrubbed before being sent:
  Whisper's noise hallucinations ("Thanks for watching!", lone "you") are
  dropped, low-confidence segments invented from background noise are
  filtered, and repetition loops are collapsed. Cloud STT transcripts get the
  same protection: repetition hallucinations ("no no no...") and known junk
  phrases are dropped before they reach the screen, and non-Latin transcripts
  (Hinglish spoken → Devanagari) are converted to natural English
  (`stt_always_english`). The question is then sent with a labelled structure
  (`Topic context:` line + whether it was spoken or typed), so the model
  knows when to expect recognition errors and when the text is exact.

### Tests

Run the test suite any time you change the code:

```
python test_voice_answer.py
```

It covers the audio downmix, transcript cleanup (including the cloud junk
guard and always-English conversion), prompt building, history and context,
config defaults, both streaming LLM clients plus the stall watchdog and race
failover (against fake local servers), the phone HTML/JS integrity check, and
the phone web endpoints. Two extra tests run automatically when possible: a
real Ollama round-trip (if Ollama is up), and a real Whisper transcription if
you set `VA_TEST_WHISPER=1` first. For a live full-app pass, `python
_smoke_test.py` runs 16 checks against real services (see *Live
verification* above).

### Screenshot -> Ask (screen OCR)

Click **"Screenshot the PC screen -> ask"** (on the phone or the PC window) to
capture the PC's primary monitor, extract the text on it with OCR, and send that
text to the model as the question. Useful for reading a question/task shown on
screen without retyping it.

- Needs two optional packages (already in `requirements.txt`):
  `pip install mss rapidocr_onnxruntime` (offline, no external Tesseract).
- **Which screen** it captures is set by `screenshot_monitor` (1 = primary /
  desktop 1, 2 = second / desktop 2, ...; 0 = all screens combined). With 2+
  monitors a **Screen** selector also appears on the phone and PC window, so you
  can switch which desktop is captured without editing config.
- The OCR text is capped by `screenshot_max_chars` (default 4000) and shown as
  the transcript so you can see what was read.
- The model is told the text came from OCR (so it tolerates OCR errors and extra
  on-screen text).
- Works **during live mode** without stopping it - live keeps listening, and you
  can mute/unmute and screenshot while it runs. A scanning indicator (and a
  "READING SCREEN" badge) shows on the phone while the screen is being read,
  just like the equalizer shows while voice is heard.

### Live mode (continuous)

Click **Start Live** (PC or phone) and the app listens continuously: it detects
each spoken sentence, and when you pause it auto-transcribes and answers — no
button pressing. Click **Stop Live** to end. The badge shows
`LIVE - listening` / `LIVE - answering`.

Tuning in `config.json`:

- `live_threshold` — loudness that counts as speech (raise if it triggers on
  background noise, lower if it misses quiet speech).
- `live_silence_ms` — how long a pause ends a sentence (default 1200 ms).
- `live_min_ms` — ignore blips shorter than this.

If you switch output devices (e.g. plug in a headset) while live mode is on,
it detects the change within a few seconds and reconnects to the new device
automatically.

Both live mode and voice recording retry automatically on the intermittent
Windows `-9999 "Unanticipated host error"` (a WASAPI glitch that happens after
device switches or sleep/wake) — a fresh audio connection usually clears it. If
it still fails after a few tries, make sure sound is playing on your default
output device and try again.

Note: on a CPU-only laptop, live mode processes one utterance at a time, so
answers can lag behind fast talkers — it keeps only the most recent pending
utterance to avoid piling up. Bluetooth-output capture limits still apply.

**First launch:** because there's no window, the one-time Whisper model download
(~150 MB) happens silently — give it a minute the first time. Progress and any
errors are written to **`voice_answer.log`** next to the script; check that file
if the phone page never updates.

**Windows Firewall:** the first time it runs, Windows may pop a firewall prompt
asking to allow Python on the network. **Allow it on Private networks** — that's
what lets your phone connect. If you dismissed it, the phone can't reach the page.

**Extra config for this edition:**

| Variable | Default | Purpose |
|----------|---------|---------|
| `VA_WEB_PORT` | `8600` | port the phone page is served on |
| `VA_HOTKEY_QUIT` | `ctrl+alt+q` | hotkey to quit |

> The phone page and PC never send your audio or text anywhere — the page is
> served directly from your PC over your local Wi-Fi. If your PC and phone are on
> different networks (e.g. phone on cellular), the phone won't be able to reach it.

## Configuration (optional)

Set environment variables before launching to change defaults:

| Variable | Default | Purpose |
|----------|---------|---------|
| `VA_WHISPER_MODEL` | `base` | `tiny`, `base`, or `small` |
| `VA_OLLAMA_MODEL` | `llama3.2:3b` | any pulled Ollama model |
| `VA_HOTKEY` | `ctrl+alt+r` | global toggle hotkey |
| `VA_OLLAMA_URL` | `http://localhost:11434/api/chat` | Ollama endpoint |

Example (PowerShell):
```
$env:VA_WHISPER_MODEL="small"; $env:VA_OLLAMA_MODEL="qwen2.5:3b"; python voice_answer.py
```

## Notes & troubleshooting

- **Captures what you *hear*** (system output), not your microphone. Make sure
  audio is actually playing when you record — if the meeting is muted or your
  headphones aren't the default output, there'll be nothing to capture.
- **"No WASAPI loopback device found"** — set your speakers/headphones as the
  Windows default output device, then restart the app.
- **Global hotkey not firing** — the `keyboard` library sometimes needs the app
  to be run "as administrator" to receive keys while another app is focused.
  The on-screen button always works.
- **"Could not reach Ollama"** — make sure Ollama is installed and running, and
  that you've pulled the model (`ollama list` to check).
- **Slow?** Use `VA_WHISPER_MODEL=tiny` and/or `VA_OLLAMA_MODEL=llama3.2:1b`.

## Known issues

### Dropdown flash on screen-share — fixed (2026-08-31)

The hidden-from-capture GUI's **main window** is excluded from screen-share via
`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`. The **dropdowns** (Role /
Topic / Mode / Engine / Model / Speech / Screen) no longer use Tk's native
Windows popup menus (classes `#32768`/`SysShadow`), which were born without a
capture exclusion and flashed briefly on screen-share. They are now a custom
dropdown whose popup is the app's own Toplevel, with
`WDA_EXCLUDEFROMCAPTURE` applied **before the popup is shown** — so it can
never appear in a Teams/Zoom screen-share, on any background.

## Making it multi-platform later

The capture layer is the only Windows-specific piece. For macOS you'd swap
`PyAudioWPatch` for a virtual audio device (BlackHole) or ScreenCaptureKit; for
Linux, a PulseAudio/PipeWire monitor source. The transcription and LLM layers
are already cross-platform.
