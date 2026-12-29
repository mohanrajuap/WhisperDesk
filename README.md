# Voice Answer (`D:\voice_app_exe`)

Clean, modular rewrite of Voice Answer — **single startup** (`Start Voice Answer.bat`), optional standalone **Screen Mirror** (`Start Mirror.bat` / `Start All.bat`), **self-contained config** (`config.json` copied from `D:\voiceapp` with all settings and API keys), **redesigned resizable translucent PC window** excluded from screen-share capture and taskbar, **Smart Auto-Detect** with filler handling, **Auto-mode Prev/Next background navigation**, and **LAN phone web UI**.

## Quick Start

Double-click **`Start Voice Answer.bat`** (or **`Start All.bat`** to launch Voice Answer + Screen Mirror together).

- Uses `dist\VoiceAnswer.exe` when built (run `build.bat` to build it), otherwise runs `pythonw main.py`.
- Stop cleanly with **`Stop Voice Answer.bat`**, **`Stop All.bat`** (stops both Voice Answer and Screen Mirror), **`Ctrl+Alt+Q`**, the header **`×`** button, or the phone **Kill app** button.
- Screen Mirror: **`Start Mirror.bat`** / **`Stop Mirror.bat`** (standalone LAN viewer, see [`MIRROR_MODULE.md`](MIRROR_MODULE.md)).
- Uses `config.json` and `silero_vad.onnx` in this folder (`silero_vad.onnx` is also bundled inside `VoiceAnswer.spec`).
- Runtime files stay local here: `PHONE_URL.txt`, `history.json`, `window_state.json`, `voice_answer.log`.

## Window & Controls

- **Q&A-first layout:** config collapses to a slim one-line summary strip by default so the Question & Answer card occupies **~80%** of the window (`548/680px`); click the summary strip or **`⚙`** to expand/collapse the inline 2-column settings drawer.
- **Polythene transparency & white-background readability:** starts at **`78%`** opacity over a deep tinted-glass base with pure `#ffffff` bold text and bright `#67e8f9` bold code blocks (AAA contrast over pure white). Click the header **`%`** button to cycle **`78% → 58% → 42% → 95%`**, or **scroll the mouse wheel on the header** for ±5% steps.
- **Move & Resize:** drag the header bar to move; drag any corner/edge grip to resize (cursor stays a plain arrow on grips/chrome); click **`⤢`** or double-click the header to cycle **Compact (400×560)** → **Standard (460×680)** → **Wide (640×760)**.
- **Hide / Show:** click **`—`**, press **Numpad `-`** (next to `*`, scan code `74` only — top-row `-` is untouched; configurable via `"hotkey_minimize"`), or press **`Ctrl+Alt+W`**.
- **Voice / Type / OCR / Live / Quit:** hold **Right Ctrl** to talk (double-tap focuses the Ask bar), hold **Caps Lock** to type (Enter×2 sends, Esc cancels), **double-tap Left Shift** (below Caps Lock, `"hotkey_ocr_double_tap"`) to run **Screenshot → OCR**, **`Ctrl+Alt+R`** toggles recording, **`Ctrl+Alt+Q`** quits.
- **Clean OCR extraction:** Screenshot → OCR keeps raw webpage/UI text internal and displays **only the extracted question(s) and answer** (`QUESTION:` / `ANSWER:` markers, with a compact fallback preview and 3-line/220-char UI clamp). Clicking `OCR` flashes amber **`SCAN`** while reading.
- **Screen-share & taskbar protection:** `WDA_EXCLUDEFROMCAPTURE` (`0x00000011`) and `WS_EX_TOOLWINDOW` (no taskbar icon) are applied **while withdrawn before first paint** on both the main window and every `HiddenDropdown` popup, backed by a WinEvent hook and 100 ms poll.
- **Query/command-first answers:** prompts enforce fenced code/SQL/command blocks on **line 1**, with brief explanations below.

## Smart Auto-Detect (`◎ Auto`)

Dedicated toggle button on both PC (`◎ Auto` / `■ Auto`) and phone (`Auto: OFF / ON`, `POST /auto`).

