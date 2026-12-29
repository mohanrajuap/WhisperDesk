# Voice Answer (`D:\voice_app_exe`) — Architecture & Build Summary

A clean, modular rewrite of the Voice Answer desktop assistant from `D:\voiceapp`. It preserves the full core feature set (system-audio capture, live VAD, Smart Auto-Detect with filler handling, multi-provider STT, screenshot OCR, local/cloud LLM streaming + race failover, follow-up context, Auto-mode Prev/Next background navigation, LAN phone UI, global keyboard/mouse hooks, and screen-share/taskbar hiding), while **removing the mirror module**, **consolidating startup to a single launcher**, and **redesigning the PC window** as a **high-contrast translucent Q&A-first overlay**.

---

## 1. High-Level Architecture

```mermaid
flowchart LR
    subgraph Inputs["Input Sources"]
        V["WASAPI Loopback\n(Push-to-Talk)"]
        L["WASAPI + Silero VAD\n(Live / Smart Auto-Detect)"]
        T["Typed Text\n(Ask Bar / Caps Lock / Phone)"]
        S["Screenshot OCR\n(mss + RapidOCR)"]
    end

    subgraph Core["Processing Pipeline"]
        STT["stt.py\n(STTFacade + Filler Guard:\nWhisper / Fish Audio /\nElevenLabs / Deepgram /\nAssemblyAI / OpenAI-compat)"]
        CTRL["controller.py\n(Controller:\ncompose + context + Nav + lock)"]
        LLM["llm.py\n(Ollama offline or\nOpenAI-compat / Race failover)"]
    end

    subgraph Sync["Single Source of Truth"]
        STATE["state.py\n(Thread-safe, version-stamped\nState + history.json + Nav state)"]
    end

    subgraph UIs["Dual Synchronized UIs"]
        PC["ui.py\n(Translucent High-Contrast\nResizable PC Window,\nWDA_EXCLUDEFROMCAPTURE + TOOLWINDOW)"]
        WEB["web_server.py\n(LAN Phone Web UI + SSE /stream)"]
    end

    V --> STT --> CTRL
    L --> STT --> CTRL
    S --> CTRL
    T --> CTRL
    CTRL --> LLM -->|"streamed deltas or\nbackground queue"| STATE
    STATE -->|"poll 5x/s"| PC
    STATE -->|"SSE push <=50ms"| WEB
```

---

## 2. What Was Changed vs. Original (`D:\voiceapp`)

| Area | Original (`D:\voiceapp`) | Rewrite (`D:\voice_app_exe`) |
|---|---|---|
| **Code layout** | Single 8,054-line `voice_answer_bg.pyw` | Split into **12 focused Python modules** |
| **Mirror module** | Included (`runtime_host.py`, `mirror.bat`, `RuntimeHost.exe`) | **Removed completely** |
| **Launchers** | Multiple (`Start Voice Answer*.bat`, GUI/hidden/premium/stealth) | **`Start Voice Answer.bat`** / **`Stop Voice Answer.bat`** + **`Start Mirror.bat`** / **`Stop Mirror.bat`** + **`Start All.bat`** / **`Stop All.bat`** + **`build.bat`** |
| **PC Window** | Separate `ControlWindow` + `PhoneGuiWindow` + `PremiumWindow` | **One redesigned, resizable, translucent `VoiceAnswerWindow`** |
| **Space efficiency** | Configs/buttons occupied large vertical space | **Q&A card takes 548/680px (80.6%)** by default; **422/680px (62.1%)** with settings expanded |
| **Readability / Glass** | Opaque dark card | **Polythene transparency (`78%` default)** + `#04060a`/`#070a10` tinted backing + pure `#ffffff` bold text & `#67e8f9` bold code (AAA contrast over white) |
| **Voice auto-detection** | Basic fixed-threshold `LiveEngine` (7s cap, no pre-roll, no filler handling) | Dedicated **`◎ Auto`** mode: pre-roll (`400ms`), hysteresis Silero VAD, `"hmm"`/`"aah"`/`"um"`/`"uh"` grace pause & stripping, `25s` cap, trailing silence trim |
| **Multi-question handling** | New answers always overwrote the displayed Q&A | Dedicated **`Nav`** toggle (Auto mode only): background answering + pinned display + **`◀`/`▶` + `+N` badge** + mouse **`x`/`x2`** mapping |
| **Prompt order** | Prose often appeared before SQL/code | **`CRITICAL ORDER RULE`**: fenced SQL/command/code block **first on line 1**, explanation below |
| **Taskbar hiding** | Dropdown popups lacked `WS_EX_TOOLWINDOW` | `hide_from_taskbar()` applied **before show** on both main window and all `HiddenDropdown` popups |
| **Minimize hotkey** | `Ctrl+Alt+W` only | Added **Numpad `-`** (`hotkey_minimize: "num -"`, scan code `74` only, debounced) |
| **Config loading** | Read from same folder | Local `config.json` (copied from `D:\voiceapp` with all keys) & `silero_vad.onnx`; resolves local → parent → `D:\voiceapp` |
| **Corrections map** | Applied in dict insertion order | Sorted **longest-phrase-first** (`"my sequel"` → `MySQL` before `"sequel"` → `SQL`) |

---

## 3. Module Breakdown

| File | Role |
|---|---|
| [`main.py`](main.py) | Single entry point: wires singletons (`wire_modules()`), installs WinEvent popup-affinity hook, starts LAN web server, builds `VoiceAnswerWindow`, loads audio/STT models in background (preserving pre-startup STT choice), registers global hotkeys (`Ctrl+Alt+R`, `Ctrl+Alt+Q`, `Ctrl+Alt+W`, debounced scan-code-74 Numpad `-`), installs keyboard/mouse hooks, and shuts down cleanly. |
| [`config.py`](config.py) | Loads `config.json` overlaid onto `DEFAULT_CONFIG` (`VA_CONFIG_PATH` → `DATA_DIR` → local → parent → `D:\voiceapp\config.json`). Supports `VA_DATA_DIR` (with writability probe), `VA_LOG_NAME`, `VA_HISTORY_NAME`, `VA_WINDOW_STATE_NAME`, `VA_PHONE_URL_NAME` (empty env values fall back to defaults), `VA_WINDOW_TITLE`, `VA_WINDOW_CLASS`, `VA_RANDOM_PORT`, query-first `SYSTEM_PROMPT`, `auto_*`, `hotkey_minimize`, and `hotkey_ocr_double_tap` (`left shift`). |
| [`capture_guard.py`](capture_guard.py) | Windows `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`, **`hide_from_taskbar()`** (`WS_EX_TOOLWINDOW` on, `WS_EX_APPWINDOW` off, flushed with `SWP_FRAMECHANGED`), `get_root_hwnd()`, recursive child-tree walking, process-window enumeration, and out-of-context WinEvent hook for native popups. |
| [`state.py`](state.py) | Thread-safe, `version`-stamped `State` singleton read by both UIs. Tracks `auto_detect`, `auto_hearing`, `auto_nav`, `nav_index`, `nav_unread`. Persists `history.json` with overflow-safe `add_history()` and non-disruptive `add_history_background()`. |
| [`audio.py`](audio.py) | `find_loopback_device()`, `downmix_for_whisper()`, `AudioRecorder` (WASAPI loopback with `-9999` retry + COM init), `VadGate` (Silero ONNX, no PyTorch, 512+64 context), and `LiveEngine` supporting both manual **Live** and **Smart Auto-Detect** (`smart_auto=True`): pre-roll deque, hysteresis VAD, short-start `"hmm..."` grace pause, trailing silence trim, filler filtering, independence from `live_mute_to_send`, mute drop/flush safety, and **background answering when `Auto` + `Nav ON`**. |
| [`stt.py`](stt.py) | Local `faster-whisper` `Transcriber` (CUDA auto-detect + CPU int8 fallback + warmup), **`is_filler_only()`** & **`strip_fillers()`** (strict word boundaries), `clean_transcript()`, `reject_hallucination()`, `merge_segments()`, `apply_corrections()`, `normalize_pcm()`, 5 cloud STT adapters (`OpenAI-compat`, `ElevenLabs`, `Deepgram`, `AssemblyAI`, `Fish Audio`), and `STTFacade` (with module-level `STT = None`). |
| [`ocr.py`](ocr.py) | `grab_screen()` (`mss` multi-monitor RGB capture) and `ocr_image()` (`RapidOCR`, Tesseract fallback). |
| [`llm.py`](llm.py) | Shared keep-alive `requests.Session` (`HTTP`), `to_english_letters()` (`stt_always_english`), `ask_llm()`, `_ask_ollama()` (NDJSON streaming), `_ask_online()` (SSE streaming, reasoning-model aware, stall watchdog), `_race_online()` (hot-standby failover & loser abort), `warm_up_llm()`, and `check_connections()`. |
| [`controller.py`](controller.py) | Central `Controller`: prompt composition (incl. clean `QUESTION:`/`ANSWER:` OCR extraction with `_split_screen_qa()` and `_ocr_fallback_preview()`), follow-up `context`, `toggle_auto_detect()`, `toggle_live()`, `set_auto_nav()`/`toggle_auto_nav()`, `nav_prev()`/`nav_next()`, `set_stt_provider()`, and all action entry points. |
| [`hooks.py`](hooks.py) | `KeyControl` (Right Ctrl hold = voice, double-tap = focus Ask bar, Caps Lock hold = suppressed text capture, **double-tap Left Shift = Screenshot OCR**) and `MouseControl` (`WH_MOUSE_LL` hook; routes `x`/`x2` to `nav_prev`/`nav_next` exclusively when `mode == "auto"` and `auto_nav == True`). |
| [`web_server.py`](web_server.py) | Embedded LAN `PHONE_HTML` UI + `ThreadingHTTPServer` `Handler`. Serves `/`, `/state`, SSE `/stream` (<=50 ms push), and POST endpoints (`/ask`, `/role`, `/topic`, `/mode`, `/engine`, `/provider`, `/whisperdevice`, `/stt`, `/auto`, `/autonav`, `/nav`, `/live`, `/mute`, `/mousecontrol`, `/reask`, `/elaborate`, `/screenshot`, `/monitor`, `/minimize`, `/clear`, `/check`, `/kill`). Writes `PHONE_URL.txt`. |
| [`ui.py`](ui.py) | Redesigned, translucent (`-alpha`), high-contrast, resizable, borderless (`overrideredirect(True)`), always-on-top, `-toolwindow` PC window (`VoiceAnswerWindow`) and capture/taskbar-safe `HiddenDropdown`. |