- **Hysteresis Silero VAD + pre-roll (`400ms`):** confirms speech onset (`180ms` sustained) so clicks/coughs are ignored and the first syllable is never clipped.
- **Filler-aware pause & cleanup:** short starts (`<1.6s` voiced, e.g. `"hmm..."`, `"aah..."`) get an extended grace pause (`2200ms`) so the real question merges into one utterance; filler-only utterances (`hmm`, `aah`, `um`, `uh`, `er`, `mhm`) are silently dropped; leading/trailing fillers are stripped cleanly without touching real words.
- **Natural end pause (`1350ms`) & `25s` cap:** always auto-endpoints (independent of `live_mute_to_send`) and trims excess trailing silence before STT.
- **Mute safety:** while muted, incoming audio is dropped before VAD runs (nothing transcribed or sent). Pressing Mute mid-speech flushes the already-captured question so it isn't lost.

All `auto_*` thresholds are tunable in `config.json`.

## Auto-Mode Prev/Next Navigation (`Nav`)

Separate toggle button in the PC Answer header (**`Nav`** / **`Nav ON`**) and phone panel (**`Nav: OFF / ON`**, `POST /autonav`, `POST /nav?dir=prev|next`).

- When **`Auto` + `Nav ON`** and an answer is already displayed, new questions continue to be transcribed and answered **immediately in the background** (no blocking cooldown) without overwriting the screen; a counter shows **`1/3 +2`**.
- **Mouse mapping (Auto + Nav ON only):** side-back **`x`** (`mouse_prev_button`) shows **Previous**, side-forward **`x2`** (`mouse_next_button`) shows **Next** (or use the **`◀` / `▶`** buttons).
- **Zero impact on other modes:** in `idle`, `voice`, `text`, `live`, or when `Nav` is OFF, mouse buttons behave identically to before (normal mute/unmute when `mouse_control` is ON, or normal OS back/forward when OFF).
- While `Auto` + `Nav ON`, use the **`Mute`** button (PC or phone) to mute/unmute.

## Module Structure

| File | Responsibility |
|------|----------------|
| `main.py` | Single entry point: wires modules, starts web server, loads models, registers hotkeys (including numpad `-`), runs UI |
| `ui.py` | Translucent high-contrast resizable PC window, `Auto` & `Nav` controls, `HiddenDropdown` |
| `web_server.py` | Embedded LAN phone UI + SSE `/stream` + `/state` + POST endpoints (incl. `/auto`, `/autonav`, `/nav`) |
| `config.py` | Loader for local `config.json` (fallback parent / `D:\voiceapp\config.json`), query-first `SYSTEM_PROMPT`, `auto_*` & `hotkey_minimize` |
| `capture_guard.py` | Windows `WDA_EXCLUDEFROMCAPTURE`, `hide_from_taskbar()` (`WS_EX_TOOLWINDOW`), and WinEvent popup hook |
| `audio.py` | WASAPI loopback `AudioRecorder`, Silero ONNX `VadGate`, `LiveEngine` (Live + Smart Auto-Detect + background answering) |
| `stt.py` | Local `faster-whisper` `Transcriber`, filler guard (`is_filler_only` / `strip_fillers`), cleanup, 5 cloud STT adapters, `STTFacade` |
| `llm.py` | Ollama streaming, OpenAI-compatible SSE streaming, race mode with stall watchdog & failover |
| `ocr.py` | `mss` screen capture + `RapidOCR` (Tesseract fallback) |
| `controller.py` | Prompt composition, follow-up context, `toggle_auto_detect()`, `toggle_auto_nav()`, `nav_prev()` / `nav_next()`, all actions |
| `state.py` | Thread-safe version-stamped `State` + `history.json` persistence + `add_history_background()` |
| `hooks.py` | `KeyControl` (hold-keys) + `MouseControl` (`WH_MOUSE_LL` with Auto+Nav-only Prev/Next routing) |

## Verification & Build

- Run tests: `python test_app.py` (**11 / 11 passing**)
- Shareable zip package: [`runable/VoiceAnswer.zip`](runable/VoiceAnswer.zip) (clean unzip with `Setup.bat`, `Start.bat`, `Stop.bat`, `PHONE_URL.txt`, `voice_answer.log`; share `config.json` separately)
- Optional launcher notes: [`stealth/STEALTH.md`](stealth/STEALTH.md)
- Build standalone exe: double-click **`build.bat`** (creates `dist\VoiceAnswer.exe`)
- Full technical notes: see [`ARCHITECTURE.md`](ARCHITECTURE.md)