### Supporting Scripts & Runtime Files

| File | Purpose |
|---|---|
| [`Start Voice Answer.bat`](Start%20Voice%20Answer.bat) | Voice Answer launcher: runs `dist\VoiceAnswer.exe` if built, else `pythonw main.py`. |
| [`Stop Voice Answer.bat`](Stop%20Voice%20Answer.bat) | Stops only `VoiceAnswer.exe` or `python`/`pythonw` running `voice_app_exe\main.py` via PowerShell `Get-CimInstance`. |
| [`Start Mirror.bat`](Start%20Mirror.bat) / [`Stop Mirror.bat`](Stop%20Mirror.bat) | Starts/stops the standalone Screen Mirror (`runtime_host.py`). See [`MIRROR_MODULE.md`](MIRROR_MODULE.md). |
| [`Start All.bat`](Start%20All.bat) / [`Stop All.bat`](Stop%20All.bat) | Starts or stops both Voice Answer and Screen Mirror in one click. |
| [`build.bat`](build.bat) / [`VoiceAnswer.spec`](VoiceAnswer.spec) | PyInstaller one-file windowed build config (bundles `silero_vad.onnx`, `upx=False`). |
| [`test_app.py`](test_app.py) | Verification suite (**11 tests**). |
| `config.json` / `silero_vad.onnx` | Local active configuration (with keys — keep private) and Silero VAD ONNX model. |
| `window_state.json` | Persists window geometry, preset index, opacity (`alpha`), drawer states (`settings_open_v2`, `history_open`), and font size. |
| `history.json` / `PHONE_URL.txt` / `voice_answer.log` | Runtime state, LAN URL note, and rotating log generated in `D:\voice_app_exe`. |

---

## 4. UI & Screen-Share Design (`ui.py`)

```
┌────────────────────────────────────────────────────────┐
│ ● Voice Answer      [● READY]  ⚙  78%  ⤢  —  ×        │ ← 32px draggable header (wheel adjusts %)
├────────────────────────────────────────────────────────┤ ← 2px live status accent strip
│ Support · SQL · Crisp · race · fishaudio             ▸ │ ← 22px summary strip (click to toggle config)
│ [● Voice][Type][◎ Auto][◉ Live][Mute][OCR][Re][Ex][+][Simp] │ ← 26px unified toolbar
│ [ Type a question...                        ][Ask][New]│ ← 26px Ask bar (Win32 focus activation)
│ ┌─ Q ────────────────────────────────────────────────┐ │
│ │ Query to find duplicate rows in a table.           │ │ ← Bold #FFFFFF question header
│ ├────────────────────────────────────────────────────┤ │
│ │ ANSWER  heard 0.3s · 2.5s  [Nav] ◀ 1/3 +2 ▶ A- A+ [Copy] │ ← Hero Q&A Card
│ │                                                    │ │   • 548 / 680 px (80.6%) collapsed
│ │ SELECT column_name, COUNT(*) ...                   │ │   • 422 / 680 px (62.1%) expanded
│ │ Bold cyan code block first, explanation below.     │ │   • 10.4:1 contrast over #FFFFFF at 78%
│ └────────────────────────────────────────────────────┘ │
│ ▸ History (3)                                   Clear  │ ← 19px collapsible drawer
│ RCtrl: talk · 2×RCtrl: ask · Caps: type · Ctrl+Alt+W   │ ← 18px footer + corner/edge resize grips
└────────────────────────────────────────────────────────┘
```

- **Polythene translucency:** `-alpha` defaults to `0.78` (`78%`), cycles **`78% → 58% → 42% → 95%`** via the header button, or adjusts **`±5%`** via mouse wheel on the header (`25%–100%`). `HiddenDropdown` popups match (clamped `≥ 65%`).
- **High-contrast white-background readability:** dark tinted backing (`#04060a` / `#070a10`), bold `#ffffff` answer & question text, `#e2e8f0` labels, bold `#67e8f9` code on `#020306` (**10.4:1 AAA** over pure `#FFFFFF` at `78%`; **4.9:1 AA** at `58%`).
- **Resizing:** arrow-cursor grips on all 4 corners + `w`/`e`/`s` edges (`min 380×480`), plus preset cycling **Compact (400×560)** → **Standard (460×680)** → **Wide (640×760)**.
- **Keyboard typing inside borderless window:** `_win32_activate()` (`AttachThreadInput` + `SetForegroundWindow` + `SetActiveWindow`) + `focus_force()` activates `ask_entry` reliably on click and Right Ctrl double-tap.
- **Screen-share & taskbar exclusion:** `WDA_EXCLUDEFROMCAPTURE (0x00000011)` and `WS_EX_TOOLWINDOW` applied while withdrawn before first paint on both the main window and every `HiddenDropdown` popup, reinforced by the WinEvent hook and 100 ms poll.
- **Cursor note:** `WDA_EXCLUDEFROMCAPTURE` hides window pixels, not Windows' single global OS cursor (Teams/Zoom draw cursor position separately). Use the phone UI or keyboard shortcuts when you want zero mouse movement on screen.

---

## 5. Smart Auto-Detect & Background Nav Flow

```
Audio frame (WASAPI loopback)
  ├─ Muted? ──► flush if confirmed speech in progress, else drop immediately
  └─ Unmuted ─► Silero VAD (VadGate)
                  ├─ LISTENING: rolling 400ms pre-roll; requires 180ms voiced >= 0.55
                  │             (blips/coughs folded back & ignored)
                  └─ SPEAKING : continues while >= 0.38 (hysteresis)
                                ├─ < 1.6s voiced ("hmm...", "aah...") ──► wait 2200ms grace
                                └─ >= 1.6s voiced (real question)     ──► wait 1350ms pause
                                        │
                                        ▼ (trim trailing silence to ~250ms)
                                STT (STTFacade)
                                        ├─ is_filler_only? ──► silently discard
                                        └─ strip_fillers   ──► LLM
                                                                ├─ Auto + Nav ON + Q&A already shown
                                                                │     ──► background answer (display pinned, +1 badge)
                                                                │     ──► mouse x/x2 or ◀/▶ steps through history
                                                                └─ Otherwise ──► stream live to UI
```

---

## 6. Threading & Synchronization Model

| Thread | Responsibility |
|---|---|
| **Main (Tk)** | Runs `VoiceAnswerWindow`, polls `STATE` every 200 ms, runs 100 ms affinity backstop |
| **Model loader** | Builds `AudioRecorder`, loads `Transcriber` (CUDA/CPU), warms up, builds `STTFacade` |
| **Web server** | `ThreadingHTTPServer` handling REST actions and per-client SSE `/stream` connections |
| **Per-action daemon** | Runs `answer_text`, `answer_screenshot`, `reask`, `elaborate`, `check_connections` off-UI |
| **Live / Auto worker** | `LiveEngine._run()` owns its COM-initialized WASAPI stream and utterance queue |
| **Audio callback** | PortAudio thread feeding `AudioRecorder` or `LiveEngine` (`VadGate` + Smart Auto state machine) |
| **Hook threads** | `keyboard` global hold-keys + Numpad `-`; `MouseControl` Win32 message loop |

Mutual exclusion uses `Controller._lock` / `Controller.busy` and `State._lock`.

---

## 7. Issues Found & Fixed

1. **`STTFacade` init signature (`main.py`):** fixed extra argument passed to `STTFacade(tr)` and assigned `ctrl.transcriber = tr`.
2. **Missing `stt.STT = None` (`stt.py`):** prevented pre-startup `AttributeError` when switching STT before `load_models()` finished.
3. **Stale `Controller.stt_provider` (`controller.py`):** `set_stt_provider()` now updates `self.stt_provider`, `STATE`, and `_stt.STT` together; cleaned stray `_stt.STT` text in error messages.
4. **Pre-startup STT choice preserved (`main.py`):** `load_models()` keeps any pre-startup STT selection.
5. **Code-fence language tag during streaming (`ui.py`):** re-renders once when streaming ends so tags like ```` ```sql ```` are stripped cleanly.
6. **Correction ordering (`config.py`):** sorted `_CORRECTIONS` longest-phrase-first (`"my sequel"` → `MySQL`).
7. **Borderless Ask box focus (`ui.py`):** added `_win32_activate()` on click and `focus_ask()`.
8. **Taskbar button on Topic dropdown (`capture_guard.py`, `ui.py`):** added `hide_from_taskbar()` (`WS_EX_TOOLWINDOW`, clear `WS_EX_APPWINDOW`) before showing popups.
9. **Auto-Detect vs `live_mute_to_send` (`audio.py`):** Smart Auto-Detect always auto-endpoints independently of `live_mute_to_send`.
10. **Query/command-first ordering (`config.py`, `config.json`):** added `CRITICAL ORDER RULE` to `SYSTEM_PROMPT` and updated `Crisp Interview` / `Normal Interview`.
11. **Clean OCR Q/A display (`controller.py`, `ui.py`):** raw OCR stays internal; only extracted `QUESTION:` / `ANSWER:` display and save to history (with 3-line/220-char clamp and amber `SCAN` button feedback).
12. **Double-tap Left Shift OCR (`hooks.py`, `config.py`, `config.json`):** scan code `42` only, ignores Right Shift, holds `>0.35s`, `Shift+key` combos, and 3rd rapid tap.
13. **Empty `VA_*_NAME` guard & stealth fixes (`config.py`, `stealth/stealth_main.py`, `stealth/stop_stealth.bat`):** prevented empty `VA_LOG_NAME` from disabling logs, fixed mutex handle leak + `use_last_error=True`, aligned `DATA_DIR` writability probe with atomic newer-only config sync, and removed unsafe bare PID/image-name kill fallback.

---

## 8. Verification Summary

- **`test_app.py`:** **11 / 11 passing** — config & keys, audio helpers, STT cleanup/corrections, Smart Auto filler guard, Smart Auto endpointing state machine, Auto Nav background-hold & mouse hook isolation, prompt compose, fake-server SSE streaming, web endpoints (`/mute`, `/kill`, `/auto`, `/autonav`, `/stt?name=fishaudio`), Silero VAD load, and UI smoke/resize.
- **Live audio → UI (`_test_speech_interview.wav`):** Whisper `base` on CUDA (`2.10s` load, `0.27s` decode) → Gemini streamed answer (`2.5s`); Fish Audio STT verified live (`1.921s`); DeepSeek returned `HTTP 402 Insufficient Balance` (failover routes to Gemini).
- **Live Smart Auto-Detect (real speech WAV + Silero VAD):** detected the full `8.96s` interview question (with leading/trailing silence) as **1 clean utterance (`8.73s`)**; UI transitions verified (`AUTO` → `AUTO · HEAR` → `AUTO · ANS`).
- **Live query-first ordering (Gemini):** verified both SQL (`Normal Interview`) and Unix commands (`Crisp Interview`) start on line 1 with fenced code blocks and explanation below.
- **Capture-exclusion & taskbar proof:** `WDA_EXCLUDEFROMCAPTURE` (`0x00000011`) + `WS_EX_TOOLWINDOW` confirmed on main window and opened `Topic`/`STT` popups; A/B pixel test with external `#00FF00` marker returned `(0.0, 255.0, 0.0)` with protection ON vs `(22.2, 28.4, 42.2)` in `WDA_NONE` control.
- **Transparency & contrast:** verified `-alpha` (`0.78 → 0.58 → 0.42 → 0.95`) coexists with `WDA_EXCLUDEFROMCAPTURE` (`0x00000011`); WCAG contrast over pure `#FFFFFF` measured **10.4:1** at `78%`.
- **UI button audit:** Ask box focus/typing/Enter/`Ask`/`New`, all clickable buttons, dropdowns, mute, hide/restore, `focus_ask()` from hidden state, and size presets verified.
- **Additional packages:** clean shareable zip at [`runable/VoiceAnswer.zip`](runable/VoiceAnswer.zip) (no `config.json` inside; verified via fresh-unzip offline + live online tests); separate launcher notes in [`stealth/STEALTH.md`](stealth/STEALTH.md).
- **Executable build status:** `VoiceAnswer.spec` and `build.bat` are ready; previous PyInstaller builds were canceled before completion — run `build.bat` to generate `dist\VoiceAnswer.exe` (until then, `Start Voice Answer.bat` runs `pythonw main.py`).
