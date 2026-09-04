"""
Voice Answer (voice + keyboard input) - Windows.

Two ways to ask the local LLM, controlled on the PC; the answer shows on your
phone (open the address in PHONE_URL.txt on the same Wi-Fi). Runs offline.

  VOICE:  hold  Right Ctrl  for 2s -> starts recording your system audio.
          release Right Ctrl        -> transcribe + send to the LLM.
  TEXT :  hold  Caps Lock   for 2s -> enter keyboard-typing mode.
          type your question, then press Enter TWICE to send. Esc cancels.

Also available on the PC: a Start/Stop button and Ctrl+Alt+R (voice toggle).
Quit with Ctrl+Alt+Q. This is a normal, visible process in Task Manager.

Note: while in TEXT mode, keystrokes are captured for your question and blocked
from other apps until you send (Enter x2) or cancel (Esc). If keystrokes leak
into other apps, run it "as administrator". The laptop FN key cannot be used by
any software, which is why TEXT mode uses Caps Lock.

Run:  pythonw voice_answer_bg.pyw

===========================================================================
ARCHITECTURE  (read this first)
===========================================================================

The app turns an INPUT (spoken audio, typed text, or a screenshot) into a
QUESTION, sends it to an LLM, and shows the streamed ANSWER on the PC window
and on any phone/browser pointed at this PC over the LAN.

DATA FLOW (one question, end to end):

    input ---> text ---------> prompt --------> LLM ------> STATE ---> UIs
    -----      ----            ------           ---         -----      ---
    voice      Whisper         compose()        ask_llm()   the        PC window
    (system    transcribe()    adds the         streams     single     (Tk) polls
    audio via  + corrections   selected topic   tokens      source     STATE 4x/s;
    WASAPI     + normalize     context and a     from        of         phone page
    loopback)                  source label      Ollama      truth      polls /state
    text       (typed as-is)   (typed / voice /  (offline)              via HTTP.
    screenshot grab_screen()   screenshot). The  or an
    (OCR via   + ocr_image()   answer mode is    OpenAI-
    RapidOCR)                  added to the      compatible
                               system prompt.    API (online)

KEY OBJECTS:
  * STATE (class State) - the single shared source of truth (mode, status,
      topic/role, the current transcript + answer, history, mute flag, ...).
      Every UI just reflects STATE; every action just mutates STATE. Guarded
      by a lock; `version` bumps on every change so pollers can diff cheaply.
  * CONTROLLER (class Controller) - the brain. Holds the current settings and
      the entry-point actions: voice record/stop, answer_text, answer_screenshot,
      reask, elaborate, set_topic/role/mode/engine/monitor, mute. It composes
      prompts and calls ask_llm, writing results into STATE.
  * AudioRecorder / Transcriber - capture system audio (WASAPI loopback) and
      transcribe it locally with faster-whisper.
  * grab_screen / ocr_image - capture a monitor and OCR it (screenshot input).
  * ask_llm (+ _ask_ollama / _ask_online) - the LLM clients; both stream.
  * LiveEngine (LIVE) - continuous listening: detects utterances by loudness/
      silence and auto-answers each, without stopping between questions.
  * KeyControl (KEYS) - global hold-keys: Right Ctrl = voice, Caps Lock = type.
  * MouseControl (MOUSE) - optional low-level mouse hook: a button mutes/unmutes;
      holding it triggers a screenshot.
  * Handler + start_web_server - the phone web server: serves PHONE_HTML and
      the /state (GET) + action (POST) endpoints. PHONE_HTML is the whole
      phone/desktop UI (HTML/CSS/JS baked into this file as a string).
  * ControlWindow - the always-on-top Tk window on the PC.

THREADING (important - Windows COM/WASAPI care about which thread opens audio):
  * main thread          - runs the Tk window event loop (ControlWindow.run).
  * load_models thread   - builds the recorder + Whisper model at startup.
  * web server threads    - one per HTTP request (ThreadingHTTPServer); phone
                            actions run here. Audio must NOT be opened here
                            without COM init - see LiveEngine._run.
  * LiveEngine worker     - owns the live audio stream for its whole session on
                            a COM-initialized thread; also the answer worker.
  * keyboard / mouse hooks - their own threads (from the keyboard/mouse libs).
  * per-answer threads     - answer_text/screenshot/reask/elaborate run in a
                            daemon thread so the UI/HTTP stays responsive.
  CONTROLLER.busy (under CONTROLLER._lock) serialises answers so a manual
  action and a live utterance never answer at the same time.

CONFIG: everything tunable lives in config.json (created from DEFAULT_CONFIG
  on first run). Env vars (VA_*) override individual settings.

The file is organised top-to-bottom in these sections:
  config + logging -> audio capture/transcribe -> screen OCR -> LLM clients ->
  STATE -> CONTROLLER -> LiveEngine -> KeyControl -> MouseControl ->
  web server (PHONE_HTML + Handler) -> ControlWindow -> main().
"""

import os
import sys
import json
import time
import wave
import re
import socket
import logging
import tempfile
import threading
import subprocess
import ctypes
from ctypes import wintypes

# SetWindowDisplayAffinity constants (User32.dll) -- hides a window from
# DXGI/Desktop Duplication capture used by Teams/Zoom screen sharing.
# WDA_EXCLUDEFROMCAPTURE (0x00000011): window invisible in screen-share capture.
# Requires DWM composition enabled and a top-level window HWND.
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GA_ROOT = 2   # GetAncestor flag: get the real top-level OS window handle
try:
    ctypes.windll.user32.SetWindowDisplayAffinity.argtypes = (
        wintypes.HWND, wintypes.DWORD)
    ctypes.windll.user32.SetWindowDisplayAffinity.restype = ctypes.c_bool
    ctypes.windll.user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    ctypes.windll.user32.IsWindowVisible.restype = wintypes.BOOL
    ctypes.windll.user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, wintypes.LPDWORD)
    ctypes.windll.user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _DXVA_AVAILABLE = True
except (AttributeError, OSError):
    _DXVA_AVAILABLE = False

# Cache our process ID once at import time.
_MY_PID = ctypes.windll.kernel32.GetCurrentProcessId()


def _apply_affinity_to_hwnd(hwnd):
    """Apply WDA_EXCLUDEFROMCAPTURE to a single HWND. Returns True on success."""
    try:
        ok = ctypes.windll.user32.SetWindowDisplayAffinity(
            hwnd, WDA_EXCLUDEFROMCAPTURE)
        return bool(ok)
    except Exception:
        return False


# Windows constants for walking the window tree
_GW_CHILD = 5
_GW_HWNDNEXT = 2


def _apply_affinity_to_tree(parent_hwnd):
    """Recursively apply WDA_EXCLUDEFROMCAPTURE to a window and all its
    descendants (children, grandchildren, ...). Tk OptionMenu dropdown popups
    are often direct children of the root window and need explicit coverage."""
    try:
        _apply_affinity_to_hwnd(parent_hwnd)
    except Exception:
        pass
    try:
        child = ctypes.windll.user32.GetWindow(parent_hwnd, _GW_CHILD)
        while child:
            _apply_affinity_to_tree(child)
            child = ctypes.windll.user32.GetWindow(child, _GW_HWNDNEXT)
    except Exception:
        pass


def _enum_windows_callback(hwnd, _lparam):
    """Callback for EnumWindows — yields ALL HWNDs (visible or not) that
    belong to our process. We check IsWindowVisible separately so dropdown
    popups that exist but aren't shown yet are still included."""
    pid = wintypes.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == _MY_PID:
        try:
            _enum_results.append(hwnd)
        except NameError:  # pragma: no cover — defensive
            pass
    return True  # keep enumerating


_enum_results = []


def _get_all_process_windows():
    """Return ALL windows (visible or invisible) belonging to this process,
    so newly-created dropdown popups are caught even before they are shown."""
    global _enum_results
    _enum_results = []
    try:
        ctypes.windll.user32.EnumWindows(
            ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(_enum_windows_callback),
            wintypes.LPARAM(0))
    except Exception:
        pass
    return list(_enum_results)


# --------------------------------------------------------------------------- #
# WinEvent hook: hide Tk OptionMenu popups from capture the instant they appear
# --------------------------------------------------------------------------- #
# Tk's dropdown popups are NATIVE top-level windows (classes "#32768" for the
# popup menu and "SysShadow" for its drop shadow) that are created fresh on
# every open. The 100ms _apply_affinity poll hides them, but that leaves up to
# 100ms of exposure per open — visible to Teams/Zoom screen share. This hook
# catches the popup at EVENT_OBJECT_CREATE/SHOW and applies WDA_EXCLUDEFROMCAPTURE
# within a few ms (the WINEVENT_OUTOFCONTEXT callback thread latency), cutting
# the exposure by ~25x to an imperceptible flash. The 100ms poll stays as a
# backstop. (INCONTEXT, which would be synchronous, is deliberately avoided —
# it risks re-entrancy deadlocks inside the hook.)
_POPUP_CLASSES = ("#32768", "SysShadow", "MenuWindowClass",
                  "EmbeddedMenuWindowClass")
_EVENT_OBJECT_CREATE = 0x8000
_EVENT_OBJECT_SHOW = 0x8002
_WINEVENT_OUTOFCONTEXT = 0
_win_event_hook = None          # keep the hook handle alive
_win_event_callback = None      # keep the callback object alive (GC guard)


def _on_popup_window_event(_hook, event, hwnd, id_object, _id_child,
                           _id_thread, _dwms):
    """Apply WDA_EXCLUDEFROMCAPTURE to a native Tk popup window the moment it
    is created/shown. Runs on the hook's background thread; SetWindowDisplayAffinity
    is just a user32 call and is safe from any thread. We only react to top-level
    window objects (id_object == 0), and the hook is registered for our process."""
    if not hwnd or id_object != 0:
        return
    if event not in (_EVENT_OBJECT_CREATE, _EVENT_OBJECT_SHOW):
        return
    try:
        buf = ctypes.create_unicode_buffer(64)
        ctypes.windll.user32.GetClassNameW(
            wintypes.HWND(hwnd), buf, len(buf))
        if buf.value in _POPUP_CLASSES:
            ctypes.windll.user32.SetWindowDisplayAffinity(
                wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE)
    except Exception:  # noqa: BLE001
        pass


def _install_win_event_affinity_hook():
    """Register a process-wide WinEvent hook so every Tk dropdown popup is
    hidden from screen-share capture at the moment it opens. Safe to call once;
    returns True if installed, False otherwise."""
    global _win_event_hook, _win_event_callback
    if _win_event_hook or not _DXVA_AVAILABLE:
        return bool(_win_event_hook)
    try:
        _win_event_callback = ctypes.WINFUNCTYPE(
            None, ctypes.c_void_p, wintypes.DWORD, wintypes.HWND,
            wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)(
                _on_popup_window_event)
        _win_event_hook = ctypes.windll.user32.SetWinEventHook(
            _EVENT_OBJECT_CREATE, _EVENT_OBJECT_SHOW, None,
            _win_event_callback, _MY_PID, 0, _WINEVENT_OUTOFCONTEXT)
        if _win_event_hook:
            log.info("WinEvent popup-affinity hook installed")
            return True
        _win_event_callback = None
    except Exception as e:  # noqa: BLE001
        log.warning("WinEvent affinity hook failed: %s", e)
    return False


from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import queue
import requests
import urllib3
import tkinter as tk
from tkinter import messagebox

try:
    import numpy as np
except ImportError:
    np = None

try:
    import mss as _mss           # optional: screen capture for screenshot OCR
except ImportError:
    _mss = None
_RAPIDOCR = None                 # lazily created OCR engine

# --------------------------- paths & logging ------------------------------- #

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Rotating log so it never grows without bound (1 MB x 3 files).
from logging.handlers import RotatingFileHandler  # noqa: E402
_log_handler = RotatingFileHandler(
    os.path.join(BASE_DIR, "voice_answer.log"), maxBytes=1_000_000,
    backupCount=3, encoding="utf-8")
_log_handler.setFormatter(
    logging.Formatter("%(asctime)s  %(levelname)s  %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_log_handler])
log = logging.getLogger("voice_answer")
# Explicit level so this logger keeps logging regardless of the root logger's
# level. Inheriting from root (level NOTSET) silently silences all INFO app
# logs if anything raises root's level (e.g. pytest's log capture, another
# library) - including the LOG_REQUESTS audit trail.
log.setLevel(logging.INFO)

try:
    import pyaudiowpatch as pyaudio
except ImportError:
    log.error("pyaudiowpatch not installed. Run: pip install PyAudioWPatch")
    sys.exit(1)

def _register_cuda_dlls():
    """Windows GPU fix: pip's CUDA runtime (nvidia-cublas-cu12 / -cudnn-cu12 /
    -cuda-runtime-cu12) installs its DLLs under site-packages/nvidia/*/bin, but
    that folder isn't on the Windows DLL search path - so ctranslate2 can't find
    cublas64_12.dll and GPU Whisper fails at inference. Add those dirs to PATH +
    the DLL search path BEFORE faster-whisper is imported. Harmless (and a no-op)
    when the CUDA packages aren't installed, i.e. on CPU-only machines."""
    try:
        import glob
        import site
        roots = list(site.getsitepackages())
        try:
            roots.append(site.getusersitepackages())
        except Exception:  # noqa: BLE001
            pass
        bindirs = []
        for r in roots:
            bindirs += glob.glob(os.path.join(r, "nvidia", "*", "bin"))
        if bindirs:
            os.environ["PATH"] = (os.pathsep.join(bindirs) + os.pathsep
                                  + os.environ.get("PATH", ""))
            for d in bindirs:
                try:
                    os.add_dll_directory(d)
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001 - GPU is optional; never block startup
        pass


_register_cuda_dlls()   # must run before faster-whisper loads the CUDA libs
try:
    from faster_whisper import WhisperModel
except ImportError:
    log.error("faster-whisper not installed. Run: pip install faster-whisper")
    sys.exit(1)

# ----------------------------- Configuration ------------------------------- #

# All settings live in config.json (created next to this file on first run).
# Edit it and restart the app to change keys, hold time, model, etc.
DEFAULT_CONFIG = {
    "voice_key": "right ctrl",     # hold this to talk
    "text_key": "caps lock",       # hold this to type
    "hold_seconds": 0.8,           # how long to hold before it activates
    "enters_to_send": 2,           # presses of Enter that end typing
    "whisper_model": "base",       # tiny | base | small.en | distil-small.en |
    #                                distil-medium.en | medium.en | distil-large-v3
    #                                On GPU a distil-* model is both faster than
    #                                base-on-CPU AND more accurate.
    "whisper_device": "auto",      # auto = use the GPU if available, else CPU
    "whisper_compute_cuda": "float16",  # GPU precision (float16 | int8_float16)
    "whisper_compute_cpu": "int8",      # CPU precision
    "ollama_model": "llama3.2:3b",
    "ollama_url": "http://localhost:11434/api/chat",
    "web_port": 8600,
    "hotkey_toggle": "ctrl+alt+r",
    "hotkey_quit": "ctrl+alt+q",
    # Hidden / background mode: launch with NO visible window and no console
    # (control it from the phone page and the hotkeys). Use --hidden on the
    # command line or set start_hidden to true. Ctrl+Alt+W brings the window
    # back at any time (hotkey_show).
    "hotkey_show": "ctrl+alt+w",
    "start_hidden": False,
    "default_topic": "General",
    # Topic -> context automatically added before your question. Add your own.
    "topics": {
        "General": "",
        "Unix": "This is a question about the Unix/Linux operating system. "
                "Answer in that context.",
        "Unix commands": "This is a question about Unix/Linux shell commands. "
                         "Give the exact command(s) with a short explanation.",
        "SQL": "This is a question about SQL and relational databases. Answer "
               "in that context.",
        "SQL query": "This is a request for an SQL query. Provide the query "
                     "plus a brief explanation.",
        "Shell scripting": "This is a question about shell/bash scripting. "
                           "Provide script code where relevant.",
        "Programming": "This is a programming/coding question. Treat ambiguous "
                       "questions as programming questions.",
        "Python": "This is a Python programming question. Answer with clear, "
                  "correct Python 3 - a straightforward solution first.",
        "Java": "This is a Java programming question. Answer with clear, "
                "correct Java - a straightforward solution first.",
        "JavaScript": "This is a JavaScript question. Answer with clear, "
                      "correct JavaScript; note Node vs browser when it "
                      "matters.",
        "TypeScript": "This is a TypeScript question. Answer with clear, "
                      "correctly-typed TypeScript.",
        "C": "This is a C programming question. Answer with standard C code.",
        "C++": "This is a C++ programming question. Answer with clear, correct "
               "C++ (C++17 or later).",
        "C#": "This is a C# / .NET question. Answer with clear, correct C#.",
        "Go": "This is a Go (golang) question. Answer with idiomatic Go.",
        "Rust": "This is a Rust question. Answer with safe, idiomatic Rust.",
        "Ruby": "This is a Ruby question. Answer with idiomatic Ruby.",
        "PHP": "This is a PHP question. Answer with modern PHP.",
        "Swift": "This is a Swift question. Answer with modern Swift.",
        "Kotlin": "This is a Kotlin question. Answer with idiomatic Kotlin.",
        "HTML/CSS": "This is an HTML/CSS front-end question. Answer with "
                    "semantic HTML and modern CSS.",
        "React": "This is a React question. Answer with modern function "
                 "components and hooks.",
        "Docker/DevOps": "This is a Docker/DevOps/containers question. Give "
                         "exact commands or Dockerfile/YAML where relevant.",
        "Git": "This is a Git version-control question. Give the exact git "
               "command(s) with a short explanation.",
        "Kubernetes": "This is a Kubernetes question. Give exact kubectl "
                      "commands or YAML manifests where relevant.",
        "CI/CD": "This is a CI/CD pipeline question. Give concrete pipeline "
                 "config (GitHub Actions, GitLab CI, Jenkins) where relevant.",
        "Terraform": "This is a Terraform / infrastructure-as-code question. "
                     "Give HCL configuration where relevant.",
        "Ansible": "This is an Ansible question. Give playbook YAML where "
                   "relevant.",
        "Jenkins": "This is a Jenkins CI question. Give pipeline (Jenkinsfile) "
                   "or job configuration where relevant.",
        "AWS": "This is an AWS cloud question. Give exact CLI commands or "
               "console steps where relevant.",
        "Azure": "This is a Microsoft Azure question. Give exact CLI commands "
                 "or portal steps where relevant.",
        "Linux admin": "This is a Linux system administration question. Give "
                       "exact commands and configuration.",
        "SWIFT": "This is a question about the SWIFT financial messaging "
                 "network. Answer in that context.",
        "MT messages": "This is a question about SWIFT MT message types (e.g. "
                       "MT103, MT202). Explain the fields and formats "
                       "precisely.",
        # --- Testing / QA automation stack ---
        "Selenium": "This is a Selenium WebDriver test-automation question "
                    "(usually Java). Give exact code with locators "
                    "(id/name/CSS/XPath), explicit waits (WebDriverWait / "
                    "ExpectedConditions), and Page Object Model patterns where "
                    "relevant.",
        "TestNG": "This is a TestNG question (Java test framework). Give code "
                  "using TestNG annotations (@Test, @BeforeMethod, "
                  "@DataProvider, groups, priority), assertions (Assert.*), and "
                  "testng.xml suite configuration where relevant.",
        "Maven": "This is an Apache Maven question (Java build tool). Give exact "
                 "commands (e.g. mvn clean test) and pom.xml configuration - "
                 "dependencies, plugins (surefire/failsafe), profiles - where "
                 "relevant.",
        "Cucumber": "This is a Cucumber BDD question. Give Gherkin feature files "
                    "(Feature/Scenario/Given/When/Then), step definitions "
                    "(Cucumber-JVM in Java), and runner/glue configuration "
                    "where relevant.",
    },
    # Role groups the topics. Selecting a role filters the Topic dropdown.
    "default_role": "Developer",
    "roles": {
        "Developer": ["General", "Programming", "Python", "Java",
                      "JavaScript", "TypeScript", "C", "C++", "C#", "Go",
                      "Rust", "Ruby", "PHP", "Swift", "Kotlin", "HTML/CSS",
                      "React", "Git"],
        "Support": ["General", "SQL", "SQL query", "Unix", "Unix commands",
                    "Shell scripting", "SWIFT", "MT messages", "Docker/DevOps",
                    "Kubernetes", "CI/CD", "Terraform", "Ansible", "Jenkins",
                    "AWS", "Azure", "Linux admin", "Git"],
        "Testing": ["General", "Java", "Selenium", "TestNG", "Maven",
                    "Cucumber", "SQL"],
    },
    "default_answer_mode": "General",
    # Answer style, added to the system prompt.
    "answer_modes": {
        "General": "",
        "Crisp Interview": "Answer as briefly and precisely as possible: state "
                           "the direct answer in 1-2 short sentences and stop. "
                           "No preamble, no restating the question, no extra "
                           "points, no examples or code unless the question is "
                           "explicitly about code. Give only the single most "
                           "important, correct fact.",
        "Normal Interview": "Answer concisely, as if speaking aloud in a job "
                            "interview: give the direct answer first in 1-2 "
                            "sentences, then at most 2-3 short points. Keep it "
                            "brief; avoid long explanations or big code dumps "
                            "unless essential.",
        "Study": "Answer in a thorough, educational way: explain the concept "
                 "clearly, give a simple example, and briefly say why it works "
                 "so the user can learn it well.",
    },
    # Optional per-mode cap on answer length (tokens). A mode listed here
    # overrides max_answer_tokens; modes not listed use the global cap.
    # NOTE: for reasoning models (deepseek-v4) this budget also covers the
    # model's hidden "thinking", so caps must be high enough to leave room for
    # an answer after it thinks - otherwise you get an empty reply. Answer
    # *brevity* is enforced by the mode's prompt, not by a tiny cap.
    # These are safety CEILINGS, not the target length. On reasoning models the
    # budget covers the hidden "thinking" too, which for code tasks can run to
    # 1000+ tokens on its own - so a low cap truncates before any answer is
    # written. Keep them generous; the model stops early when done (brevity
    # comes from the mode's prompt, not the cap).
    "answer_mode_tokens": {
        "Crisp Interview": 3000,
        "Normal Interview": 3500,
        "Study": 6000,
    },
    # Engine: "offline" uses local Ollama, "online" uses a cloud API.
    "engine": "offline",
    # Multiple online providers can be configured; `online_provider` picks the
    # active one and you can switch it live from the Provider dropdown. Each
    # entry is any OpenAI-compatible chat endpoint (DeepSeek, Kimi/Moonshot,
    # Grok, OpenAI, ...) with its own url, key, and model.
    "online_provider": "DeepSeek",
    "online_providers": {
        "DeepSeek": {
            "api_url": "https://api.deepseek.com/v1/chat/completions",
            "api_key": "",
            "model": "deepseek-v4-flash",
        },
        "Kimi": {
            "api_url": "https://api.moonshot.ai/v1/chat/completions",
            "api_key": "",
            # k2.7-code-highspeed reasons ~4x less than k3 -> much faster
            # first token. All Moonshot models here require temperature 1.
            "model": "kimi-k2.7-code-highspeed",
            "temperature": 1,
        },
        "Gemini": {
            # Google Gemini via its OpenAI-compatible endpoint. Fast, low
            # latency - good for real-time interview use. Get a free key at
            # https://aistudio.google.com/apikey and paste it below.
            # 'gemini-flash-lite-latest' is an alias that always points to the
            # current fast "lite" model, so it won't 404 when Google retires a
            # specific version (e.g. gemini-2.5-flash is gone for new keys).
            "api_url": "https://generativelanguage.googleapis.com/v1beta/"
                       "openai/chat/completions",
            "api_key": "",
            "model": "gemini-flash-lite-latest",
        },
        "Groq": {
            # Groq - the lowest-latency provider (custom LPU chips, ~200ms to
            # first token, non-reasoning). Free key at https://console.groq.com
            # /keys. llama-3.3-70b-versatile balances speed + quality;
            # llama-3.1-8b-instant is even faster.
            "api_url": "https://api.groq.com/openai/v1/chat/completions",
            "api_key": "",
            "model": "llama-3.3-70b-versatile",
        },
    },
    # Race mode: list 2+ provider names to query at once and show whichever
    # answers first (a "Fastest" choice then appears in the Model dropdown).
    # Empty = off.
    "race_providers": [],
    # Legacy single-provider keys (still honored if online_providers is empty,
    # and overridable by the VA_ONLINE_* env vars).
    "online_api_url": "https://api.deepseek.com/v1/chat/completions",
    "online_api_key": "",
    "online_model": "deepseek-v4-flash",
    # Live mode: continuously listen and auto-answer each spoken utterance.
    "live_threshold": 500,     # loudness above this counts as speech
    "live_silence_ms": 800,    # this much silence ends an utterance (lower =
    #                            faster response + less merging of rapid Qs)
    "live_min_ms": 500,        # ignore utterances shorter than this
    "live_max_ms": 7000,       # force-answer after this much continuous audio
    "live_mute_to_send": False,  # True = mute button ends the question (unmute
    #                              to listen, mute to send); no auto silence/max
    #                              flush. False = continuous auto-answer.
    "live_mute_max_ms": 120000,  # safety cap when mute_to_send and you never mute
    "live_vad": True,          # use Silero VAD (neural) to find utterance
    #                            boundaries instead of a raw loudness threshold;
    #                            auto-falls back to loudness if unavailable
    "live_vad_threshold": 0.5,  # speech probability (0..1) to count as speech
    # Speed / accuracy tuning.
    "ollama_keep_alive": "30m",   # keep the model in RAM this long after use
    "max_answer_tokens": 400,     # hard cap on answer length (0 = unlimited)
    "llm_temperature": 0.3,       # low = factual/consistent, high = creative
    "llm_stall_secs": 30,         # online API: abort if no data arrives for
    #                               this long (stalled/queued provider); the
    #                               app then recovers instead of hanging
    "whisper_language": "en",     # force transcript language ("" = auto)
    "stt_always_english": True,   # transcripts written in a non-Latin script
    #   (e.g. Devanagari from Hinglish speech) are converted to natural
    #   English before display/answering; costs one small online call, only
    #   when a transcript actually contains non-Latin text
    # Comma-separated technical terms fed to Whisper as a hint so it stops
    # mangling them. Add your own domain words here.
    # Keep this list FOCUSED. Whisper's keyword boosting DILUTES when the vocab
    # is large - a 185-term dump made it mis-hear "Mockito" as "Mochato", while
    # a tight list gets it right. So this holds only the most common,
    # frequently-misheard terms across the app's domains; anything more specific
    # goes in topic_vocab below (boosted only when that topic is active, keeping
    # the effective list short).
    "whisper_vocab": "XML, JSON, YAML, SQL, HTML, CSS, pom.xml, settings.xml, "
                     "web.xml, Java, Python, JavaScript, TypeScript, Kotlin, "
                     "Spring, Hibernate, JPA, JDBC, Maven, Gradle, JUnit, "
                     "TestNG, Mockito, Selenium, WebDriver, Cucumber, Docker, "
                     "Kubernetes, kubectl, Git, GitHub, Jenkins, Kafka, Redis, "
                     "API, REST, HTTP, HTTPS, JWT, OAuth, gRPC, JVM, JDK, "
                     "Servlet, Tomcat, async, await, polymorphism, inheritance, "
                     "recursion, mutex, semaphore, deadlock, microservices, "
                     "dependency injection, grep, SELECT, JOIN, primary key",
    # Extra Whisper vocabulary added only when a matching topic is selected,
    # so domain words in that area transcribe better (topic-aware hearing).
    "topic_vocab": {
        "SQL": "SELECT, INSERT, UPDATE, DELETE, JOIN, LEFT JOIN, INNER JOIN, "
               "GROUP BY, ORDER BY, HAVING, WHERE, subquery, index, view, "
               "primary key, foreign key, schema, transaction, rollback",
        "SQL query": "SELECT, JOIN, GROUP BY, HAVING, WHERE, ORDER BY, "
                     "subquery, aggregate, COUNT, SUM, DISTINCT",
        "Unix": "ls, cd, grep, awk, sed, chmod, chown, ps, kill, cron, "
                "systemd, permissions, pipe, stdout, stderr, symlink",
        "Unix commands": "grep, awk, sed, find, xargs, tar, chmod, chown, "
                         "ps, top, kill, netstat, ssh, scp, rsync",
        "Shell scripting": "bash, shebang, if, then, fi, for, while, case, "
                           "variable, function, exit code, pipe, redirect",
        "Python": "def, class, import, lambda, list comprehension, generator, "
                  "decorator, async, await, pip, numpy, pandas, dict, tuple",
        "Kubernetes": "kubectl, pod, deployment, service, namespace, ingress, "
                      "ConfigMap, secret, replica, node, cluster, manifest",
        "Docker/DevOps": "Docker, Dockerfile, image, container, compose, "
                         "volume, registry, build, CI/CD, pipeline, Kubernetes",
        "Terraform": "Terraform, HCL, provider, resource, module, state, plan, "
                     "apply, variable, output",
        "SWIFT": "SWIFT, MT103, MT202, MT940, BIC, IBAN, beneficiary, "
                 "ordering customer, correspondent, settlement, remittance",
        "MT messages": "MT103, MT202, MT940, MT950, field 20, field 32A, "
                       "field 50, field 59, tag, block, narrative",
        "Git": "git, commit, branch, merge, rebase, stash, cherry-pick, "
               "pull request, remote, origin, HEAD, checkout",
        "Selenium": "Selenium, WebDriver, ChromeDriver, findElement, By.id, "
                    "By.xpath, CSS selector, XPath, WebDriverWait, "
                    "ExpectedConditions, explicit wait, implicit wait, "
                    "Page Object Model, Actions, headless, TestNG",
        "TestNG": "TestNG, Test annotation, BeforeMethod, AfterMethod, "
                  "BeforeClass, DataProvider, BeforeSuite, assertion, Assert, "
                  "assertEquals, priority, groups, testng.xml, parallel, "
                  "listener",
        "Maven": "Maven, pom.xml, dependency, artifact, groupId, artifactId, "
                 "plugin, surefire, failsafe, mvn clean, mvn test, mvn install, "
                 "lifecycle, phase, profile, repository, snapshot",
        "Cucumber": "Cucumber, Gherkin, feature, scenario, Given, When, Then, "
                    "And, step definition, glue, runner, tag, scenario outline, "
                    "examples, hooks, Cucumber-JVM",
    },
    "whisper_beam_size": 2,       # higher = more accurate transcript, slower;
    #                               2 is ~2-3x faster than 5 on CPU, near-equal
    #                               accuracy for short technical questions
    "live_beam_size": 1,          # keep live mode fast (short utterances)
    "whisper_vad": False,         # drop non-speech (can clip very short speech)
    "audio_normalize": True,      # boost quiet captures before transcription
    # ---- Speech-to-Text providers ----
    # "local" is the existing faster-whisper Transcriber - offline, unchanged,
    # always available. Each cloud provider below receives the SAME recorded
    # WAV and turns it into the same transcript the app already shows, so the
    # only difference is recognition quality. A provider appears in the STT
    # dropdown only once its api_key is set (restart after editing).
    # "openai" is the generic OpenAI-compatible adapter: point base_url at
    # OpenAI, Groq, Together, or a self-hosted /v1/audio/transcriptions server
    # (a dummy key works for keyless local servers).
    "stt_provider": "local",
    "stt_providers": {
        "openai": {
            "base_url": "https://api.groq.com/openai/v1",
            "model": "whisper-large-v3-turbo",
            "api_key": "",
            "word_timestamps": True,
        },
        "elevenlabs": {
            "api_key": "",
            "model": "scribe_v2",
            "diarize": False,
        },
        "deepgram": {
            "api_key": "",
            "model": "nova-3",
        },
        "assemblyai": {
            "api_key": "",
        },
        "fishaudio": {
            "api_key": "",
        },
    },
    # Fix common Whisper mis-hearings of tech terms (word/phrase -> correct).
    "corrections": {
        "sequel": "SQL", "my sequel": "MySQL", "no sequel": "NoSQL",
        "get hub": "GitHub", "git hub": "GitHub",
        "cube control": "kubectl", "kube control": "kubectl",
        "cubernetes": "Kubernetes", "java script": "JavaScript",
        "type script": "TypeScript", "node js": "Node.js",
        "terra form": "Terraform", "c sharp": "C#", "c plus plus": "C++",
    },
    "context_turns": 3,           # previous Q&A pairs kept for follow-up chat
    "history_max": 20,            # answers kept in the phone History list
    # Log every outgoing LLM request (endpoint, model, params, messages) to
    # voice_answer.log for auditing. The API key is NEVER logged. Off by default.
    "log_requests": False,
    "screenshot_max_chars": 4000,  # cap OCR text sent to the model
    # Which monitor "Screenshot -> Ask" captures: 1 = primary (desktop 1),
    # 2 = second (desktop 2), etc.; 0 = all monitors combined. Also selectable
    # live from the phone / PC window.
    "screenshot_monitor": 1,
    # Mouse mute control: when enabled, a mouse button mutes audio to the
    # model and another unmutes it. When disabled, those buttons behave
    # normally. Button names: left, right, middle, x (side-back), x2 (side-fwd).
    "mouse_control": False,
    "mouse_mute_button": "x",
    "mouse_unmute_button": "x2",
    # Single-button mode: use ONE button (mouse_mute_button) - a single click
    # mutes, a double-click unmutes. When false, two separate buttons are used
    # (mouse_mute_button / mouse_unmute_button).
    "mouse_single_button": False,
    "mouse_double_click_ms": 450,   # max gap between the two clicks of a double
    # Hold the mute button this long to trigger "Screenshot -> Ask" instead of
    # muting. 0 disables the long-press shortcut.
    "mouse_longpress_ms": 700,
    # Passcode required by the phone page's "Kill app" button (stops the app).
    "kill_passcode": "1234",
}


def load_config():
    """Load config.json over the DEFAULT_CONFIG (creating it on first run),
    keep only known keys, and warn about unknown ones (likely typos)."""
    path = os.path.join(BASE_DIR, "config.json")
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                user = json.load(f)
            for k in DEFAULT_CONFIG:
                if k in user:
                    cfg[k] = user[k]
            unknown = [k for k in user if k not in DEFAULT_CONFIG]
            if unknown:
                log.warning("config.json has unknown keys (ignored - typo?): "
                            "%s", ", ".join(unknown))
            log.info("loaded config.json")
        except Exception:  # noqa: BLE001
            log.exception("bad config.json; using defaults")
    else:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_CONFIG, f, indent=2)
            log.info("created default config.json")
        except Exception:  # noqa: BLE001
            log.exception("could not write config.json")
    return cfg


CFG = load_config()

# Environment variables still override config.json if set.
WHISPER_MODEL_SIZE = os.environ.get("VA_WHISPER_MODEL", CFG["whisper_model"])
# Where Whisper runs. "auto" tries the GPU (CUDA) and transparently falls back
# to CPU if the CUDA libraries/GPU aren't available; "cuda"/"cpu" force one.
WHISPER_DEVICE = (os.environ.get("VA_WHISPER_DEVICE")
                  or CFG.get("whisper_device", "auto")).lower()
# Selectable device modes (shown in the UI). "auto" = GPU if available else CPU.
WHISPER_DEVICE_MODES = ["auto", "cuda", "cpu"]
if WHISPER_DEVICE not in WHISPER_DEVICE_MODES:
    WHISPER_DEVICE = "auto"
WHISPER_COMPUTE_CUDA = CFG.get("whisper_compute_cuda", "float16")  # GPU precision
WHISPER_COMPUTE_CPU = CFG.get("whisper_compute_cpu", "int8")       # CPU precision
OLLAMA_URL = os.environ.get("VA_OLLAMA_URL", CFG["ollama_url"])
OLLAMA_MODEL = os.environ.get("VA_OLLAMA_MODEL", CFG["ollama_model"])

SYSTEM_PROMPT = (
    "You are an expert technical assistant. Lead with the answer - no "
    "preamble, and never restate the question. Write explanations in plain "
    "prose (no markdown headings or ** bold **). When you show a command, "
    "code, or SQL, put it in a fenced ```code block``` on its own lines. "
    "When writing code, lead with a clear, fundamental solution that shows the "
    "underlying logic - a simple loop or direct approach - rather than clever "
    "one-liners or unnecessary library/framework machinery. If a more concise "
    "idiomatic shortcut exists (e.g. a stream/LINQ/comprehension one-liner), "
    "you may mention it in a single line after, but do not lead with it unless "
    "the user asks. "
    "Be accurate: if you are unsure, or the answer depends "
    "on specifics you were not given, say so briefly instead of inventing "
    "facts. If a 'Topic context' line is present, answer strictly within "
    "that topic. A question marked as coming from speech recognition may be "
    "slightly garbled or cut off - infer the most likely intended question "
    "and answer it; only if it is truly unintelligible, say briefly what you "
    "understood and what is missing. A question marked as typed is exact - "
    "answer it as written."
)

TOPICS = CFG.get("topics", {"General": ""})
TOPIC_NAMES = list(TOPICS.keys())
DEFAULT_TOPIC = CFG.get("default_topic") or TOPIC_NAMES[0]
if DEFAULT_TOPIC not in TOPICS:
    DEFAULT_TOPIC = TOPIC_NAMES[0]

# Roles group the topics; selecting a role filters the Topic dropdown. Only
# topics that actually exist are kept, so a typo in a role list is harmless.
ROLES = {r: [t for t in tl if t in TOPICS]
         for r, tl in (CFG.get("roles") or {}).items() if tl}
ROLE_NAMES = list(ROLES.keys())
if not ROLE_NAMES:
    ROLES = {"All": TOPIC_NAMES}
    ROLE_NAMES = ["All"]
DEFAULT_ROLE = CFG.get("default_role") or ROLE_NAMES[0]
if DEFAULT_ROLE not in ROLES:
    DEFAULT_ROLE = ROLE_NAMES[0]
if DEFAULT_TOPIC not in ROLES.get(DEFAULT_ROLE, []):
    DEFAULT_TOPIC = (ROLES[DEFAULT_ROLE][0] if ROLES.get(DEFAULT_ROLE)
                     else DEFAULT_TOPIC)

ANSWER_MODES = CFG.get("answer_modes", {"General": ""})
ANSWER_MODE_NAMES = list(ANSWER_MODES.keys())
DEFAULT_ANSWER_MODE = CFG.get("default_answer_mode") or ANSWER_MODE_NAMES[0]
if DEFAULT_ANSWER_MODE not in ANSWER_MODES:
    DEFAULT_ANSWER_MODE = ANSWER_MODE_NAMES[0]
# Per-mode answer-length caps (tokens). Only positive ints are kept; a mode
# absent here falls back to the global MAX_ANSWER_TOKENS.
ANSWER_MODE_TOKENS = {k: int(v) for k, v in
                      (CFG.get("answer_mode_tokens", {}) or {}).items()
                      if str(v).lstrip("-").isdigit() and int(v) > 0}

ENGINE_NAMES = ["offline", "online"]
DEFAULT_ENGINE = CFG.get("engine", "offline")
if DEFAULT_ENGINE not in ENGINE_NAMES:
    DEFAULT_ENGINE = "offline"

# --- Online providers (multi-model) ---------------------------------------- #
# A named set of OpenAI-compatible endpoints (DeepSeek, Kimi/Moonshot, ...).
# The active provider's url/key/model live in the ONLINE_API_* globals below,
# which the online client reads; switching provider just reassigns them.
ONLINE_PROVIDERS = dict(CFG.get("online_providers") or {})
if not ONLINE_PROVIDERS:
    # Back-compat: build a single provider from the legacy flat keys.
    ONLINE_PROVIDERS = {"Online": {
        "api_url": CFG.get("online_api_url", ""),
        "api_key": CFG.get("online_api_key", ""),
        "model": CFG.get("online_model", ""),
    }}
PROVIDER_NAMES = list(ONLINE_PROVIDERS.keys())
ONLINE_PROVIDER = CFG.get("online_provider") or PROVIDER_NAMES[0]
if ONLINE_PROVIDER not in ONLINE_PROVIDERS:
    ONLINE_PROVIDER = PROVIDER_NAMES[0]

# The active provider's url/key/model/temperature. Env vars still override.
ONLINE_API_URL = ONLINE_API_KEY = ONLINE_MODEL = ""
ONLINE_TEMPERATURE = None   # None -> use the global LLM_TEMPERATURE


def apply_provider(name):
    """Point the online client at provider `name` by reassigning the active
    url/key/model (+ optional per-provider temperature) globals. Env vars
    (VA_ONLINE_*) still take precedence. Some models require a fixed
    temperature (e.g. Kimi k3 only allows 1) - set it per provider. Returns the
    resolved name (unchanged if `name` is unknown)."""
    global ONLINE_PROVIDER, ONLINE_API_URL, ONLINE_API_KEY, ONLINE_MODEL
    global ONLINE_TEMPERATURE
    if name not in ONLINE_PROVIDERS:
        name = ONLINE_PROVIDER
    p = ONLINE_PROVIDERS.get(name, {})
    ONLINE_PROVIDER = name
    ONLINE_API_URL = os.environ.get("VA_ONLINE_URL", p.get("api_url", ""))
    ONLINE_API_KEY = os.environ.get("VA_ONLINE_KEY", p.get("api_key", ""))
    ONLINE_MODEL = os.environ.get("VA_ONLINE_MODEL", p.get("model", ""))
    # A per-provider "temperature" (number) overrides the global default; omit
    # it to use LLM_TEMPERATURE.
    t = p.get("temperature")
    ONLINE_TEMPERATURE = float(t) if isinstance(t, (int, float)) else None
    return name


apply_provider(ONLINE_PROVIDER)   # set the initial active provider

# Race mode: `race_providers` lists providers to query at once, showing the
# fastest to answer. When 2+ valid ones are configured, a "Fastest" choice is
# offered in the Model dropdown (alongside the individual providers).
RACE_SENTINEL = "Fastest (race)"  # the dropdown label that means "race them"
RACE_PROVIDERS = [n for n in (CFG.get("race_providers") or [])
                  if n in ONLINE_PROVIDERS]
# What the Model dropdown offers: each provider, plus the race option if usable.
PROVIDER_CHOICES = list(PROVIDER_NAMES)
if len(RACE_PROVIDERS) >= 2:
    PROVIDER_CHOICES.append(RACE_SENTINEL)

LIVE_THRESHOLD = int(CFG.get("live_threshold", 500))
LIVE_SILENCE_MS = int(CFG.get("live_silence_ms", 1000))
LIVE_MIN_MS = int(CFG.get("live_min_ms", 500))
LIVE_MAX_MS = int(CFG.get("live_max_ms", 7000))
# Mute-to-send: when True, live mode does NOT auto-answer on silence gaps or the
# max-length timer. Instead the whole spoken segment is sent only when you MUTE
# (unmute = start listening, mute = end the question -> send). A hard safety cap
# still flushes so the buffer can't grow forever if you never mute.
LIVE_MUTE_TO_SEND = bool(CFG.get("live_mute_to_send", False))
LIVE_MUTE_MAX_MS = int(CFG.get("live_mute_max_ms", 120000))  # 2 min safety cap
# Silero VAD: use a neural voice-activity detector (instead of a raw loudness
# threshold) to decide where an utterance starts/ends in live mode - more
# precise boundaries, fewer merged questions, and non-speech noise ignored.
# Falls back to the loudness gate if the model/onnxruntime isn't available.
LIVE_VAD = bool(CFG.get("live_vad", True))
LIVE_VAD_THRESHOLD = float(CFG.get("live_vad_threshold", 0.5))
VAD_MODEL_PATH = os.path.join(BASE_DIR, "silero_vad.onnx")

OLLAMA_KEEP_ALIVE = str(CFG.get("ollama_keep_alive", "30m"))
MAX_ANSWER_TOKENS = int(CFG.get("max_answer_tokens", 0) or 0)
LLM_TEMPERATURE = float(CFG.get("llm_temperature", 0.3))
# Stall watchdog for the online APIs: a read that delivers nothing for this
# long is a dead/queued provider, not a slow answer - abort and recover
# instead of leaving the app stuck in 'processing' for minutes.
LLM_STALL_SECS = float(CFG.get("llm_stall_secs", 30) or 30)
LLM_TOTAL_SECS = 300.0            # absolute cap for one answer, even trickling
LLM_CONNECT_SECS = 15.0           # cap for establishing the connection
# Hot-standby window for race mode: losers keep streaming for
# this long after the first token so a winner that dies instantly
# can be replaced. STALL_MARK identifies stall messages.
RACE_CONFIRM_SECS = 12.0
STALL_MARK = "stopped responding"
WHISPER_LANGUAGE = (CFG.get("whisper_language") or "").strip() or None
# Convert non-Latin transcripts (Hinglish spoken -> Devanagari output) into
# natural English before they reach the screen or the answer pipeline.
STT_ALWAYS_ENGLISH = bool(CFG.get("stt_always_english", True))
WHISPER_VOCAB = (CFG.get("whisper_vocab") or "").strip() or None
WHISPER_BEAM = max(1, int(CFG.get("whisper_beam_size", 5)))
LIVE_BEAM = max(1, int(CFG.get("live_beam_size", 1)))
TOPIC_VOCAB = CFG.get("topic_vocab") or {}
WHISPER_VAD = bool(CFG.get("whisper_vad", False))
AUDIO_NORMALIZE = bool(CFG.get("audio_normalize", True))
# Precompiled whole-word/phrase corrections for common tech mis-hearings.
_CORRECTIONS = [
    (re.compile(r"\b" + re.escape(k) + r"\b", re.IGNORECASE), v)
    for k, v in (CFG.get("corrections") or {}).items()
]
CONTEXT_TURNS = max(0, int(CFG.get("context_turns", 3)))
HISTORY_MAX = max(0, int(CFG.get("history_max", 20)))
LOG_REQUESTS = bool(CFG.get("log_requests", False))
SCREENSHOT_MAX_CHARS = max(200, int(CFG.get("screenshot_max_chars", 4000)))
SCREENSHOT_MONITOR = int(CFG.get("screenshot_monitor", 1))

# --- Speech-to-Text provider layer ----------------------------------------- #
# The local Transcriber (faster-whisper) stays exactly as it is; cloud STT
# providers are adapters around it. See the STTProvider class below.

STT_PROVIDERS = dict(CFG.get("stt_providers") or {})
STT_PROVIDER_DEFAULT = (CFG.get("stt_provider") or "local").lower()


def stt_available_providers():
    """['local'] plus every configured cloud STT provider that has an api_key.
    A provider without a key never appears in the dropdown (its requests would
    just fail), so switching STT needs nothing more than pasting a key."""
    names = ["local"]
    for name, p in (STT_PROVIDERS or {}).items():
        if not isinstance(p, dict):
            continue
        if str(p.get("api_key", "")).strip():
            # self-hosted openai-compatible servers may need no key: a
            # placeholder key in config still counts as "configured".
            names.append(name)
    return names


def _detect_monitor_count():
    """Number of physical monitors, for the 'Screenshot -> Ask' picker. mss
    lists monitors with index 0 = the combined virtual screen and 1..N = the
    real displays, so the count is len(monitors) - 1. Returns 1 if mss is
    missing or the query fails (so the feature still works on one screen)."""
    if _mss is None:
        return 1
    try:
        with _mss.mss() as s:
            return max(1, len(s.monitors) - 1)   # index 0 is the virtual union
    except Exception:  # noqa: BLE001
        return 1


MONITOR_COUNT = _detect_monitor_count()
if not (0 <= SCREENSHOT_MONITOR <= MONITOR_COUNT):
    SCREENSHOT_MONITOR = 1

MOUSE_CONTROL_DEFAULT = bool(CFG.get("mouse_control", False))
MOUSE_MUTE_BTN = str(CFG.get("mouse_mute_button", "x"))
MOUSE_UNMUTE_BTN = str(CFG.get("mouse_unmute_button", "x2"))
MOUSE_SINGLE_BUTTON = bool(CFG.get("mouse_single_button", False))
MOUSE_DOUBLE_MS = int(CFG.get("mouse_double_click_ms", 450))
MOUSE_LONGPRESS_MS = max(0, int(CFG.get("mouse_longpress_ms", 700)))
# Passcode required by the phone page's "Kill app" button (stops the app).
KILL_PASSCODE = str(CFG.get("kill_passcode", "1234") or "1234")

VOICE_KEY = os.environ.get("VA_VOICE_KEY", CFG["voice_key"])
TEXT_KEY = os.environ.get("VA_TEXT_KEY", CFG["text_key"])
HOLD_SECONDS = float(os.environ.get("VA_HOLD_SECONDS", CFG["hold_seconds"]))
ENTERS_TO_SEND = max(1, int(CFG["enters_to_send"]))
# Two quick presses of the voice key (Right Ctrl) within this window focus the
# ask/text bar instead of arming the hold-to-record timer - a keyboard route
# into typing when clicking the bar is awkward. Single taps stay inert.
VOICE_DOUBLE_TAP_S = 0.5

HOTKEY_TOGGLE = os.environ.get("VA_HOTKEY", CFG["hotkey_toggle"])
HOTKEY_QUIT = os.environ.get("VA_HOTKEY_QUIT", CFG["hotkey_quit"])
# Show/hide the PC window at any time (handy when started hidden).
HOTKEY_SHOW = os.environ.get("VA_HOTKEY_SHOW",
                             CFG.get("hotkey_show", "ctrl+alt+w"))
# Background mode: no visible window and no console. Enabled only when the
# user opts in - via `--hidden` on the command line or "start_hidden": true
# in config.json. Everything else behaves exactly the same.
START_HIDDEN = "--hidden" in sys.argv or bool(CFG.get("start_hidden", False))
START_GUI = "--gui" in sys.argv
START_PREMIUM = "--premium" in sys.argv
WEB_PORT = int(os.environ.get("VA_WEB_PORT", CFG["web_port"]))

# --------------------------------------------------------------------------- #


def find_loopback_device(pa):
    """Return the loopback device for the current default output."""
    wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    default_out = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
    for info in pa.get_loopback_device_info_generator():
        if default_out["name"] in info["name"]:
            return info
    for info in pa.get_loopback_device_info_generator():
        return info
    raise RuntimeError("No WASAPI loopback device found.")


def downmix_for_whisper(raw, channels, rate):
    """Convert interleaved int16 audio to mono 16 kHz.

    Whisper works on mono 16 kHz internally; doing the conversion here (cheap
    numpy ops) is much faster than handing it stereo 48 kHz to resample.
    """
    if np is None:
        return raw, channels, rate
    arr = np.frombuffer(raw, dtype=np.int16)
    if not arr.size:
        return raw, channels, rate
    if channels > 1:
        n = (arr.size // channels) * channels
        arr = arr[:n].reshape(-1, channels).mean(axis=1)
    arr = arr.astype(np.float32)
    if rate != 16000:
        dur = arr.size / max(rate, 1)
        n_out = max(int(dur * 16000), 1)
        x_old = np.linspace(0.0, dur, num=arr.size, endpoint=False)
        x_new = np.linspace(0.0, dur, num=n_out, endpoint=False)
        arr = np.interp(x_new, x_old, arr)
    arr = np.clip(arr, -32768, 32767).astype(np.int16)
    return arr.tobytes(), 1, 16000


class AudioRecorder:
    """Records Windows system audio via the default WASAPI loopback device."""

    def __init__(self):
        """Create the PyAudio host and pick the loopback device up front (so
        errors surface at startup). Recording state + the last clip's peak
        loudness and duration are tracked for the capture display."""
        self._pa = pyaudio.PyAudio()
        self._frames = []            # captured PCM chunks for the current clip
        self._stream = None
        self._recording = False
        self.last_peak = None        # loudest sample of the last clip (0-32767)
        self.last_secs = 0           # duration of the last clip, seconds
        self._device = self._get_loopback_device()

    def _get_loopback_device(self):
        """Find the WASAPI loopback device that matches the current default
        speaker (so we record whatever the PC is playing), else the first one."""
        try:
            wasapi = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        except OSError:
            raise RuntimeError("WASAPI is not available on this system.")
        default_out = self._pa.get_device_info_by_index(
            wasapi["defaultOutputDevice"]
        )
        for info in self._pa.get_loopback_device_info_generator():
            if default_out["name"] in info["name"]:
                return info
        for info in self._pa.get_loopback_device_info_generator():
            return info
        raise RuntimeError("No WASAPI loopback device found.")

    @property
    def device_name(self):
        """Human-readable name of the loopback device being captured."""
        return self._device["name"]

    def start(self, attempts=3):
        """Open the loopback stream and begin buffering frames. Retries the
        intermittent WASAPI -9999 error (recreating PyAudio between tries)."""
        if self._recording:
            return
        # WASAPI needs COM on the opening thread; harmless if already set (this
        # may be called from a keyboard/timer thread that has none).
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0)
        except Exception:  # noqa: BLE001
            pass
        # Re-select current default output so switching devices needs no restart.
        try:
            self._device = self._get_loopback_device()
            log.info("capturing from: %s", self._device["name"])
        except Exception:  # noqa: BLE001
            log.exception("could not re-select loopback device")
        self._frames = []
        # Retry on the intermittent WASAPI -9999 'Unanticipated host error';
        # recreating PyAudio usually clears it.
        last_err = None
        for i in range(attempts):
            try:
                # Read channels/rate from the *current* device each attempt, in
                # case the default output changed between retries.
                self._channels = int(self._device["maxInputChannels"])
                self._rate = int(self._device["defaultSampleRate"])
                self._stream = self._pa.open(
                    format=pyaudio.paInt16,
                    channels=self._channels,
                    rate=self._rate,
                    frames_per_buffer=1024,
                    input=True,
                    input_device_index=self._device["index"],
                    stream_callback=self._callback,
                )
                self._stream.start_stream()
                self._recording = True
                return
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.warning("audio open attempt %d/%d failed: %s",
                            i + 1, attempts, e)
                try:
                    self._pa.terminate()
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.4)
                self._pa = pyaudio.PyAudio()
                try:
                    self._device = self._get_loopback_device()
                except Exception:  # noqa: BLE001
                    pass
        raise last_err if last_err else RuntimeError("audio open failed")

    def _callback(self, in_data, frame_count, time_info, status):
        """PortAudio callback (audio thread): buffer each incoming PCM chunk
        while recording. Returns paContinue to keep the stream running."""
        if self._recording:
            self._frames.append(in_data)
        return (in_data, pyaudio.paContinue)

    def stop(self):
        """Stop recording; measure the peak/duration, downmix to mono 16 kHz,
        normalize, and write a WAV. Returns the path (or None if no audio)."""
        if not self._recording:
            return None
        self._recording = False
        if self._stream is not None:
            self._stream.stop_stream()
            self._stream.close()
            self._stream = None
        if not self._frames:
            log.info("stop: 0 frames captured")
            return None
        raw = b"".join(self._frames)
        ch, rate = self._channels, self._rate
        try:
            arr = np.frombuffer(raw, dtype=np.int16)
            self.last_peak = int(np.abs(arr).max()) if arr.size else 0
            self.last_secs = (arr.size / max(ch, 1)) / max(rate, 1)
            log.info("captured %.1fs, peak %d/32767", self.last_secs,
                     self.last_peak)
        except Exception:  # noqa: BLE001
            self.last_peak = None
        raw, ch, rate = downmix_for_whisper(raw, ch, rate)
        raw = normalize_pcm(raw)
        path = os.path.join(
            tempfile.gettempdir(), f"voice_answer_{int(time.time())}.wav"
        )
        with wave.open(path, "wb") as wf:
            wf.setnchannels(ch)
            wf.setsampwidth(self._pa.get_sample_size(pyaudio.paInt16))
            wf.setframerate(rate)
            wf.writeframes(raw)
        return path

    def close(self):
        """Release the audio stream and the PyAudio host (called on shutdown)."""
        if self._stream is not None:
            self._stream.close()
        self._pa.terminate()


# Phrases Whisper commonly hallucinates on silence/noise/music. If the whole
# transcript is just one of these, treat it as empty rather than asking the
# LLM about it.
_JUNK_TRANSCRIPTS = {
    "you", "bye", "so", "the", "thank you", "thanks for watching",
    "thank you for watching", "thanks for listening", "please subscribe",
    "subscribe", "like and subscribe", "see you next time",
    "see you in the next video",
}


def clean_transcript(text):
    """Normalize whitespace; drop transcripts that are pure Whisper noise."""
    text = " ".join(text.split())
    if text.lower().strip(" .!?,") in _JUNK_TRANSCRIPTS:
        return ""
    return text


def reject_hallucination(text):
    """Drop the repetition loops STT models fall into on silence/noise (the
    classic endless "no no no"). Real speech never repeats a single word to
    the exclusion of everything else, so a transcript that is one word
    repeated end-to-end, or dominated by one repeated word, is a
    hallucination - treat it as empty, like the local path's per-segment
    no-speech filter already does. Cloud providers only return text (no
    per-segment confidence), so the pattern has to be detected in text."""
    if not text:
        return text
    words = re.findall(r"[a-z']+", text.lower())
    if len(words) < 8:              # too short to be a repetition loop
        return text
    counts = {}
    for w in words:
        counts[w] = counts.get(w, 0) + 1
    top, n = max(counts.items(), key=lambda kv: kv[1])
    if n == len(words) or (n >= 8 and n >= len(words) * 0.5):
        return ""
    return text


def merge_segments(segments):
    """Join Whisper segments, dropping likely-hallucinated ones and
    collapsing the repetition loops Whisper falls into on noisy audio."""
    parts = []
    prev = ""
    for seg in segments:
        t = (getattr(seg, "text", "") or "").strip()
        if not t:
            continue
        # High no-speech probability + low confidence = invented from noise.
        if (getattr(seg, "no_speech_prob", 0.0) > 0.6
                and getattr(seg, "avg_logprob", 0.0) < -1.0):
            continue
        if t.lower() == prev.lower():  # repetition loop
            continue
        parts.append(t)
        prev = t
    return clean_transcript(" ".join(parts))


def apply_corrections(text):
    """Fix common Whisper mis-hearings of tech terms (whole-word, case-
    insensitive), e.g. 'sequel' -> 'SQL', 'get hub' -> 'GitHub'."""
    for pat, val in _CORRECTIONS:
        text = pat.sub(val, text)
    return text


def normalize_pcm(raw, target=0.95, floor=250, max_gain=8.0):
    """Boost quiet mono int16 audio toward a target peak so Whisper hears it
    better. Leaves silence/noise (below `floor`) and already-loud audio alone,
    and caps the gain so background hiss isn't blown up."""
    if np is None or not AUDIO_NORMALIZE or not raw:
        return raw
    arr = np.frombuffer(raw, dtype=np.int16)
    if not arr.size:
        return raw
    peak = int(np.abs(arr).max())
    tgt = target * 32767
    if peak < floor or peak >= tgt:
        return raw
    gain = min(tgt / peak, max_gain)
    out = np.clip(arr.astype(np.float32) * gain, -32768, 32767).astype(np.int16)
    return out.tobytes()


class Transcriber:
    """Wraps a faster-whisper model. transcribe() takes a WAV path and returns
    cleaned, corrected text. One instance is created at startup and reused for
    both voice mode and live mode."""

    def __init__(self, model_size=WHISPER_MODEL_SIZE, device=None):
        """Load the faster-whisper model once (slow) for reuse. Tries the GPU
        first when configured (much faster), and transparently falls back to
        CPU+int8 if CUDA isn't usable - so the app always starts. `device`
        ('auto'/'cuda'/'cpu') overrides the configured default, for the in-app
        device switch."""
        self.device = "cpu"
        self.model = self._load(model_size, device or WHISPER_DEVICE)

    def _load(self, model_size, want):
        """Build the model on the requested device (`want`: auto/cuda/cpu).
        'auto'/'cuda' try CUDA (float16) first; any failure - including the
        common missing-cuBLAS/cuDNN DLL, which only shows up at inference time -
        falls back to CPU. 'cpu' skips the GPU entirely. Each candidate is
        validated with a tiny real decode so a broken GPU can't slip through and
        crash later."""
        candidates = []
        if want in ("auto", "cuda"):
            candidates.append(("cuda", WHISPER_COMPUTE_CUDA))
        candidates.append(("cpu", WHISPER_COMPUTE_CPU))
        last = None
        for device, compute in candidates:
            try:
                model = WhisperModel(model_size, device=device,
                                     compute_type=compute)
                if np is not None:   # validate: a real decode loads CUDA libs
                    segs, _ = model.transcribe(
                        np.zeros(8000, dtype=np.float32), beam_size=1,
                        language=WHISPER_LANGUAGE, vad_filter=False,
                        condition_on_previous_text=False)
                    for _ in segs:
                        pass
                self.device = device
                log.info("whisper '%s' on %s (%s)", model_size, device, compute)
                return model
            except Exception as e:  # noqa: BLE001
                last = e
                log.warning("whisper load on %s failed (%s); trying next",
                            device, str(e)[:120])
        raise last if last else RuntimeError("whisper failed to load")

    def warmup(self):
        """Run one throwaway decode on silence at startup. The very first real
        transcription otherwise pays a one-time cost (kernel/model allocation),
        which shows up as a slow first answer. Doing it here moves that cost to
        load time, so the user's first question is as fast as the rest."""
        try:
            if np is None:
                return
            silence = np.zeros(8000, dtype=np.float32)  # 0.5s at 16 kHz
            segs, _ = self.model.transcribe(
                silence, beam_size=1, language=WHISPER_LANGUAGE,
                vad_filter=False, condition_on_previous_text=False)
            for _ in segs:   # segments are lazy; iterate to force the decode
                pass
            log.info("whisper warmed up")
        except Exception:  # noqa: BLE001 - warmup is best-effort, never fatal
            log.exception("whisper warmup skipped")

    def transcribe(self, wav_path, beam_size=None, vocab=None):
        """WAV file -> text. Forces the language, biases the decoder with the
        vocab hint, drops likely hallucinations, then applies the mis-hearing
        corrections. `beam_size` lets live mode decode faster than voice mode."""
        segments, info = self.model.transcribe(
            wav_path,
            vad_filter=WHISPER_VAD,
            beam_size=beam_size or WHISPER_BEAM,   # higher = more accurate
            language=WHISPER_LANGUAGE,             # skip language detection
            # Bias the decoder toward our tech vocabulary. `hotwords` is the
            # purpose-built keyword-boosting knob: unlike initial_prompt it
            # applies to the WHOLE utterance (not just the first 30s window), so
            # terms like XML / Mockito / pom.xml are recognised throughout.
            hotwords=vocab or WHISPER_VOCAB,
            condition_on_previous_text=False,      # avoid hallucination drift
            compression_ratio_threshold=2.4,       # drop gibberish
            log_prob_threshold=-1.0,
            no_speech_threshold=0.6,
        )
        text = apply_corrections(merge_segments(segments))
        log.info("whisper lang=%s beam=%s -> %d chars",
                 getattr(info, "language", "?"), beam_size or WHISPER_BEAM,
                 len(text))
        return text


# ------------------------- STT provider layer ------------------------------- #
#
# A thin, accuracy-focused abstraction over the existing local Transcriber:
# every provider receives the SAME recorded WAV and returns the same
# TranscriptResult, so the rest of the app (controller, UIs, phone page) does
# not know or care which engine ran. The local faster-whisper path is wrapped
# as-is - its code above is untouched and remains the offline default.
#
# Adding a provider later:
#   1. subclass STTProvider, implement transcribe(wav_path, options)
#   2. register it in STT_PROVIDER_CLASSES / a config entry
#   3. it appears in the STT dropdown (when configured) - nothing else changes.


class STTError(Exception):
    """A provider failure, already phrased for the user (shown as the answer
    on the phone/PC; the recording is kept so nothing is lost)."""

    def __init__(self, message, provider=None, status=None):
        super().__init__(message)
        self.provider = provider
        self.status = status


class TranscriptResult:
    """What every STT provider returns. `text` is the only required field -
    everything else is filled when the provider supplies it and left as None
    otherwise (missing capabilities never break the app)."""

    def __init__(self, text, provider=None, language=None, duration=None,
                 words=None, segments=None, speakers=None, confidence=None,
                 metadata=None):
        self.text = text or ""
        self.provider = provider          # 'local' | 'elevenlabs' | ...
        self.language = language          # detected/forced language code
        self.duration = duration          # audio duration, seconds
        self.words = words                # [{'text','start','end','speaker'?}]
        self.segments = segments          # [{'text','start','end'}]
        self.speakers = speakers          # ['speaker_0', ...] when diarized
        self.confidence = confidence      # 0..1 when the API reports one
        self.metadata = metadata or {}     # provider-specific extras

    def __repr__(self):  # pragma: no cover - debug aid
        return (f"<TranscriptResult {self.provider!r} {len(self.text)} chars, "
                f"{len(self.words or [])} words>")


class STTProvider:
    """Base class for speech-to-text providers. Subclasses implement
    transcribe() and return a TranscriptResult; they raise STTError with a
    user-ready message for anything that fails (bad key, network, rate limit,
    unexpected response...). Providers must be stateless across calls."""

    #: capabilities advertised to the UI (all optional)
    capabilities = ()

    name = "base"

    def transcribe(self, wav_path, options=None):
        """wav_path: the app's mono 16 kHz WAV (the existing recording
        pipeline's output). options: dict with 'vocab' (the existing
        hotwords hint), 'language', 'beam_size'. Return TranscriptResult."""
        raise NotImplementedError


class LocalSTTProvider(STTProvider):
    """The existing local faster-whisper Transcriber, wrapped unchanged.
    Offline, no key, same vocab/hotwords behavior as before - including the
    hallucination filtering and the mis-hearing corrections map."""

    name = "local"
    capabilities = ("vocabulary", "batch", "language")

    def __init__(self, transcriber):
        self.transcriber = transcriber   # the shared Transcriber instance

    def transcribe(self, wav_path, options=None):
        options = options or {}
        text = self.transcriber.transcribe(
            wav_path,
            beam_size=options.get("beam_size"),
            vocab=options.get("vocab"))
        return TranscriptResult(text, provider=self.name)


def _stt_word_count_check(payload, provider):
    """Common guard: a 200 response with no usable text is an empty
    transcription, not a crash - phrase it for the user."""
    text = str(payload.get("text") or "").strip()
    if not text:
        raise STTError(f"{provider}: the audio was transcribed as empty - "
                       "no speech was recognized. Try again or use another "
                       "STT provider.", provider=provider)
    return text


class OpenAICompatSTTProvider(STTProvider):
    """Generic adapter for every OpenAI-compatible /audio/transcriptions
    endpoint: OpenAI, Groq (whisper-large-v3(-turbo)), Together AI, or a
    self-hosted server. Verified request: multipart file + model (+ language,
    prompt, response_format=verbose_json, timestamp_granularities[])."""

    name = "openai"
    capabilities = ("batch", "word_timestamps", "segment_timestamps",
                    "language", "vocabulary")

    def __init__(self, cfg):
        self.base_url = str(cfg.get("base_url", "")).rstrip("/")
        self.model = str(cfg.get("model", ""))
        self.api_key = str(cfg.get("api_key", ""))
        self.word_timestamps = bool(cfg.get("word_timestamps", True))

    def transcribe(self, wav_path, options=None):
        if not self.base_url or not self.model:
            raise STTError("OpenAI-compatible STT: set base_url and model "
                           "in config.json (stt_providers.openai).",
                           provider=self.name)
        options = options or {}
        with open(wav_path, "rb") as f:
            files = {"file": ("clip.wav", f, "audio/wav")}
            data = {"model": self.model, "response_format": "verbose_json"}
            if options.get("language"):
                data["language"] = options["language"]
            if options.get("vocab"):
                # The OpenAI prompt is limited to 224 tokens; keep the hint
                # short so it biases recognition without filling the budget.
                hint = ", ".join(options["vocab"].split(","))[:800]
                data["prompt"] = f"Technical terms: {hint}"
            if self.word_timestamps:
                data["timestamp_granularities[]"] = "word"
            url = f"{self.base_url}/audio/transcriptions"
            headers = ({"Authorization": f"Bearer {self.api_key}"}
                       if self.api_key else {})
            try:
                resp = HTTP.post(url, files=files, data=data,
                                 headers=headers, timeout=180)
            except requests.exceptions.Timeout:
                raise STTError("OpenAI-compatible STT timed out.", self.name)
            except requests.exceptions.ConnectionError:
                raise STTError("OpenAI-compatible STT: could not reach "
                               f"{self.base_url} - check the base_url or your "
                               "connection.", self.name)
        if resp.status_code == 401:
            raise STTError("OpenAI-compatible STT: API key rejected "
                           "(HTTP 401). Check stt_providers.openai.api_key.",
                           self.name, 401)
        if resp.status_code == 429:
            raise STTError("OpenAI-compatible STT: rate limited (HTTP 429) - "
                           "wait a moment and try again.", self.name, 429)
        if resp.status_code >= 400:
            raise STTError(f"OpenAI-compatible STT error HTTP "
                           f"{resp.status_code}: {resp.text[:200]}",
                           self.name, resp.status_code)
        try:
            payload = resp.json()
        except ValueError:
            raise STTError("OpenAI-compatible STT: unexpected non-JSON "
                           f"response: {resp.text[:200]}", self.name)
        text = _stt_word_count_check(payload, "STT")
        words = [
            {"text": w.get("word", w.get("text", "")),
             "start": w.get("start"), "end": w.get("end")}
            for w in (payload.get("words") or [])
            if w.get("word") or w.get("text")]
        segments = [
            {"text": s.get("text", "").strip(),
             "start": s.get("start"), "end": s.get("end")}
            for s in (payload.get("segments") or []) if s.get("text")]
        return TranscriptResult(
            text, provider=self.name, language=payload.get("language"),
            duration=payload.get("duration"), words=words or None,
            segments=segments or None,
            metadata={"model": self.model, "base_url": self.base_url})


class ElevenLabsSTTProvider(STTProvider):
    """ElevenLabs Scribe (POST /v1/speech-to-text, xi-api-key). Verified:
    multipart file + model_id (+ language_code, diarize,
    timestamps_granularity=word, keyterms); response words carry speaker_id
    and start/end. Keyterms are Scribe's equivalent of the app's vocab."""

    name = "elevenlabs"
    capabilities = ("batch", "word_timestamps", "speakers", "language",
                    "vocabulary", "audio_events")

    def __init__(self, cfg):
        self.api_key = str(cfg.get("api_key", ""))
        self.model = str(cfg.get("model", "") or "scribe_v2")
        self.diarize = bool(cfg.get("diarize", False))
        # base_url defaults to the public API; override for the regional
        # servers (api.us.elevenlabs.io, api.eu.residency.elevenlabs.io, ...).
        self.base_url = str(cfg.get("base_url", "") or
                             "https://api.elevenlabs.io").rstrip("/")

    def transcribe(self, wav_path, options=None):
        if not self.api_key:
            raise STTError("ElevenLabs STT: set stt_providers.elevenlabs."
                           "api_key in config.json.", self.name)
        options = options or {}
        with open(wav_path, "rb") as f:
            files = {"file": ("clip.wav", f, "audio/wav")}
            data = {"model_id": self.model,
                    "timestamps_granularity": "word"}
            if options.get("language"):
                data["language_code"] = options["language"]
            if self.diarize:
                data["diarize"] = "true"
            vocab = options.get("vocab")
            if vocab:
                # Scribe accepts up to 1000 keyterms; reuse the app's hint.
                terms = [t.strip() for t in vocab.split(",") if t.strip()]
                for i, term in enumerate(terms[:999]):
                    data[f"keyterms[{i}]"] = term[:49]
            headers = {"xi-api-key": self.api_key}
            try:
                resp = HTTP.post(f"{self.base_url}/v1/speech-to-text",
                                 files=files, data=data, headers=headers,
                                 timeout=180)
            except requests.exceptions.Timeout:
                raise STTError("ElevenLabs STT timed out.", self.name)
            except requests.exceptions.ConnectionError:
                raise STTError("ElevenLabs STT: could not reach "
                               f"{self.base_url} - check your connection.",
                               self.name)
        if resp.status_code == 401:
            raise STTError("ElevenLabs STT: API key rejected (HTTP 401).",
                           self.name, 401)
        if resp.status_code == 429:
            raise STTError("ElevenLabs STT: rate limited (HTTP 429).",
                           self.name, 429)
        if resp.status_code >= 400:
            raise STTError(f"ElevenLabs STT error HTTP {resp.status_code}: "
                           f"{resp.text[:200]}", self.name, resp.status_code)
        try:
            payload = resp.json()
        except ValueError:
            raise STTError("ElevenLabs STT: unexpected non-JSON response: "
                           f"{resp.text[:200]}", self.name)
        text = _stt_word_count_check(payload, "ElevenLabs STT")
        words = []
        speakers = []
        for w in (payload.get("words") or []):
            if w.get("type") not in ("word", None):
                continue     # skip 'spacing' and 'audio_event' markers
            entry = {"text": w.get("text", ""),
                     "start": w.get("start"), "end": w.get("end")}
            spk = w.get("speaker_id")
            if spk:
                entry["speaker"] = spk
                if spk not in speakers:
                    speakers.append(spk)
            words.append(entry)
        return TranscriptResult(
            text, provider=self.name, language=payload.get("language_code"),
            words=words or None, speakers=speakers or None,
            confidence=payload.get("language_probability"),
            metadata={"model": self.model})


class DeepgramSTTProvider(STTProvider):
    """Deepgram pre-recorded (POST /v1/listen, Authorization: Token ...).
    Verified: raw audio/wav body, query model=nova-3, smart_format, keywords
    (Deepgram's vocab equivalent); response results.channels[].alternatives[]
    with words (start/end/word/speaker) and confidence."""

    name = "deepgram"
    capabilities = ("batch", "word_timestamps", "speakers", "language",
                    "vocabulary", "smart_format")

    def __init__(self, cfg):
        self.api_key = str(cfg.get("api_key", ""))
        self.model = str(cfg.get("model", "") or "nova-3")
        self.base_url = str(cfg.get("base_url", "") or
                            "https://api.deepgram.com").rstrip("/")

    def transcribe(self, wav_path, options=None):
        if not self.api_key:
            raise STTError("Deepgram STT: set stt_providers.deepgram.api_key "
                           "in config.json.", self.name)
        options = options or {}
        params = {"model": self.model, "smart_format": "true",
                  "punctuate": "true"}
        if options.get("language"):
            params["language"] = options["language"]
        else:
            params["language"] = "multi"     # auto-detect across languages
        vocab = options.get("vocab")
        if vocab:
            terms = [t.strip() for t in vocab.split(",") if t.strip()]
            for i, term in enumerate(terms[:99]):
                params[f"keywords[{i}]"] = term[:64]
        headers = {"Authorization": f"Token {self.api_key}",
                   "Content-Type": "audio/wav"}
        with open(wav_path, "rb") as f:
            try:
                resp = HTTP.post(f"{self.base_url}/v1/listen",
                                 params=params, data=f, headers=headers,
                                 timeout=180)
            except requests.exceptions.Timeout:
                raise STTError("Deepgram STT timed out.", self.name)
            except requests.exceptions.ConnectionError:
                raise STTError("Deepgram STT: could not reach "
                               f"{self.base_url} - check your connection.",
                               self.name)
        if resp.status_code == 401:
            raise STTError("Deepgram STT: API key rejected (HTTP 401).",
                           self.name, 401)
        if resp.status_code == 429:
            raise STTError("Deepgram STT: rate limited (HTTP 429) or "
                           "concurrency exceeded.", self.name, 429)
        if resp.status_code >= 400:
            raise STTError(f"Deepgram STT error HTTP {resp.status_code}: "
                           f"{resp.text[:200]}", self.name, resp.status_code)
        try:
            payload = resp.json()
        except ValueError:
            raise STTError("Deepgram STT: unexpected non-JSON response: "
                           f"{resp.text[:200]}", self.name)
        try:
            channel = payload["results"]["channels"][0]
            alt = channel["alternatives"][0]
        except (KeyError, IndexError, TypeError):
            raise STTError("Deepgram STT: unexpected response shape - "
                           f"{str(payload)[:200]}", self.name)
        text = str(alt.get("transcript") or "").strip()
        if not text:
            raise STTError("Deepgram STT: the audio was transcribed as "
                           "empty - no speech recognized.", self.name)
        words = []
        speakers = []
        for w in (alt.get("words") or []):
            entry = {"text": w.get("word", ""),
                     "start": w.get("start"), "end": w.get("end")}
            spk = w.get("speaker")
            if spk is not None:
                entry["speaker"] = spk
                if spk not in speakers:
                    speakers.append(spk)
            words.append(entry)
        return TranscriptResult(
            text, provider=self.name, language=payload.get("metadata",
                                                           {}).get(
                                                               "language"),
            duration=(payload.get("metadata", {}).get("duration")),
            words=words or None, speakers=speakers or None,
            confidence=alt.get("confidence"),
            metadata={"model": self.model})


class AssemblyAISTTProvider(STTProvider):
    """AssemblyAI v2 (upload -> create transcript -> poll). Verified:
    POST /v2/upload then POST /v2/transcript {audio_url, speaker_labels,
    word_boost} then poll GET /v2/transcript/{id} until completed; words
    carry start/end (ms) and speaker labels."""

    name = "assemblyai"
    capabilities = ("batch", "word_timestamps", "speakers", "language",
                    "vocabulary")

    def __init__(self, cfg):
        self.api_key = str(cfg.get("api_key", ""))
        self.base_url = str(cfg.get("base_url", "") or
                            "https://api.assemblyai.com").rstrip("/")

    def _headers(self):
        return {"authorization": self.api_key}

    def _post(self, url, **kw):
        """POST with the auth header merged in (kw may carry its own headers,
        e.g. the upload's content-type - merge rather than pass twice)."""
        headers = {**self._headers(), **(kw.pop("headers", None) or {})}
        try:
            return HTTP.post(url, headers=headers, timeout=180, **kw)
        except requests.exceptions.Timeout:
            raise STTError("AssemblyAI STT timed out.", self.name)
        except requests.exceptions.ConnectionError:
            raise STTError("AssemblyAI STT: could not reach "
                           "api.assemblyai.com - check your connection.",
                           self.name)

    def transcribe(self, wav_path, options=None):
        if not self.api_key:
            raise STTError("AssemblyAI STT: set stt_providers.assemblyai."
                           "api_key in config.json.", self.name)
        options = options or {}
        with open(wav_path, "rb") as f:
            resp = self._post(f"{self.base_url}/v2/upload", data=f,
                              headers={"content-type": "application/wav"})
        if resp.status_code >= 400:
            raise STTError(f"AssemblyAI upload failed HTTP "
                           f"{resp.status_code}: {resp.text[:200]}",
                           self.name, resp.status_code)
        try:
            upload_url = resp.json()["upload_url"]
        except (ValueError, KeyError):
            raise STTError("AssemblyAI upload: unexpected response "
                           f"{resp.text[:200]}", self.name)

        body = {"audio_url": upload_url, "speech_model": "universal"}
        if options.get("language"):
            body["language_code"] = options["language"]
        vocab = options.get("vocab")
        if vocab:
            terms = [t.strip() for t in vocab.split(",") if t.strip()]
            body["word_boost"] = terms[:200]
        resp = self._post(f"{self.base_url}/v2/transcript", json=body)
        if resp.status_code == 401:
            raise STTError("AssemblyAI STT: API key rejected (HTTP 401).",
                           self.name, 401)
        if resp.status_code >= 400:
            raise STTError(f"AssemblyAI STT error HTTP {resp.status_code}: "
                           f"{resp.text[:200]}", self.name, resp.status_code)
        try:
            tid = resp.json()["id"]
        except (ValueError, KeyError):
            raise STTError("AssemblyAI STT: no transcript id in response: "
                           f"{resp.text[:200]}", self.name)

        # Poll until done (their flow is async by design).
        for _ in range(120):            # ~6 minutes max
            try:
                poll = HTTP.get(f"{self.base_url}/v2/transcript/{tid}",
                                headers=self._headers(), timeout=30)
            except requests.exceptions.RequestException as e:
                raise STTError(f"AssemblyAI polling failed: {e}", self.name)
            if poll.status_code >= 400:
                raise STTError(f"AssemblyAI poll error HTTP "
                               f"{poll.status_code}: {poll.text[:200]}",
                               self.name, poll.status_code)
            data = poll.json()
            status = data.get("status")
            if status == "completed":
                break
            if status == "error":
                raise STTError(f"AssemblyAI STT failed: "
                               f"{data.get('error', 'unknown error')}",
                               self.name)
            time.sleep(3.0)
        else:
            raise STTError("AssemblyAI STT: still processing after several "
                           "minutes - try again or use another provider.",
                           self.name)
        text = str(data.get("text") or "").strip()
        if not text:
            raise STTError("AssemblyAI STT: the audio was transcribed as "
                           "empty - no speech recognized.", self.name)
        words = []
        speakers = []
        for w in (data.get("words") or []):
            entry = {"text": w.get("text", ""),
                     "start": (w.get("start") or 0) / 1000.0,   # ms -> s
                     "end": (w.get("end") or 0) / 1000.0}
            spk = w.get("speaker")
            if spk is not None:
                entry["speaker"] = spk
                if spk not in speakers:
                    speakers.append(spk)
            words.append(entry)
        return TranscriptResult(
            text, provider=self.name, language=data.get("language_code"),
            duration=((data.get("audio_end_ms") or 0) / 1000.0 or None),
            words=words or None, speakers=speakers or None,
            confidence=data.get("confidence"),
            metadata={"transcript_id": tid})


class FishAudioSTTProvider(STTProvider):
    """Fish Audio ASR (POST /v1/asr, Bearer 'sk-fish-...' key). Verified:
    multipart audio + optional language + ignore_timestamps=false for
    segment times; response text/duration/segments/language_code. A
    dedicated adapter because their request/response format is NOT
    OpenAI-compatible (no /audio/transcriptions path, no model field)."""

    name = "fishaudio"
    capabilities = ("batch", "segment_timestamps", "language")

    def __init__(self, cfg):
        self.api_key = str(cfg.get("api_key", ""))
        self.base_url = str(cfg.get("base_url", "") or
                            "https://api.fish.audio").rstrip("/")

    def transcribe(self, wav_path, options=None):
        if not self.api_key:
            raise STTError("Fish Audio STT: set stt_providers.fishaudio."
                           "api_key in config.json.", self.name)
        options = options or {}
        with open(wav_path, "rb") as f:
            files = {"audio": ("clip.wav", f, "audio/wav")}
            data = {"ignore_timestamps": "false"}   # want segment times
            if options.get("language"):
                data["language"] = options["language"]
            try:
                resp = HTTP.post(f"{self.base_url}/v1/asr",
                                 files=files, data=data,
                                 headers={"Authorization":
                                          f"Bearer {self.api_key}"},
                                 timeout=180)
            except requests.exceptions.Timeout:
                raise STTError("Fish Audio STT timed out.", self.name)
            except requests.exceptions.ConnectionError:
                raise STTError("Fish Audio STT: could not reach "
                               f"{self.base_url} - check your connection.",
                               self.name)
        if resp.status_code == 401:
            raise STTError("Fish Audio STT: API key rejected (HTTP 401).",
                           self.name, 401)
        if resp.status_code == 402:
            raise STTError("Fish Audio STT: account has no credits "
                           "(HTTP 402).", self.name, 402)
        if resp.status_code == 503:
            raise STTError("Fish Audio STT: server overloaded (HTTP 503) - "
                           "try again in a moment.", self.name, 503)
        if resp.status_code == 429:
            raise STTError("Fish Audio STT: rate limited (HTTP 429).",
                           self.name, 429)
        if resp.status_code >= 400:
            raise STTError(f"Fish Audio STT error HTTP {resp.status_code}: "
                           f"{resp.text[:200]}", self.name, resp.status_code)
        try:
            payload = resp.json()
        except ValueError:
            raise STTError("Fish Audio STT: unexpected non-JSON response: "
                           f"{resp.text[:200]}", self.name)
        text = _stt_word_count_check(payload, "Fish Audio STT")
        segments = [
            {"text": str(s.get("text", "")).strip(),
             "start": s.get("start"), "end": s.get("end")}
            for s in (payload.get("segments") or []) if s.get("text")]
        return TranscriptResult(
            text, provider=self.name, language=payload.get("language_code"),
            duration=payload.get("duration"), segments=segments or None,
            metadata={"endpoint": f"{self.base_url}/v1/asr"})


# Registry: config name -> adapter class. A new provider is added by
# writing one class and one line here; nothing else in the app changes.
STT_PROVIDER_CLASSES = {
    "openai": OpenAICompatSTTProvider,
    "elevenlabs": ElevenLabsSTTProvider,
    "deepgram": DeepgramSTTProvider,
    "assemblyai": AssemblyAISTTProvider,
    "fishaudio": FishAudioSTTProvider,
}

# Friendly labels for the dropdowns (PC window + phone page).
STT_LABELS = {
    "local": "Local Whisper (offline)",
    "openai": "OpenAI-compatible",
    "elevenlabs": "ElevenLabs Scribe",
    "deepgram": "Deepgram",
    "assemblyai": "AssemblyAI",
    "fishaudio": "Fish Audio",
}


def build_stt_provider(name):
    """Instantiate the named provider (or None for 'local' - the existing
    Transcriber is used directly). Raises STTError for unknown names."""
    if name == "local":
        return None
    cls = STT_PROVIDER_CLASSES.get(name)
    if cls is None:
        raise STTError(f"Unknown STT provider '{name}'.", name)
    cfg = STT_PROVIDERS.get(name) or {}
    return cls(cfg)


class STTFacade:
    """The single entry point the app uses for transcription. Holds the
    selected provider name, keeps one adapter instance per provider (they are
    stateless and cheap to reuse), and dispatches transcribe() to the local
    Transcriber (offline, unchanged) or the selected cloud adapter. Cloud
    transcripts also get the app's corrections map, like local always has."""

    def __init__(self, transcriber):
        self.transcriber = transcriber     # the shared local Transcriber
        self._local = LocalSTTProvider(transcriber)
        self._cache = {}                   # name -> provider instance
        self.provider_name = STT_PROVIDER_DEFAULT
        if self.provider_name not in self.available():
            self.provider_name = "local"

    def available(self):
        """The selectable provider names (local + key-configured clouds)."""
        return stt_available_providers()

    def set_provider(self, name):
        """Select the provider (validated against the available list)."""
        if name not in self.available():
            raise STTError(f"STT provider '{name}' is not configured "
                           "(missing api_key in config.json?)", name)
        self.provider_name = name
        log.info("stt provider set: %s", name)

    def _provider(self):
        """The adapter for the current selection ('local' -> None)."""
        if self.provider_name == "local":
            return None
        if self.provider_name not in self._cache:
            self._cache[self.provider_name] = build_stt_provider(
                self.provider_name)
        return self._cache[self.provider_name]

    def transcribe(self, wav_path, options=None, beam_size=None, vocab=None):
        """Transcribe a WAV with the selected provider. Returns
        TranscriptResult. STTError exceptions carry a user-ready message;
        the caller keeps the WAV so the recording is never lost on failure."""
        opts = dict(options or {})
        opts.setdefault("beam_size", beam_size)
        opts.setdefault("vocab", vocab)
        opts.setdefault("language", WHISPER_LANGUAGE)
        prov = self._provider()
        try:
            if prov is None:
                result = self._local.transcribe(wav_path, opts)
            else:
                result = prov.transcribe(wav_path, opts)
        except STTError:
            raise
        except Exception as e:  # noqa: BLE001 - never crash on provider bugs
            if prov is None and self.transcriber is None:
                # the local model hasn't finished loading yet
                raise STTError("Speech-to-text is still loading - try again "
                               "in a moment.", self.provider_name) from e
            raise STTError(f"STT provider '{self.provider_name}' failed: {e}",
                           self.provider_name) from e
        if prov is None:
            return result   # local: corrections applied inside
        # Cloud transcripts get the same protection local Whisper has: drop
        # hallucinated repetition loops ("no no no..." on silence/noise) and
        # known junk phrases before the text reaches the GUI or the LLM.
        text = clean_transcript(reject_hallucination(result.text))
        if not text:
            log.info("stt[%s] -> junk transcript dropped", self.provider_name)
            result.text = ""
            return result
        result.text = apply_corrections(text)
        log.info("stt[%s] -> %d chars", self.provider_name, len(result.text))
        return result

    def text(self, wav_path, beam_size=None, vocab=None):
        """Convenience: just the transcript string (what both existing
        pipelines consume). Raises STTError with the user-ready message."""
        return self.transcribe(wav_path, beam_size=beam_size,
                               vocab=vocab).text

    def swap_transcriber(self, transcriber):
        """Point the local path at a new Transcriber (after a CPU/GPU device
        switch) without disturbing the selected cloud provider."""
        self.transcriber = transcriber
        self._local = LocalSTTProvider(transcriber)


STT = None   # built in load_models(), once the local Transcriber exists


def grab_screen(monitor=None):
    """Capture a monitor as an RGB numpy image. monitor: 1 = primary,
    2 = second, ...; 0 = all monitors combined. Defaults to the configured one.
    An out-of-range value falls back to the primary monitor."""
    if _mss is None or np is None:
        raise RuntimeError("Screenshot needs the 'mss' package "
                           "(pip install mss).")
    idx = SCREENSHOT_MONITOR if monitor is None else int(monitor)
    with _mss.mss() as sct:
        mons = sct.monitors
        if not (0 <= idx < len(mons)):
            idx = 1 if len(mons) > 1 else 0
        shot = sct.grab(mons[idx])
    return np.frombuffer(shot.rgb, dtype=np.uint8).reshape(
        shot.height, shot.width, 3)


def ocr_image(arr):
    """Extract text from an image array. Prefers RapidOCR (pip, offline);
    falls back to Tesseract via pytesseract if installed."""
    global _RAPIDOCR
    try:
        from rapidocr_onnxruntime import RapidOCR
        if _RAPIDOCR is None:
            _RAPIDOCR = RapidOCR()
        result, _ = _RAPIDOCR(arr)
        return "\n".join(str(line[1]) for line in result) if result else ""
    except ImportError:
        pass
    try:
        import pytesseract
        from PIL import Image
        return pytesseract.image_to_string(Image.fromarray(arr))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("OCR needs 'rapidocr-onnxruntime' (pip install "
                           "rapidocr-onnxruntime) or Tesseract + pytesseract. "
                           f"({e})")


# One shared HTTP session for all LLM calls. Reusing it keeps the TCP + TLS
# connection alive between questions, so every request after the first skips the
# handshake (~100-300ms saved per answer, especially against the online API).
HTTP = requests.Session()


def to_english_letters(text):
    """'stt_always_english': convert a transcript that came back in a non-Latin
    script (Hinglish speech often transcribes to Devanagari even when the
    language is forced to English - the cloud engines use the hint loosely)
    into natural English, so the screen and the LLM always see English text.

    Pure-ASCII transcripts are returned untouched (no API call). The conversion
    is one small non-streamed online request; any failure keeps the original
    text, so this can never break the flow."""
    if not STT_ALWAYS_ENGLISH or not text:
        return text
    if len(text) > 1500:                    # don't pay to convert a wall of text
        return text
    if not re.search(r"[^\x00-\x7F]", text):
        return text                          # already plain ASCII English
    if not ONLINE_API_KEY:
        return text
    try:
        resp = HTTP.post(
            ONLINE_API_URL,
            json={"model": ONLINE_MODEL, "stream": False,
                  "temperature": 0.2, "max_tokens": 400,
                  "messages": [
                      {"role": "system", "content":
                       "You convert speech-recognition transcripts to clean "
                       "English. The text may be Hinglish/Hindi or another "
                       "language written in a non-Latin script. Output the "
                       "same question or intent in natural English. Reply "
                       "with ONLY the converted text - no quotes, no "
                       "preamble, no explanations."},
                      {"role": "user", "content": text}]},
            headers={"Authorization": f"Bearer {ONLINE_API_KEY}",
                     "Content-Type": "application/json"},
            timeout=(10, 25))
        if resp.status_code >= 400:
            raise requests.RequestException(f"HTTP {resp.status_code}")
        out = (resp.json()["choices"][0]["message"]["content"] or "").strip()
        if not out:
            raise requests.RequestException("empty conversion")
        log.info("transcript -> English (%d chars)", len(out))
        return out
    except Exception as e:  # noqa: BLE001 - keep the original on any failure
        log.info("transcript English conversion skipped: %s", e)
        return text


def ask_llm(text, style="", engine="offline", history=None, on_delta=None,
            usage=None, max_tokens=None, race=None):
    """Ask the LLM. Streams: on_delta(partial_text) is called as tokens
    arrive so the UI can show the answer while it's being generated.
    `history` is a list of (question, answer) pairs for follow-up context.
    If `usage` is a dict, it is filled with token counts when available.
    `max_tokens` overrides the global answer-length cap (used by per-mode
    caps, e.g. a short cap for Crisp Interview); None = the global cap.
    `race` (a list of provider names) sends the question to all of them at once
    and streams the fastest to answer - online engine only."""
    system = SYSTEM_PROMPT + ((" " + style) if style else "")
    messages = [{"role": "system", "content": system}]
    for q, a in (history or []):
        messages.append({"role": "user", "content": q})
        messages.append({"role": "assistant", "content": a})
    messages.append({"role": "user", "content": text})
    cap = MAX_ANSWER_TOKENS if max_tokens is None else max(0, int(max_tokens))
    if LOG_REQUESTS:
        # Audit: log exactly what leaves the machine. The API key lives in the
        # HTTP header (added later) and is never part of this, so it's safe.
        endpoint = ONLINE_API_URL if engine == "online" else OLLAMA_URL
        model = ONLINE_MODEL if engine == "online" else OLLAMA_MODEL
        try:
            log.info("[request] POST %s model=%s temp=%s max_tokens=%s\n"
                     "messages=%s", endpoint, model, LLM_TEMPERATURE,
                     cap or "unlimited",
                     json.dumps(messages, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
    if engine == "online":
        if race:
            return _race_online(messages, on_delta, usage, cap, race)
        return _ask_online(messages, on_delta, usage, cap)
    return _ask_ollama(messages, on_delta, usage, cap)


def _ask_ollama(messages, on_delta=None, usage=None, cap=None):
    """Offline path: stream a chat completion from a local Ollama server,
    calling on_delta with the growing text and filling `usage` with token
    counts from the final 'done' chunk. `cap` limits answer length (tokens)."""
    if cap is None:
        cap = MAX_ANSWER_TOKENS
    payload = {"model": OLLAMA_MODEL, "stream": True, "messages": messages,
               "keep_alive": OLLAMA_KEEP_ALIVE,
               "options": {"temperature": LLM_TEMPERATURE}}
    if cap > 0:
        payload["options"]["num_predict"] = cap
    resp = HTTP.post(OLLAMA_URL, json=payload, timeout=300, stream=True)
    resp.raise_for_status()
    parts = []
    for line in resp.iter_lines():
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        piece = data.get("message", {}).get("content", "")
        if piece:
            parts.append(piece)
            if on_delta:
                on_delta("".join(parts))
        if data.get("done"):
            if usage is not None:
                p = data.get("prompt_eval_count") or 0
                c = data.get("eval_count") or 0
                if p or c:
                    usage.update(prompt=p, completion=c, total=p + c)
            break
    return "".join(parts).strip()


def _stall_message(model):
    """Friendly text when an online provider goes silent (no data for
    LLM_STALL_SECS): the API is queued or congested, not the app."""
    log.warning("online stall detected: %s (no data for %ss)",
                model, int(LLM_STALL_SECS))
    return (f"The online model '{model}' stopped responding "
            f"(no data for {int(LLM_STALL_SECS)}s) - the API may be "
            "congested. Press Re-ask to try again, or use the Offline "
            "engine.")


def _ask_online(messages, on_delta=None, usage=None, cap=None, provider=None,
                should_stop=None, on_open=None):
    """Online path: stream a chat completion from an OpenAI-compatible API
    (DeepSeek/Kimi/Gemini/...). Parses SSE 'data:' chunks for tokens and the
    usage record; returns an error string (not an exception) on HTTP errors so
    the message shows in the UI. Falls back to a non-streamed body if needed.
    `cap` limits answer length (tokens).

    `provider` (a dict with api_url/api_key/model/temperature) overrides the
    active globals - used by race mode to hit a specific provider. `should_stop`
    is an optional callable checked while streaming; when it returns True the
    request is abandoned (the other racer already won), saving tokens."""
    if cap is None:
        cap = MAX_ANSWER_TOKENS
    # Endpoint/key/model/temp come from an explicit provider (race mode) or the
    # active globals (normal single-provider path).
    if provider is not None:
        url = provider.get("api_url", "")
        key = provider.get("api_key", "")
        model = provider.get("model", "")
        t = provider.get("temperature")
        temp = float(t) if isinstance(t, (int, float)) else LLM_TEMPERATURE
    else:
        url, key, model = ONLINE_API_URL, ONLINE_API_KEY, ONLINE_MODEL
        temp = (LLM_TEMPERATURE if ONLINE_TEMPERATURE is None
                else ONLINE_TEMPERATURE)
    if not key:
        return ("No online API key set. Add your key to config.json "
                "(\"online_api_key\") and restart.")
    headers = {"Authorization": f"Bearer {key}",
               "Content-Type": "application/json"}
    payload = {"model": model, "stream": True, "messages": messages,
               "temperature": temp,
               "stream_options": {"include_usage": True}}
    if cap > 0:
        payload["max_tokens"] = cap
    # Stall watchdog: the read timeout is the time we wait for ANY data, so a
    # provider that stops sending (or never starts) is abandoned after
    # LLM_STALL_SECS instead of hanging the app for minutes. A provider that
    # trickles tokens keeps the read alive; LLM_TOTAL_SECS caps even that.
    try:
        resp = HTTP.post(url, json=payload, headers=headers,
                         timeout=(LLM_CONNECT_SECS, LLM_STALL_SECS),
                         stream=True)
    except requests.exceptions.RequestException as e:
        log.error("online API unreachable (%s): %s", model, e)
        return _stall_message(model)
    if resp.status_code >= 400:
        # Surface the API's real explanation (bad model, bad key, etc.)
        body = resp.text[:500]
        log.error("online API %s: %s", resp.status_code, body)
        return (f"Online API error {resp.status_code} "
                f"(model='{model}'): {body[:300]}")
    if on_open is not None:
        on_open(resp)          # race mode: register to force-abort later
    parts = []
    raw_lines = []       # kept in case the endpoint ignores stream=True
    reasoning_seen = False   # reasoning models stream 'reasoning_content' first
    finish = None            # 'stop' = done, 'length' = hit the token cap
    t_start = time.monotonic()
    stalled = False
    try:
        for line in resp.iter_lines():
            if should_stop is not None and should_stop():
                return ""    # another racer won -> abandon this stream
            if time.monotonic() - t_start > LLM_TOTAL_SECS:
                stalled = True   # alive but far too slow - keep any partial
                break
            if not line:
                continue
            s = (line.decode("utf-8", "replace")
                 if isinstance(line, bytes) else line)
            if not s.startswith("data:"):
                raw_lines.append(s)
                continue
            chunk = s[5:].strip()
            if chunk == "[DONE]":
                break
            try:
                obj = json.loads(chunk)
            except ValueError:
                continue
            if usage is not None and obj.get("usage"):
                u = obj["usage"]
                usage.update(prompt=u.get("prompt_tokens"),
                             completion=u.get("completion_tokens"),
                             total=u.get("total_tokens"))
            choices = obj.get("choices") or []
            if choices:
                ch0 = choices[0]
                delta = ch0.get("delta", {}) or {}
                # Reasoning models (e.g. deepseek-v4) emit the chain-of-thought
                # in 'reasoning_content' before any real answer. We don't show
                # that, but note it so we can explain an empty answer below.
                if delta.get("reasoning_content"):
                    reasoning_seen = True
                if ch0.get("finish_reason"):
                    finish = ch0["finish_reason"]
                piece = delta.get("content") or ""
                if piece:
                    parts.append(piece)
                    if on_delta:
                        on_delta("".join(parts))
    except (requests.exceptions.RequestException,
            urllib3.exceptions.ReadTimeoutError,
            urllib3.exceptions.ProtocolError) as e:
        # The provider went silent past LLM_STALL_SECS, or the connection
        # died mid-stream. Recover with a clear message (not a frozen UI);
        # any answer text already shown stays, and the caller can re-ask.
        log.error("online stream aborted (%s): %s", model, e)
        stalled = True
    finally:
        try:
            resp.close()   # release the connection (esp. an abandoned racer)
        except Exception:  # noqa: BLE001
            pass
    if parts and not stalled:
        return "".join(parts).strip()
    if parts and stalled:
        return "".join(parts).strip() + "\n\n[Answer cut off - the API " \
               "stopped responding. Press Re-ask to retry.]"
    if stalled:
        return _stall_message(model)
    # No answer text arrived. Explain *why* instead of dumping raw bytes.
    if finish == "length" or reasoning_seen:
        # The token cap was used up before the model produced an answer -
        # typically a reasoning model that spent the whole budget thinking.
        log.warning("online: no answer content (finish=%s reasoning=%s) - "
                    "token cap likely too low", finish, reasoning_seen)
        return ("The model ran out of answer length while thinking and never "
                "reached an answer. Try a longer mode (Normal Interview / "
                "Study), or ask more specifically.")
    try:  # non-streaming fallback: whole body was one JSON object
        data = json.loads("".join(raw_lines))
        return data["choices"][0]["message"]["content"].strip()
    except Exception:  # noqa: BLE001
        return f"Unexpected API response: {''.join(raw_lines)[:300]}"


def _race_online(messages, on_delta=None, usage=None, cap=None,
                 provider_names=None):
    """Send the same question to several online providers at once and stream the
    FIRST one that starts producing an answer. Whoever emits the first answer
    token becomes the provisional winner and streams to the UI immediately.

    Hot-standby failover: the losers are NOT cancelled on the first token.
    They keep streaming until the winner is *confirmed* - it either completes
    or streams cleanly for RACE_CONFIRM_SECS. If the provisional winner
    stalls or dies before confirmation it is demoted, and a standby (a loser
    that already produced a full clean answer, or one still streaming) takes
    over. A winner that stalls AFTER confirmation keeps its partial answer
    with a cut-off note.

    Once a final answer exists the remaining threads are force-aborted (their
    sockets closed), so a stalled loser can never delay the result - the race
    returns as soon as a winner is decided, not when the slowest provider
    dies. Concurrency-safe display: a single lock decides the winner
    atomically, so even if two providers respond at the exact same instant
    only ONE ever writes to the UI."""
    provs = [(n, ONLINE_PROVIDERS[n]) for n in (provider_names or [])
             if n in ONLINE_PROVIDERS]
    if len(provs) == 0:                    # nothing named -> active provider
        return _ask_online(messages, on_delta, usage, cap)
    if len(provs) == 1:                    # only one -> just use it, no race
        return _ask_online(messages, on_delta, usage, cap,
                           provider=provs[0][1])

    lock = threading.Lock()
    winner = {"name": None, "t": 0.0, "confirmed": False}
    result = {"answer": None}              # the winner's final text
    errors = []                            # error/stall replies from losers
    standbys = []                          # full clean answers from losers
    resps = {}                             # name -> open response, to abort

    def claim(name):
        """Become the provisional winner on the first answer token. Returns
        True only for the provider that currently holds the race."""
        with lock:
            if winner["name"] is None:
                winner["name"] = name
                winner["t"] = time.monotonic()
                winner["confirmed"] = False
                log.info("race winner: %s", name)
            return winner["name"] == name

    def is_stall(ans):
        return ans is not None and STALL_MARK in ans

    def abort_losers(keep=None):
        """Close every loser's open response so a thread blocked waiting for
        data (a stalled provider) returns immediately instead of running out
        its read timeout. Callers must hold `lock`."""
        for n, r in list(resps.items()):
            if n != keep and r is not None:
                try:
                    r.close()
                except Exception:  # noqa: BLE001
                    pass

    def finalize(name, ans, u):
        result["answer"] = ans
        if usage is not None:
            usage.update(u)
            usage["provider"] = name   # record who won the race
        abort_losers(keep=name)

    def demote(name):
        """Release the race after a provisional winner stalled. A standby
        with a full clean answer is promoted; otherwise the next provider to
        emit a token claims the race (the losers are still streaming)."""
        log.info("race failover: %s stalled before confirmation", name)
        winner["name"] = None
        if standbys:
            n2, ans2, u2 = standbys.pop(0)
            winner["name"] = n2
            winner["confirmed"] = True
            if on_delta:
                try:
                    on_delta(ans2)
                except Exception:  # noqa: BLE001
                    pass
            finalize(n2, ans2, u2)

    def run(name, prov):
        won = {"v": False}

        def od(partial):
            # First answer token claims the race; only the current winner
            # reaches the UI (a demoted winner's later tokens are ignored).
            if claim(name):
                won["v"] = True
                if on_delta:
                    on_delta(partial)

        def should_stop():
            # Losers stop only once the winner is confirmed (completed or
            # past the grace window). Until then they stay warm so a winner
            # that dies instantly is replaceable.
            with lock:
                w = winner["name"]
                if w is None or w == name:
                    return False
                if winner["confirmed"]:
                    return True
                return time.monotonic() - winner["t"] > RACE_CONFIRM_SECS

        def on_open(r):
            with lock:
                resps[name] = r

        u = {}
        try:
            ans = _ask_online(messages, od, u, cap, provider=prov,
                              should_stop=should_stop, on_open=on_open)
        except Exception as e:  # noqa: BLE001
            ans = None
            err = f"{name}: {e}"
        else:
            err = None
        with lock:
            if winner["name"] == name:
                if not winner["confirmed"]:
                    if won["v"] and ans and not is_stall(ans):
                        # Healthy completion inside the grace window.
                        winner["confirmed"] = True
                        if result["answer"] is None:
                            finalize(name, ans, u)
                    else:
                        # Died/stalled/empty before confirmation: demote so a
                        # standby or still-streaming provider can take over.
                        demote(name)
                        if err is None and ans:
                            errors.append(f"{name}: {ans[:120]}")
                elif result["answer"] is None:
                    if ans and not is_stall(ans):
                        finalize(name, ans, u)   # healthy finish after grace
                    else:
                        errors.append(err or f"{name}: {STALL_MARK}")
            elif err is not None:
                errors.append(err)
            elif ans is not None and not is_stall(ans):
                if ans.strip():
                    standbys.append((name, ans, u))
                else:
                    errors.append(f"{name}: empty")

    threads = [threading.Thread(target=run, args=(n, p), daemon=True)
               for n, p in provs]
    for t in threads:
        t.start()
    # Wait until a final answer exists or every provider has finished (each
    # thread is bounded by its own stall watchdog, so this always ends).
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        with lock:
            if result["answer"] is not None:
                break
        if not any(t.is_alive() for t in threads):
            break
        time.sleep(0.2)
    with lock:
        abort_losers()                       # nothing may linger past here
    for t in threads:
        t.join(timeout=2)

    if result["answer"] is not None:
        return result["answer"]
    # Nobody produced a final answer. If a winner streamed part of an answer
    # and died after confirmation, say so; otherwise surface the errors.
    if winner["name"] is not None and winner["confirmed"]:
        return ("The answer was cut off (the provider stopped responding "
                "after starting). Press Re-ask to try again.")
    if errors:
        return "All models failed - " + " | ".join(errors[:2])
    return "No answer from any model."

def warm_up_llm():
    """Preload the Ollama model (with keep_alive) so the first answer
    doesn't pay the model-load stall after startup or idle."""
    try:
        requests.post(OLLAMA_URL,
                      json={"model": OLLAMA_MODEL, "messages": [],
                            "keep_alive": OLLAMA_KEEP_ALIVE},
                      timeout=180)
        log.info("ollama warmed: %s (keep_alive=%s)", OLLAMA_MODEL,
                 OLLAMA_KEEP_ALIVE)
    except Exception:  # noqa: BLE001
        log.info("ollama warm-up skipped (not reachable)")


def check_connections():
    """Test both engines and return a short human-readable report:
    OFFLINE = is Ollama up and is the model pulled; ONLINE = is the API
    endpoint reachable and the key accepted."""
    lines = []

    # --- Offline: Ollama ---
    tags_url = OLLAMA_URL.replace("/api/chat", "/api/tags")
    try:
        r = requests.get(tags_url, timeout=5)
        if r.status_code == 200:
            names = [m.get("name", "") for m in r.json().get("models", [])]
            base = OLLAMA_MODEL.split(":")[0]
            ready = any(n == OLLAMA_MODEL or n.split(":")[0] == base
                        for n in names)
            if ready:
                lines.append(f"OFFLINE: OK - Ollama up, model "
                             f"'{OLLAMA_MODEL}' ready.")
            else:
                lines.append(f"OFFLINE: Ollama is up, but model "
                             f"'{OLLAMA_MODEL}' is not pulled. Run:  "
                             f"ollama pull {OLLAMA_MODEL}")
        else:
            lines.append(f"OFFLINE: Ollama returned HTTP {r.status_code}.")
    except Exception as e:  # noqa: BLE001
        lines.append(f"OFFLINE: Ollama not reachable - is it running? ({e})")

    # --- Online: API key + endpoint ---
    if not ONLINE_API_KEY:
        lines.append("ONLINE: no API key set in config.json "
                     "(\"online_api_key\").")
    else:
        models_url = ONLINE_API_URL.replace("/chat/completions", "/models")
        try:
            r = requests.get(models_url,
                             headers={"Authorization": "Bearer "
                                      + ONLINE_API_KEY}, timeout=10)
            if r.status_code == 200:
                lines.append(f"ONLINE: OK - endpoint reachable, key accepted "
                             f"(model '{ONLINE_MODEL}').")
            elif r.status_code in (401, 403):
                lines.append(f"ONLINE: key rejected (HTTP {r.status_code}). "
                             f"Check online_api_key.")
            else:
                lines.append(f"ONLINE: reachable but HTTP {r.status_code} "
                             f"on /models.")
        except Exception as e:  # noqa: BLE001
            lines.append(f"ONLINE: endpoint not reachable ({e}).")

    result = "\n".join(lines)
    log.info("connection check:\n%s", result)
    return result


# ------------------------------ shared state ------------------------------- #

class State:
    """The single shared source of truth, read by both UIs and mutated by every
    action. Thread-safe: all reads/writes go through the lock, and `version`
    increments on every change so pollers (phone + PC) can cheaply detect what
    changed. History is persisted to disk so it survives restarts."""

    def __init__(self):
        """Initialize the shared state to defaults from config, load persisted
        history, and create the lock that guards every field. `version` is the
        change counter both UIs poll on."""
        self._lock = threading.Lock()
        self.version = 0
        self.mode = "idle"        # idle | voice | text
        self.status = "idle"      # idle | recording | processing
        self.role = DEFAULT_ROLE
        self.topic = DEFAULT_TOPIC
        self.answer_mode = DEFAULT_ANSWER_MODE
        self.engine = DEFAULT_ENGINE
        self.provider = ONLINE_PROVIDER   # active online provider (DeepSeek/Kimi)
        self.whisper_device = WHISPER_DEVICE   # auto | cuda | cpu (selected mode)
        self.whisper_active = ""          # the device actually loaded (cuda/cpu)
        self.capture = ""
        self.transcript = ""
        self.answer = ""
        self.elapsed = ""        # response time of the last answer, e.g. "2.3s"
        self.history = self._load_history()  # persists across restarts
        self.muted = False        # when True, audio is not sent to the model
        self.mouse_control = MOUSE_CONTROL_DEFAULT
        self.screenshot_monitor = SCREENSHOT_MONITOR
        self.gui_minimized = False   # PC window hidden via phone Minimize button
        self.stt_provider = STT_PROVIDER_DEFAULT   # selected STT provider

    _HIST_FILE = os.path.join(BASE_DIR, "history.json")

    def _load_history(self):
        """Load the persisted Q&A history from disk (capped to HISTORY_MAX),
        tolerating a missing/corrupt file by returning an empty list."""
        try:
            if os.path.exists(self._HIST_FILE):
                with open(self._HIST_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return [{"q": str(x.get("q", "")), "a": str(x.get("a", ""))}
                            for x in data if isinstance(x, dict)][-HISTORY_MAX:]
        except Exception:  # noqa: BLE001
            log.exception("could not load history.json")
        return []

    def _save_history(self):
        """Write the history list to disk (best-effort; failures are logged)."""
        try:
            with open(self._HIST_FILE, "w", encoding="utf-8") as f:
                json.dump(self.history, f)
        except Exception:  # noqa: BLE001
            log.exception("could not save history.json")

    def update(self, **kwargs):
        """Atomically set one or more state fields and bump `version` so the
        UIs notice the change on their next poll. The single mutation path."""
        with self._lock:
            for k, v in kwargs.items():
                setattr(self, k, v)
            self.version += 1

    def add_history(self, q, a):
        """Append a completed Q&A to history (capped, then saved to disk)."""
        if HISTORY_MAX <= 0 or not a:
            return
        with self._lock:
            self.history.append({"q": q, "a": a})
            del self.history[:-HISTORY_MAX]
            self.version += 1
            self._save_history()

    def clear_history(self):
        """Empty the history (phone 'Clear' button) and persist the change."""
        with self._lock:
            self.history = []
            self.version += 1
            self._save_history()

    def snapshot(self):
        """An immutable copy of the whole state - what /state returns and what
        the PC window reads each refresh. Topics are already filtered by role."""
        with self._lock:
            return {
                "version": self.version, "mode": self.mode,
                "status": self.status, "role": self.role,
                "roles": ROLE_NAMES, "topic": self.topic,
                "topics": ROLES.get(self.role, TOPIC_NAMES),
                "answer_mode": self.answer_mode,
                "answer_modes": ANSWER_MODE_NAMES, "engine": self.engine,
                "engines": ENGINE_NAMES, "provider": self.provider,
                "providers": PROVIDER_CHOICES,
                "whisper_device": self.whisper_device,
                "whisper_devices": WHISPER_DEVICE_MODES,
                "whisper_active": self.whisper_active,
                "capture": self.capture,
                "transcript": self.transcript, "answer": self.answer,
                "elapsed": self.elapsed,
                "history": [dict(h) for h in self.history],
                "muted": self.muted, "mouse_control": self.mouse_control,
                "screenshot_monitor": self.screenshot_monitor,
                "gui_minimized": self.gui_minimized,
                "stt_provider": self.stt_provider,
                "stt_providers": stt_available_providers(),
                "monitors": MONITOR_COUNT,
            }


STATE = State()


def level_word(peak):
    """Human label for a captured audio peak (0-32767): unknown / SILENT /
    quiet / good - shown in the phone's capture details."""
    if peak is None:
        return "unknown"
    if peak < 500:
        return "SILENT (no sound captured)"
    if peak < 4000:
        return "quiet"
    return "good"


def fmt_elapsed(secs):
    """Human label for how long an answer took (from dispatch to the final
    token). Under a minute shows one decimal ('2.3s'); longer shows 'm ss'."""
    if secs is None or secs < 0:
        return ""
    if secs < 60:
        return f"{secs:.1f}s"
    m, s = divmod(int(secs), 60)
    return f"{m}m {s:02d}s"


def timing_phrase(prep_secs, prep_label, answer_secs):
    """Build the response-time line shown under the answer. With a prep stage
    (transcription/OCR) it reads 'heard in 1.2s . answered in 2.3s'; without one
    (typed text) it's just 'answered in 2.3s'. Lets the user see which stage is
    slow."""
    parts = []
    if prep_secs is not None and prep_secs >= 0:
        parts.append(f"{prep_label} in {fmt_elapsed(prep_secs)}")
    parts.append(f"answered in {fmt_elapsed(answer_secs)}")
    return "  ·  ".join(parts)


# ------------------------------- controller -------------------------------- #

class Controller:
    """The brain. Holds the current settings (topic/role/mode/engine/monitor,
    mute) and exposes every entry-point action the UIs and hooks call: voice
    record/stop, answer_text, answer_screenshot, reask, elaborate, and the
    set_* setters. Actions build a prompt (compose) and call ask_llm, writing
    the streamed result into STATE. `busy` (under `_lock`) serialises answers so
    a manual action and a live utterance never run at the same time."""

    def __init__(self):
        """Set up controller state and defaults. `recorder`/`transcriber` are
        filled in later by load_models() once the slow audio + Whisper init
        finishes; `ready` flips true then. `_lock` guards `busy` so only one
        answer runs at a time. `context` is the follow-up chat thread."""
        self.recorder = None       # AudioRecorder, set by load_models()
        self.transcriber = None    # Transcriber, set by load_models()
        self.ready = False         # true once models are loaded
        self._lock = threading.Lock()
        self.recording = False
        self.busy = False          # an answer is in flight (serialises actions)
        self.mode = "idle"
        self.role = DEFAULT_ROLE
        self.topic = DEFAULT_TOPIC
        self.answer_mode = DEFAULT_ANSWER_MODE
        self.engine = DEFAULT_ENGINE
        self.provider = ONLINE_PROVIDER   # active online provider
        self.stt_provider = STATE.stt_provider   # active STT provider
        self.whisper_device = WHISPER_DEVICE   # auto | cuda | cpu
        self.context = []  # last (question, answer) pairs for follow-ups
        self.muted = False
        self.mouse_control = MOUSE_CONTROL_DEFAULT
        self.screenshot_monitor = SCREENSHOT_MONITOR
        self.last_question = ""    # for re-asking with a different topic
        self.last_source = "voice"

    def set_engine(self, name):
        """Switch offline (local Ollama) vs online (cloud API). Switching to
        offline warms the Ollama model so the next answer has no load stall."""
        if name in ENGINE_NAMES:
            self.engine = name
            STATE.update(engine=name)
            log.info("engine set: %s", name)
            if name == "offline":
                threading.Thread(target=warm_up_llm, daemon=True).start()

    def set_provider(self, name):
        """Switch the active online provider (e.g. DeepSeek <-> Kimi), or select
        the '{Fastest}' race option which queries several at once. Reassigns the
        online client's url/key/model via apply_provider() for a real provider.
        No effect on the offline engine.""".replace("{Fastest}", RACE_SENTINEL)
        if name == RACE_SENTINEL and len(RACE_PROVIDERS) >= 2:
            self.provider = RACE_SENTINEL
            STATE.update(provider=self.provider)
            log.info("online provider set: race %s", RACE_PROVIDERS)
        elif name in ONLINE_PROVIDERS:
            self.provider = apply_provider(name)
            STATE.update(provider=self.provider)
            log.info("online provider set: %s (model=%s)",
                     self.provider, ONLINE_MODEL)

    def race_providers(self):
        """The list of providers to race for this answer, or None for the
        normal single-provider path. Only when the 'Fastest' option is picked."""
        return list(RACE_PROVIDERS) if self.provider == RACE_SENTINEL else None

    def answered_by(self, usage):
        """Which model produced the answer, for the 'who answered' label. In a
        race it's the winner (set in `usage['provider']`); otherwise the chosen
        online provider, or 'Offline' for the local model."""
        if self.engine != "online":
            return "Offline"
        who = (usage or {}).get("provider")   # race winner, if any
        if who:
            return who
        return self.provider if self.provider != RACE_SENTINEL else None

    def set_whisper_device(self, mode):
        """Switch where speech-to-text runs: 'cpu', 'cuda' (GPU), or 'auto' (GPU
        if available, else CPU). Rebuilds the Whisper model on the new device in
        a background thread (loading is slow) and swaps it in when ready; the
        old model keeps serving until then, so this never interrupts an answer.
        Falls back to CPU if the GPU can't load."""
        if mode not in WHISPER_DEVICE_MODES or not self.transcriber:
            return
        self.whisper_device = mode
        STATE.update(whisper_device=mode)

        def reload():
            """Worker: build the model on `mode`, then atomically swap it in."""
            STATE.update(answer=f"Switching speech-to-text to {mode.upper()}...")
            try:
                t = Transcriber(device=mode)
                t.warmup()
                self.transcriber = t     # swap; in-flight calls keep the old one
                STT.swap_transcriber(t)   # keep the local STT path in sync
                STATE.update(whisper_active=t.device,
                             answer=f"Speech-to-text now running on "
                             f"{t.device.upper()}.")
                log.info("whisper device -> %s (loaded on %s)", mode, t.device)
            except Exception as e:  # noqa: BLE001
                log.exception("whisper device switch failed")
                STATE.update(answer=f"Could not switch speech-to-text device: "
                             f"{e}")
        threading.Thread(target=reload, daemon=True).start()

    def set_muted(self, value):
        """Mute/unmute audio going to the model. Muting also stops any live
        listening from feeding the model; recording is blocked while muted."""
        self.muted = bool(value)
        STATE.update(muted=self.muted)
        log.info("muted=%s", self.muted)

    def toggle_muted(self):
        """Flip the mute state (used by the Mute button / short mouse press)."""
        self.set_muted(not self.muted)

    def set_mouse_control(self, value):
        """Enable/disable the mouse-button mute/unmute binding."""
        want = bool(value)
        ok = MOUSE.enable() if want else (MOUSE.disable() or True)
        self.mouse_control = MOUSE.enabled
        STATE.update(mouse_control=self.mouse_control)
        return ok

    def recent_context(self):
        """The last few (question, answer) pairs to send as follow-up context
        (so 'explain that more' works). Length is `context_turns`."""
        return self.context[-CONTEXT_TURNS:] if CONTEXT_TURNS else []

    def remember(self, q, a):
        """Record a completed Q&A for follow-up context (capped to
        `context_turns`)."""
        if CONTEXT_TURNS and a:
            self.context.append((q, a))
            del self.context[:-CONTEXT_TURNS]

    def set_role(self, name):
        """Pick a role (Developer/Support/...). Filters the topic list to that
        role's topics; keeps the current topic if still valid, else picks the
        first."""
        if name in ROLES:
            self.role = name
            topics = ROLES[name]
            # Keep the current topic if it still belongs to this role,
            # otherwise fall back to the role's first topic.
            if self.topic not in topics and topics:
                self.topic = topics[0]
            STATE.update(role=name, topic=self.topic)
            log.info("role set: %s (topic=%s)", name, self.topic)

    def set_topic(self, name):
        """Set the topic whose context is prepended to the question (and whose
        terms bias Whisper)."""
        if name in TOPICS:
            self.topic = name
            STATE.update(topic=name)
            log.info("topic set: %s", name)

    def set_screenshot_monitor(self, n):
        """Choose which monitor 'Screenshot -> Ask' captures (0 = all combined,
        1..N = a specific physical screen). Ignores out-of-range values."""
        try:
            n = int(n)
        except (TypeError, ValueError):
            return
        if 0 <= n <= MONITOR_COUNT:      # 0 = all, 1..N = specific screen
            self.screenshot_monitor = n
            STATE.update(screenshot_monitor=n)
            log.info("screenshot monitor set: %s", n)

    def set_answer_mode(self, name):
        """Set the answer style (General / Crisp Interview / Normal Interview /
        Study) appended to the system prompt."""
        if name in ANSWER_MODES:
            self.answer_mode = name
            STATE.update(answer_mode=name)
            log.info("answer mode set: %s", name)

    def set_stt_provider(self, name):
        """Switch the speech-to-text engine: 'local' (the existing offline
        faster-whisper) or a configured cloud provider. The choice applies to
        voice mode and live mode alike; text typed at the keyboard is not
        affected. Requires the app to be started (STT built)."""
        if name not in stt_available_providers():
            STATE.update(answer=f"STT provider '{name}' is not available - "
                         "add its api_key under stt_providers in config.json "
                         "and restart.")
            return
        if STT is None:            # before load_models() finished
            STATE.stt_provider = name
            STATE.update(stt_provider=name)
            log.info("stt provider set (pre-startup): %s", name)
            return
        try:
            STT.set_provider(name)
            STATE.update(stt_provider=name)
        except STTError as e:
            STATE.update(answer=f"Could not switch STT provider: {e}")

    def style(self):
        """The extra system-prompt text for the current answer mode ('' for
        General)."""
        return ANSWER_MODES.get(self.answer_mode, "")

    def mode_max_tokens(self):
        """The answer-length cap (tokens) for the current mode: a per-mode value
        if configured (e.g. Crisp Interview = short + fast), else the global
        MAX_ANSWER_TOKENS. None means 'use the global cap'."""
        return ANSWER_MODE_TOKENS.get(self.answer_mode)

    def vocab_hint(self):
        """Base Whisper vocab plus extra terms for the current topic, so
        domain words in that area transcribe more accurately."""
        extra = TOPIC_VOCAB.get(self.topic, "")
        base = WHISPER_VOCAB or ""
        if extra:
            return (base + ", " + extra) if base else extra
        return base or None

    def compose(self, text, source="voice"):
        """Build a clearly-labelled user message: topic context on its own
        line, and the question tagged with how it was captured so the LLM
        knows whether to expect recognition errors."""
        ctx = TOPICS.get(self.topic, "")
        if source == "text":
            label = "Question (typed, exact)"
        elif source == "screen":
            label = (
                "The text below was captured from a full-screen screenshot via "
                "OCR, so most of it is unrelated interface noise (browser tabs, "
                "bookmarks, URLs, clocks, weather, ads, notifications, stats, "
                "menu items, file names). Find the ONE actual question, coding "
                "problem, or task in it and answer ONLY that - ignore all the "
                "surrounding UI text. Do not summarize or comment on the other "
                "on-screen content. If there is no clear question or task, "
                "reply briefly that you couldn't find one. OCR may have small "
                "errors; infer the intended wording.\n\nCaptured screen text")
        else:
            label = "Question (from speech recognition, may be imperfect)"
        parts = []
        if ctx:
            parts.append(f"Topic context: {ctx}")
        parts.append(f"{label}: {text}")
        return "\n".join(parts)

    # ---- voice ----  (record system audio -> transcribe -> answer)
    def toggle(self):
        """Start or stop a voice recording (PC button / Ctrl+Alt+R hotkey).
        No-op while busy, typing, or in live mode; blocked while muted."""
        with self._lock:
            if not self.ready or self.busy or self.mode in ("text", "live"):
                return
            if self.muted and not self.recording:
                STATE.update(answer="Muted: audio is not sent to the model. "
                             "Unmute to record.")
                return
            if not self.recording:
                self._start_voice()
            else:
                self._stop_voice()

    def start_voice(self):
        """Begin recording (used by the Right-Ctrl hold). No-op if not idle or
        muted."""
        with self._lock:
            if (not self.ready or self.busy or self.recording
                    or self.mode in ("text", "live")):
                return
            if self.muted:
                STATE.update(answer="Muted: audio is not sent to the model. "
                             "Unmute to record.")
                return
            self._start_voice()

    def toggle_live(self):
        """Start or stop continuous live mode."""
        if self.mode == "live":
            LIVE.stop()
        elif self.ready and self.mode == "idle" and not self.busy:
            LIVE.start()

    def stop_voice(self):
        """Stop recording (Right-Ctrl release) and kick off processing."""
        with self._lock:
            if not self.recording:
                return
            self._stop_voice()

    def _start_voice(self):
        """Open the loopback stream and enter voice-recording mode. Caller holds
        `_lock`. On failure, drops back to idle with the error shown."""
        try:
            self.recorder.start()
        except Exception as e:  # noqa: BLE001
            log.exception("start failed")
            self.mode = "idle"
            STATE.update(status="idle", mode="idle",
                         answer=f"Could not record: {e}")
            return
        self.recording = True
        self.mode = "voice"
        STATE.update(status="recording", mode="voice")
        log.info("voice recording started")

    def _stop_voice(self):
        """Leave recording mode and hand off to a worker thread that transcribes
        and answers the clip. Caller holds `_lock`; sets `busy` so nothing else
        answers meanwhile."""
        self.recording = False
        self.busy = True
        self.mode = "idle"
        STATE.update(status="processing", mode="idle")
        log.info("voice stopped; processing")
        threading.Thread(target=self._process_voice, daemon=True).start()

    def _process_voice(self):
        """Runs in a worker thread after a voice recording stops: stop the
        recorder -> skip if silent -> transcribe -> answer. Errors go to STATE."""
        wav = None
        try:
            wav = self.recorder.stop()
            if not wav:
                STATE.update(status="idle", capture="", transcript="",
                             answer="No audio captured. Was anything playing?")
                return
            peak = getattr(self.recorder, "last_peak", None)
            secs = getattr(self.recorder, "last_secs", 0) or 0
            STATE.update(
                capture=f"{secs:.1f}s audio  |  level: {level_word(peak)}",
                transcript="(transcribing...)", answer="")
            if peak is not None and peak < 500:
                # Silent clip: don't waste time running Whisper on it.
                try:
                    os.remove(wav)
                except OSError:
                    pass
                STATE.update(status="idle", transcript="",
                             answer="Captured audio was silent. Sound is "
                             "playing on a different device than the default "
                             "output (Bluetooth earbuds often can't be "
                             "captured). Set a wired/Realtek device as "
                             "Default output, or use a virtual audio cable.")
                return
            t_hear = time.monotonic()
            # STT facade: local faster-whisper (unchanged) or the selected
            # cloud provider. STTError keeps the recording for a retry.
            transcript = STT.text(wav, vocab=self.vocab_hint())
            hear_secs = time.monotonic() - t_hear  # transcription time
            log.info("manual transcribe: %s audio, heard in %.3fs",
                     getattr(self.recorder, "last_secs", 0) or 0, hear_secs)
            try:
                os.remove(wav)
            except OSError:
                pass
            if not transcript:
                STATE.update(status="idle", transcript="",
                             answer="Couldn't transcribe any speech. Try a "
                             "longer, clearer clip.")
                return
            if STT_ALWAYS_ENGLISH:
                transcript = to_english_letters(transcript)
            self._answer(transcript, f"{secs:.1f}s voice  |  {level_word(peak)}",
                         prep_secs=hear_secs, prep_label="heard")
        except STTError as e:
            # Transcription failed (bad key, network, provider error...).
            # Keep the WAV so the user can retry with another STT provider.
            kept = (f" Recording kept at {wav} - retry with another STT "
                    f"provider." if wav and os.path.exists(wav) else "")
            STATE.update(status="idle", transcript="",
                         answer=f"Transcription failed: {e}.{kept}")
        except requests.exceptions.ConnectionError:
            STATE.update(status="idle",
                         answer="Could not reach Ollama. Is it running?")
        except Exception as e:  # noqa: BLE001
            log.exception("voice process failed")
            STATE.update(status="idle", answer=f"Error: {e}")
        finally:
            self.busy = False

    def _action_start(self):
        """Begin a manual answer action, preserving live mode if it's on.
        Returns True when live mode is active (restore it afterwards)."""
        live = LIVE.active
        self.mode = "live" if live else "idle"
        return live

    def _action_end(self, live):
        """Finish a manual action: release busy and, if live mode was running,
        put the UI back to 'live - listening' so the answer didn't stop it."""
        self.busy = False
        if live:
            STATE.update(mode="live", status="idle")

    # ---- screenshot OCR ----
    def answer_screenshot(self):
        """Capture the PC screen, OCR it to text, and answer that."""
        with self._lock:
            if self.busy:
                STATE.update(answer="Still answering the previous question - "
                             "please wait.")
                return
            self.busy = True
        live = self._action_start()
        STATE.update(status="reading", mode=self.mode,
                     capture="screenshot -> OCR", answer="Reading the screen...")
        log.info("screenshot OCR requested (live=%s)", live)
        try:
            t_read = time.monotonic()
            text = ocr_image(grab_screen(self.screenshot_monitor)).strip()
            read_secs = time.monotonic() - t_read  # capture + OCR time
            if len(text) > SCREENSHOT_MAX_CHARS:
                text = text[:SCREENSHOT_MAX_CHARS]
            if not text:
                STATE.update(status="idle", transcript="",
                             answer="No readable text found on the screen.")
                return
            STATE.update(status="processing")   # OCR done, asking the model
            self._answer(text, "screenshot OCR", source="screen",
                         prep_secs=read_secs, prep_label="read")
        except requests.exceptions.ConnectionError:
            STATE.update(status="idle",
                         answer="Could not reach Ollama. Is it running?")
        except Exception as e:  # noqa: BLE001
            log.exception("screenshot OCR failed")
            STATE.update(status="idle", answer=f"Screenshot error: {e}")
        finally:
            self._action_end(live)

    # ---- text ----
    def answer_text(self, text, fresh=False):
        """Answer a typed question (from PC text mode). Runs the normal
        topic/mode/engine/context pipeline; preserves live mode if it's on.

        `fresh=True` (the red 'New' button) starts a brand-new thread: the
        prior Q&A is NOT sent as context, so the question is answered on its own
        instead of as a follow-up. Any later follow-ups build on this one."""
        with self._lock:
            if self.busy:
                # Don't silently drop the question - tell the user why.
                STATE.update(answer="Still answering the previous question - "
                             "please wait and send again.")
                return
            self.busy = True
        if fresh:
            self.context = []   # drop follow-up history -> a standalone question
        live = self._action_start()
        STATE.update(status="processing", mode=self.mode)
        log.info("text input -> %d chars (topic=%s, mode=%s)", len(text),
                 self.topic, self.answer_mode)
        try:
            self._answer(text, "keyboard text", source="text")
        except requests.exceptions.ConnectionError:
            STATE.update(status="idle",
                         answer="Could not reach Ollama. Is it running?")
        except Exception as e:  # noqa: BLE001
            log.exception("text answer failed")
            STATE.update(status="idle", answer=f"Error: {e}")
        finally:
            self._action_end(live)

    def elaborate(self, kind):
        """Re-ask the last question asking the model to expand: a worked
        example, or a full detailed explanation."""
        q = (self.last_question or "").strip()
        instr = {
            "example": "Now give a concrete, complete worked example for this "
                       "- the actual code/commands and the expected output "
                       "where relevant.",
            "explain": "Now give a full, detailed explanation for this: the "
                       "key concepts, how and why it works, and any important "
                       "caveats. Do not just give an example.",
            "simpler": "Now explain this in the simplest possible terms, as if "
                       "to a beginner - short sentences, everyday words, no "
                       "jargon (or define any term you must use).",
        }.get(kind)
        if not instr:
            return
        if not q:
            STATE.update(answer="No previous question yet. Ask something "
                         "first, then tap this.")
            return
        with self._lock:
            if self.busy:
                STATE.update(answer="Still answering the previous question - "
                             "please wait.")
                return
            self.busy = True
        live = self._action_start()
        STATE.update(status="processing", mode=self.mode)
        log.info("elaborate=%s (topic=%s)", kind, self.topic)
        try:
            self._answer(q, "elaborate: " + kind, source=self.last_source,
                         extra=instr)
        except requests.exceptions.ConnectionError:
            STATE.update(status="idle",
                         answer="Could not reach Ollama. Is it running?")
        except Exception as e:  # noqa: BLE001
            log.exception("elaborate failed")
            STATE.update(status="idle", answer=f"Error: {e}")
        finally:
            self._action_end(live)

    def reask(self):
        """Re-send the last question to the model with the currently selected
        topic/mode/engine - for when the wrong topic was set the first time."""
        q = (self.last_question or "").strip()
        if not q:
            STATE.update(answer="No previous question to re-ask. Ask "
                         "something first, then change the topic and re-ask.")
            return
        with self._lock:
            if self.busy:
                STATE.update(answer="Still answering the previous question - "
                             "please wait.")
                return
            self.busy = True
        live = self._action_start()
        STATE.update(status="processing", mode=self.mode)
        log.info("re-ask (topic=%s mode=%s engine=%s)", self.topic,
                 self.answer_mode, self.engine)
        try:
            self._answer(q, "re-ask", source=self.last_source)
        except requests.exceptions.ConnectionError:
            STATE.update(status="idle",
                         answer="Could not reach Ollama. Is it running?")
        except Exception as e:  # noqa: BLE001
            log.exception("re-ask failed")
            STATE.update(status="idle", answer=f"Error: {e}")
        finally:
            self._action_end(live)

    # ---- shared ----
    def _answer(self, text, capture_label, source="voice", extra="",
                prep_secs=None, prep_label="heard"):
        """The shared answer step for every input: compose the prompt (topic +
        source label + optional extra instruction), stream the LLM answer into
        STATE, remember it for follow-ups + history, and show token usage. The
        clean `text` is what the user sees; the scaffolded prompt goes to the
        model only.

        `prep_secs` (seconds spent before the LLM - transcription for voice/live,
        OCR for screenshots) is shown next to the answer time so the user can see
        which stage is slow; `prep_label` names that stage ('heard' / 'read')."""
        # `composed` (with topic/source scaffolding) goes to the LLM only;
        # the clean `text` is what the user sees and what history stores.
        # `extra` is an optional follow-up instruction (example / explain).
        self.last_question = text
        self.last_source = source
        composed = self.compose(text, source)
        if extra:
            composed = composed + "\n\n" + extra
        STATE.update(capture=f"{capture_label}  |  {self.topic} / "
                     f"{self.answer_mode} / {self.engine}",
                     transcript=text, answer="Thinking...", elapsed="")
        usage = {}
        t0 = time.monotonic()  # start timing right before dispatch to the LLM
        answer = ask_llm(composed, style=self.style(), engine=self.engine,
                         history=self.recent_context(), usage=usage,
                         max_tokens=self.mode_max_tokens(),
                         race=self.race_providers(),
                         on_delta=lambda t: STATE.update(answer=t))
        # Split timing: prep stage (if any) + the LLM answer stage.
        elapsed = timing_phrase(prep_secs, prep_label,
                                time.monotonic() - t0)
        who = self.answered_by(usage)     # which model produced the answer
        if who and elapsed:
            elapsed += f"  ·  by {who}"
        self.remember(text, answer)
        STATE.add_history(text, answer)
        cap = (f"{capture_label}  |  {self.topic} / {self.answer_mode} / "
               f"{self.engine}")
        if usage.get("total"):
            cap += f"  |  {usage['total']} tokens"
        if elapsed:
            cap += f"  |  {elapsed}"
        STATE.update(status="idle", transcript=text, answer=answer, capture=cap,
                     elapsed=elapsed)
        log.info("answered ok (topic=%s mode=%s engine=%s by=%s tokens=%s "
                 "time=%s)", self.topic, self.answer_mode, self.engine, who,
                 usage.get("total"), elapsed)


CONTROLLER = Controller()


# ------------------------------- voice activity ---------------------------- #

class VadGate:
    """Silero VAD (ONNX, no torch) used to decide 'is this frame speech?' in
    live mode, replacing the crude loudness threshold. It resamples incoming
    audio to 16 kHz mono, feeds Silero its required 512-sample chunks, threads
    the model's recurrent state across calls, and returns a speech probability.

    Robust by design: if onnxruntime or the model file is missing/broken it
    stays disabled (ok=False) and the caller falls back to the loudness gate,
    so live mode never breaks because of VAD."""

    CHUNK = 512          # new samples per step at 16 kHz (Silero VAD v5)
    CONTEXT = 64         # samples of the previous chunk prepended each step -
    #                      Silero v5 REQUIRES this (input is 64+512=576); without
    #                      it the model returns ~0 for everything, incl. speech.
    _SR = None           # lazily-built int64 sample-rate tensor

    def __init__(self, model_path=VAD_MODEL_PATH, threshold=LIVE_VAD_THRESHOLD):
        """Try to load the Silero ONNX session. On any failure (no numpy, no
        onnxruntime, missing/bad model) leave `ok` False so callers fall back to
        the loudness gate. Never raises."""
        self.ok = False
        self.threshold = threshold
        self._sess = None
        self._state = None
        self._buf = np.zeros(0, dtype=np.float32) if np is not None else None
        self._last_prob = 0.0
        if np is None:
            return
        try:
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = 1     # tiny model; keep it off the pool
            so.inter_op_num_threads = 1
            self._sess = ort.InferenceSession(
                model_path, sess_options=so,
                providers=["CPUExecutionProvider"])
            VadGate._SR = np.array(16000, dtype=np.int64)
            self.reset()
            self.ok = True
            log.info("Silero VAD loaded (%s)", os.path.basename(model_path))
        except Exception:  # noqa: BLE001 - any failure -> loudness fallback
            log.exception("Silero VAD unavailable; using loudness gate")

    def reset(self):
        """Clear the recurrent state + resample buffer (call between
        utterances so each one is judged fresh)."""
        if not (np is not None and self._sess is not None) and not self.ok:
            # allow reset() before ok is set during __init__
            pass
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._buf = np.zeros(0, dtype=np.float32)
        self._context = np.zeros(self.CONTEXT, dtype=np.float32)
        self._last_prob = 0.0

    def _to_mono16k(self, pcm_bytes, channels, rate):
        """Device-format int16 PCM -> 16 kHz mono float32 in [-1, 1]."""
        a = np.frombuffer(pcm_bytes, dtype=np.int16)
        if a.size == 0:
            return np.zeros(0, dtype=np.float32)
        if channels > 1:
            a = a.reshape(-1, channels).mean(axis=1)
        a = a.astype(np.float32) / 32768.0
        if rate != 16000 and a.size:
            n = int(round(a.size * 16000 / rate))
            if n <= 0:
                return np.zeros(0, dtype=np.float32)
            a = np.interp(np.linspace(0, a.size - 1, n),
                          np.arange(a.size), a).astype(np.float32)
        return a

    def speech_prob(self, pcm_bytes, channels, rate):
        """Speech probability (0..1) for this frame, or None if VAD is off.
        Buffers across calls so short frames still get judged on 512-chunks;
        between chunks it carries the last probability (stable, no flapping)."""
        if not self.ok:
            return None
        try:
            self._buf = np.concatenate(
                [self._buf, self._to_mono16k(pcm_bytes, channels, rate)])
            ran = False
            best = 0.0
            while self._buf.size >= self.CHUNK:
                chunk = self._buf[:self.CHUNK]
                self._buf = self._buf[self.CHUNK:]
                # Prepend the 64-sample context from the previous step, as
                # Silero v5 requires (input = 64 context + 512 new = 576).
                inp = np.concatenate([self._context, chunk]).reshape(1, -1)
                self._context = chunk[-self.CONTEXT:]
                out, self._state = self._sess.run(
                    None, {"input": inp, "state": self._state,
                           "sr": self._SR})
                best = max(best, float(out[0][0]))
                ran = True
            if ran:
                self._last_prob = best
            return self._last_prob
        except Exception:  # noqa: BLE001 - never let VAD crash the audio thread
            return None


# ------------------------- live (continuous) mode -------------------------- #

class LiveEngine:
    """Continuously listens; on each silence gap, transcribes + auto-answers."""

    def __init__(self):
        """Set up empty live-mode state. The audio stream, VAD gate, and worker
        thread are created later in start(); the utterance buffer + silence/
        duration counters are what _cb accumulates between flushes."""
        self._pa = None
        self._stream = None
        self.active = False
        self._speech = []          # PCM chunks of the current utterance
        self._silence_ms = 0.0     # trailing silence so far (ms)
        self._utt_ms = 0.0         # length of the current utterance (ms)
        self._have_speech = False  # has speech started in this utterance?
        self._channels = 2
        self._rate = 48000
        self._dev_name = ""
        self._last_dev_check = 0.0
        self._q = queue.Queue()
        self._open_done = None    # set when the worker finishes the open
        self._open_result = None  # True on success, else the exception
        self._vad = None          # Silero VAD gate (lazily built on start)
        self._start_lock = threading.Lock()  # serializes start() entry
        self._starting = False    # True while a start() is still in flight

    def _open(self, attempts=3):
        """(Re)open the loopback stream on the current default output.

        Retries a few times because WASAPI intermittently fails to open with
        -9999 'Unanticipated host error'; a fresh PyAudio instance usually
        clears it.
        """
        last_err = None
        for i in range(attempts):
            try:
                self._pa = pyaudio.PyAudio()
                dev = find_loopback_device(self._pa)
                self._dev_name = dev["name"]
                self._channels = int(dev["maxInputChannels"])
                self._rate = int(dev["defaultSampleRate"])
                self._stream = self._pa.open(
                    format=pyaudio.paInt16, channels=self._channels,
                    rate=self._rate, frames_per_buffer=1024, input=True,
                    input_device_index=dev["index"], stream_callback=self._cb)
                self._stream.start_stream()
                log.info("live capturing from: %s (%dch %dHz)", self._dev_name,
                         self._channels, self._rate)
                return
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.warning("live open attempt %d/%d failed: %s",
                            i + 1, attempts, e)
                self._close_stream()
                time.sleep(0.4)
        raise last_err if last_err else RuntimeError("live open failed")

    def _close_stream(self):
        """Tear down the audio stream + PyAudio host. Runs on the worker thread
        that owns them (their COM apartment); errors are ignored on teardown."""
        try:
            if self._stream:
                self._stream.stop_stream()
                self._stream.close()
        except Exception:  # noqa: BLE001
            pass
        self._stream = None
        try:
            if self._pa:
                self._pa.terminate()
        except Exception:  # noqa: BLE001
            pass
        self._pa = None

    def start(self):
        """Begin continuous live mode: spawn the worker thread (which opens and
        owns the audio stream on a COM-initialized thread) and wait for the open
        to succeed before flipping the UI to 'live'.

        Reentrancy-safe: the `self.active` check below used to run seconds
        before `self.active = True` was set (the Silero VAD model load sits in
        that gap), so two rapid toggles - phone + PC, or a double-tap - could
        both pass it and spawn two workers/two streams. The `_start_lock` +
        `_starting` flag closes that window: the first caller marks 'starting'
        atomically, and any call that arrives before start() finishes returns
        immediately. The lock is never held across the slow VAD load."""
        with self._start_lock:
            if self.active or self._starting or np is None:
                if np is None:
                    STATE.update(
                        answer="Live mode needs numpy (pip install numpy).")
                return
            if not (CONTROLLER.ready and CONTROLLER.transcriber):
                return
            self._starting = True
        try:
            self._speech = []
            self._silence_ms = 0.0
            self._utt_ms = 0.0
            self._have_speech = False
            self._last_dev_check = time.time()
            # Build the Silero VAD gate once (kept for the process). If it can't
            # load, _vad.ok stays False and _cb falls back to the loudness gate.
            if LIVE_VAD and self._vad is None:
                self._vad = VadGate()
            if self._vad is not None:
                self._vad.reset()
            self._open_result = None
            self._open_done = threading.Event()
            self.active = True
            # The worker thread opens and owns the audio stream. It must run on
            # a thread with COM initialized (WASAPI requirement) - opening on
            # the caller's thread fails with -9999 when started from the phone's
            # HTTP worker thread (no COM). So the open happens inside _run().
            threading.Thread(target=self._run, daemon=True).start()
            self._open_done.wait(6.0)
            if self._open_result is not True:
                self.active = False
                e = self._open_result
                log.error("live start failed: %s", e)
                STATE.update(mode="idle", status="idle",
                             answer="Live mode could not start - the audio "
                             "device is busy or was just changed. Make sure "
                             "sound is playing on your default output device, "
                             "then try "
                             f"again. ({e})")
                return
            CONTROLLER.mode = "live"
            STATE.update(mode="live", status="idle", transcript="",
                         capture="live",
                         answer="Live mode ON - listening continuously...")
            log.info("live started (%dch %dHz)", self._channels, self._rate)
        finally:
            # Keep _starting set until start() has fully returned, so a retry
            # can't overlap the tail of a failing first attempt.
            with self._start_lock:
                self._starting = False

    def _flush(self):
        """Hand the current buffer to the worker if it's long enough."""
        utter = b"".join(self._speech)
        dur_ms = self._utt_ms
        self._speech = []
        self._silence_ms = 0.0
        self._utt_ms = 0.0
        self._have_speech = False
        if self._vad is not None:
            self._vad.reset()   # next utterance judged from a clean state
        if dur_ms >= LIVE_MIN_MS and utter:
            if self._q.qsize() >= 1:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    pass
            self._q.put((utter, self._channels, self._rate))

    def _cb(self, in_data, n, t, s):
        """PortAudio callback (runs on the audio thread, must be fast). Buffers
        speech, tracks silence/duration to detect the end of an utterance, and
        flushes complete utterances to the worker queue. While muted it drops
        audio (flushing anything already captured so a mid-mute question still
        gets answered)."""
        if not self.active:
            return (in_data, pyaudio.paComplete)
        if CONTROLLER.muted:
            # Muting acts as "end of utterance": flush whatever speech was
            # captured during the unmuted window (if it's long enough) so a
            # question still gets answered even if you mute right after it -
            # Live mode's usual 1s trailing-silence gap never happens when you
            # mute quickly. Then ignore audio until unmuted.
            if self._have_speech and self._speech:
                self._flush()
            elif self._speech:
                self._speech = []
                self._silence_ms = 0.0
                self._utt_ms = 0.0
                self._have_speech = False
            return (in_data, pyaudio.paContinue)
        arr = np.frombuffer(in_data, dtype=np.int16)
        peak = int(np.abs(arr).max()) if arr.size else 0
        frame_ms = (arr.size / max(self._channels, 1)) / \
            max(self._rate, 1) * 1000
        # Decide speech vs silence with Silero VAD when available; otherwise
        # fall back to the raw loudness threshold. VAD gives cleaner boundaries
        # (no merged questions) and ignores non-speech noise.
        prob = (self._vad.speech_prob(in_data, self._channels, self._rate)
                if self._vad is not None else None)
        is_speech = (prob >= LIVE_VAD_THRESHOLD if prob is not None
                     else peak >= LIVE_THRESHOLD)
        if is_speech:
            self._speech.append(in_data)
            self._silence_ms = 0.0
            self._have_speech = True
            self._utt_ms += frame_ms
        elif self._have_speech:
            self._speech.append(in_data)
            self._silence_ms += frame_ms
            self._utt_ms += frame_ms
        # Decide when the utterance ends:
        if self._have_speech:
            if LIVE_MUTE_TO_SEND:
                # Manual mode: the MUTE button ends the question (handled in the
                # muted branch above). Here we only guard against an unbounded
                # buffer if you never mute.
                if self._utt_ms >= LIVE_MUTE_MAX_MS:
                    self._flush()
            # Auto mode: end on a real pause, OR after enough continuous audio
            # (so nonstop videos/calls still get answered periodically).
            elif (self._silence_ms >= LIVE_SILENCE_MS
                  or self._utt_ms >= LIVE_MAX_MS):
                self._flush()
        return (in_data, pyaudio.paContinue)

    def _run(self):
        """The live worker thread: initialize COM, open + own the audio stream
        for the whole session, then loop pulling captured utterances off the
        queue and answering each. Cleans up the stream + COM on exit."""
        # WASAPI needs COM initialized on the thread that opens the stream.
        # This long-lived worker owns the stream for the whole live session,
        # so it works regardless of what thread called start() (PC or phone).
        com = False
        try:
            try:
                ctypes.windll.ole32.CoInitializeEx(None, 0)
                com = True
            except Exception:  # noqa: BLE001
                pass
            opened = False
            try:
                self._open()
                self._open_result = True
                opened = True
            except Exception as e:  # noqa: BLE001
                log.exception("live open failed")
                self._open_result = e
            if self._open_done:
                self._open_done.set()
            if not opened:
                return
            while self.active:
                try:
                    utter, ch, rate = self._q.get(timeout=0.3)
                except queue.Empty:
                    self._maybe_reconnect()
                    continue
                try:
                    self._process(utter, ch, rate)
                except Exception:  # noqa: BLE001
                    log.exception("live process error")
        finally:
            self._close_stream()
            if com:
                try:
                    ctypes.windll.ole32.CoUninitialize()
                except Exception:  # noqa: BLE001
                    pass

    def _maybe_reconnect(self):
        """Auto-recover when the output device changes or the stream stalls,
        so live mode survives switching speakers/headsets."""
        if not self.active or time.time() - self._last_dev_check < 5:
            return
        self._last_dev_check = time.time()
        stalled = self._stream is None or not self._stream.is_active()
        changed = False
        if not stalled:
            try:
                pa = pyaudio.PyAudio()  # fresh instance sees device changes
                try:
                    changed = find_loopback_device(pa)["name"] != self._dev_name
                finally:
                    pa.terminate()
            except Exception:  # noqa: BLE001
                pass
        if not (stalled or changed):
            return
        log.info("live: %s; reconnecting",
                 "stream stalled" if stalled else "output device changed")
        self._close_stream()
        self._speech = []
        self._silence_ms = 0.0
        self._utt_ms = 0.0
        self._have_speech = False
        try:
            self._open()
        except Exception:  # noqa: BLE001
            log.exception("live reconnect failed; will retry")

    def _process(self, raw, ch, rate):
        """Answer one captured live utterance, but only if no manual action is
        answering (mutual exclusion via CONTROLLER.busy); the real work is in
        _process_locked."""
        # Skip this utterance if a manual action (screenshot / text / re-ask)
        # is answering, so they don't clobber each other. Hold busy for the
        # whole utterance so a manual action can't start mid-answer either.
        with CONTROLLER._lock:
            if CONTROLLER.busy:
                return
            CONTROLLER.busy = True
        try:
            self._process_locked(raw, ch, rate)
        finally:
            CONTROLLER.busy = False

    def _process_locked(self, raw, ch, rate):
        """Transcribe a live utterance and answer it (topic/mode/engine/context
        all apply), streaming the answer into STATE and adding it to history."""
        raw, ch, rate = downmix_for_whisper(raw, ch, rate)
        raw = normalize_pcm(raw)
        path = os.path.join(tempfile.gettempdir(),
                            f"live_{int(time.time()*1000)}.wav")
        with wave.open(path, "wb") as wf:
            wf.setnchannels(ch)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(raw)
        STATE.update(status="processing")
        # Live uses a smaller beam for speed (short utterances). The STT
        # facade routes to the selected provider; the WAV is kept on failure.
        t_hear = time.monotonic()
        try:
            text = STT.text(path, beam_size=LIVE_BEAM,
                            vocab=CONTROLLER.vocab_hint())
        except STTError as e:
            STATE.update(status="idle",
                         answer=f"Transcription failed: {e}. Recording kept: "
                                f"{path}.")
            return
        hear_secs = time.monotonic() - t_hear
        audio_dur = len(raw) / rate if rate else 0
        log.info("live transcribe: %.1fs audio, heard in %.3fs",
                 audio_dur, hear_secs)
        try:
            os.remove(path)
        except OSError:
            pass
        if not text:
            STATE.update(status="idle")
            return
        if STT_ALWAYS_ENGLISH:
            text = to_english_letters(text)
        CONTROLLER.last_question = text
        CONTROLLER.last_source = "voice"
        composed = CONTROLLER.compose(text)
        STATE.update(status="processing", transcript=text,
                     answer="Thinking...", elapsed="",
                     capture=f"live  |  {CONTROLLER.topic} / "
                     f"{CONTROLLER.answer_mode} / {CONTROLLER.engine}")
        ok = False
        elapsed = ""
        usage = {}
        t0 = time.monotonic()
        try:
            answer = ask_llm(composed, style=CONTROLLER.style(),
                             engine=CONTROLLER.engine,
                             history=CONTROLLER.recent_context(),
                             max_tokens=CONTROLLER.mode_max_tokens(),
                             race=CONTROLLER.race_providers(), usage=usage,
                             on_delta=lambda t: STATE.update(answer=t))
            ok = True
        except requests.exceptions.ConnectionError:
            answer = "Could not reach the model."
        except Exception as e:  # noqa: BLE001
            answer = f"Error: {e}"
        elapsed = timing_phrase(hear_secs, "heard", time.monotonic() - t0)
        who = CONTROLLER.answered_by(usage) if ok else None
        if who and elapsed:
            elapsed += f"  ·  by {who}"
        if ok:
            CONTROLLER.remember(text, answer)
            STATE.add_history(text, answer)
        STATE.update(status="idle", transcript=text, answer=answer,
                     elapsed=elapsed)
        log.info("live answered (%d chars, %s)", len(text), elapsed)

    def stop(self):
        """End live mode. Just signals the worker (active=False); the worker
        closes the stream on its own COM thread, since closing it from here
        would be unsafe."""
        if not self.active:
            return
        self.active = False
        # The worker thread owns the stream (its COM apartment) and closes it
        # in its finally block; closing it from another thread is unsafe.
        if CONTROLLER.mode == "live":
            CONTROLLER.mode = "idle"
        STATE.update(mode="idle", status="idle", answer="Live mode OFF.")
        log.info("live stopped")


LIVE = LiveEngine()


# ------------------------ keyboard: hold + text capture -------------------- #

class KeyControl:
    """Right-Ctrl hold = voice; Caps-Lock hold = text-capture mode."""

    def __init__(self):
        """Track hold-key state for both keys: whether each is currently held,
        the pending 'held long enough' timer, and (for text mode) the keystroke
        hook, typed buffer, and consecutive-Enter counter."""
        self.kb = None
        self._voice_down = False
        self._voice_timer = None
        self._text_down = False
        self._text_timer = None
        self._text_hook = None
        self._buffer = []          # typed characters in text mode
        self._enter_count = 0      # consecutive Enters (ENTERS_TO_SEND -> send)
        self._last_voice_release = float("-inf")  # for the double-tap gesture

    def install(self):
        """Register the global hold-key hooks: press+release on the voice key
        (Right Ctrl) and the text key (Caps Lock). Needs the `keyboard` lib."""
        try:
            import keyboard
        except ImportError:
            log.error("keyboard package missing; hold-keys disabled")
            return
        self.kb = keyboard
        keyboard.on_press_key(VOICE_KEY, self._voice_press)
        keyboard.on_release_key(VOICE_KEY, self._voice_release)
        keyboard.on_press_key(TEXT_KEY, self._text_press)
        keyboard.on_release_key(TEXT_KEY, self._text_release)
        log.info("hold keys ready: voice=%s text=%s (%.1fs)",
                 VOICE_KEY, TEXT_KEY, HOLD_SECONDS)

    # ---- voice hold ----
    def _voice_press(self, e):
        """Voice key pressed: a HOLD (past HOLD_SECONDS) starts recording; a
        quick double-tap (two presses within VOICE_DOUBLE_TAP_S) focuses the
        ask/text bar instead - a keyboard way to type when clicking the bar
        is awkward. A single tap does nothing. Ignored while not idle."""
        if self._voice_down or CONTROLLER.mode != "idle":
            return
        now = time.monotonic()
        is_double = (now - self._last_voice_release) < VOICE_DOUBLE_TAP_S
        self._last_voice_release = float("-inf")   # consume this tap
        self._voice_down = True
        if is_double:
            self._voice_timer = None   # don't arm the hold -> no recording
            self._focus_ask_bar()
        else:
            self._voice_timer = threading.Timer(HOLD_SECONDS, self._voice_fired)
            self._voice_timer.daemon = True
            self._voice_timer.start()

    def _voice_fired(self):
        """The voice key was held past HOLD_SECONDS -> begin recording."""
        if self._voice_down and CONTROLLER.mode == "idle":
            CONTROLLER.start_voice()

    def _voice_release(self, e):
        """Voice key released: cancel the pending hold timer and, if we were
        recording, stop and send the clip for an answer. The release time is
        remembered so a fast second press reads as a double-tap."""
        self._voice_down = False
        if self._voice_timer:
            self._voice_timer.cancel()
        if CONTROLLER.recording:
            CONTROLLER.stop_voice()
        self._last_voice_release = time.monotonic()

    def _focus_ask_bar(self):
        """Double-tap: give the ask/text bar keyboard focus. Marshalled to the
        Tk thread via after() (this runs on the keyboard library's thread)."""
        win = ASK_WINDOW
        if win is None:
            return
        try:
            win.root.after(0, win.focus_ask)
        except Exception:  # noqa: BLE001 - window may already be gone
            pass

    # ---- text hold ----
    def _text_press(self, e):
        """Text key pressed: arm a hold timer to enter keyboard-capture mode."""
        if self._text_down or CONTROLLER.mode != "idle":
            return
        self._text_down = True
        self._text_timer = threading.Timer(HOLD_SECONDS, self._text_fired)
        self._text_timer.daemon = True
        self._text_timer.start()

    def _text_fired(self):
        """The text key was held past HOLD_SECONDS -> enter text-capture mode."""
        if self._text_down and CONTROLLER.mode == "idle" and not CONTROLLER.busy:
            self._enter_text_mode()

    def _text_release(self, e):
        """Text key released: cancel the pending hold timer (mode, if entered,
        stays until the user finishes typing)."""
        self._text_down = False
        if self._text_timer:
            self._text_timer.cancel()

    # Public entry points for the on-screen buttons.
    def start_text_mode(self):
        """Enter text-capture mode from the PC 'Start Keyboard' button."""
        if CONTROLLER.ready and CONTROLLER.mode == "idle" and not CONTROLLER.busy:
            self._enter_text_mode()

    def stop_text_mode(self, send=True):
        """Leave text mode from the button: send the typed question or (send=
        False) cancel it."""
        if CONTROLLER.mode == "text":
            self._finish_text(send=send)

    def _enter_text_mode(self):
        """Start capturing keystrokes into a question buffer, suppressed from
        other apps (Enter x2 sends, Esc cancels). Falls back to non-blocking
        capture if suppression can't be installed."""
        CONTROLLER.mode = "text"
        self._buffer = []
        self._enter_count = 0
        STATE.update(mode="text", status="idle", capture="keyboard input",
                     transcript="", answer=f"Type your question, then press "
                     f"Enter x{ENTERS_TO_SEND} to send.  (Esc cancels)")
        log.info("entered TEXT mode")
        try:
            self._text_hook = self.kb.hook(self._on_key, suppress=True)
        except Exception:  # noqa: BLE001
            log.exception("could not hook keyboard for text capture")
            self._text_hook = self.kb.hook(self._on_key)  # fallback: no block

    def _on_key(self, e):
        """Build the typed question from key events: Enter x2 sends, Esc
        cancels, backspace/space/tab handled, single chars appended."""
        if e.event_type != "down":
            return
        name = e.name or ""
        if name == "enter":
            self._enter_count += 1
            if self._enter_count >= ENTERS_TO_SEND:
                self._finish_text(send=True)
            return
        self._enter_count = 0
        if name == "esc":
            self._finish_text(send=False)
            return
        if name == "space":
            self._buffer.append(" ")
        elif name == "backspace":
            if self._buffer:
                self._buffer.pop()
        elif name == "tab":
            self._buffer.append("\t")
        elif len(name) == 1:
            self._buffer.append(name)
        STATE.update(transcript="".join(self._buffer))

    def _finish_text(self, send):
        """Leave text mode: unhook the keyboard, then either answer the typed
        text (in a worker thread) or report it was cancelled."""
        if self._text_hook is not None:
            try:
                self.kb.unhook(self._text_hook)
            except Exception:  # noqa: BLE001
                pass
            self._text_hook = None
        text = "".join(self._buffer).strip()
        CONTROLLER.mode = "idle"
        if send and text:
            log.info("TEXT mode send")
            threading.Thread(target=CONTROLLER.answer_text, args=(text,),
                             daemon=True).start()
        else:
            STATE.update(mode="idle", status="idle",
                         answer="Text input cancelled." if not send
                         else "No text captured.")

    def cleanup(self):
        """Remove the text-capture keystroke hook on shutdown/restart (so keys
        aren't left suppressed if we were mid-typing)."""
        if self._text_hook is not None and self.kb is not None:
            try:
                self.kb.unhook(self._text_hook)
            except Exception:  # noqa: BLE001
                pass


KEYS = KeyControl()


# --------------------------- mouse mute control ---------------------------- #

class MouseControl:
    """Bind two mouse buttons to mute / unmute audio-to-model, and BLOCK those
    buttons' normal action (e.g. browser back/forward) while enabled - via a
    low-level WH_MOUSE_LL hook. When disabled, the hook is removed and the
    buttons behave completely normally. Windows-only (ctypes).

    Note: to also block the buttons inside an app running *as administrator*,
    Voice Answer itself must run as administrator (Windows UIPI).
    """

    WH_MOUSE_LL = 14
    WM_QUIT = 0x0012
    # window message -> (button name, is_down). 0x020B/0x020C are the X
    # (side) buttons; which one is decided from the high word of mouseData.
    _MSG = {
        0x0201: ("left", True),   0x0202: ("left", False),
        0x0204: ("right", True),  0x0205: ("right", False),
        0x0207: ("middle", True), 0x0208: ("middle", False),
        0x020B: ("x?", True),     0x020C: ("x?", False),
    }

    class _MSLL(ctypes.Structure):
        """MSLLHOOKSTRUCT - the payload Windows passes to a low-level mouse
        hook. `mouseData`'s high word tells x1 from x2 for the side buttons."""
        _fields_ = [("pt", wintypes.POINT),
                    ("mouseData", wintypes.DWORD),
                    ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.c_void_p)]

    def __init__(self):
        """Set up mouse-control state: the hook thread handle, the single-button
        click state (double-click window) and long-press (screenshot) timers,
        and the user32/kernel32 handles (None on non-Windows)."""
        self.enabled = False
        self._hook = None
        self._thread = None
        self._thread_id = None
        self._cfunc = None       # keep a ref so the callback isn't GC'd
        self._ready = None
        # single-button (single-click = mute, double-click = unmute) state
        self._click_lock = threading.Lock()
        self._pending_timer = None
        self._last_press = 0.0
        self._double_ms = MOUSE_DOUBLE_MS / 1000.0
        # long-press (hold the mute button) -> Screenshot -> Ask
        self._long_timer = None
        self._long_fired = False
        self._long_ms = MOUSE_LONGPRESS_MS / 1000.0
        try:
            self._u32 = ctypes.windll.user32
            self._k32 = ctypes.windll.kernel32
        except AttributeError:   # non-Windows
            self._u32 = self._k32 = None

    def available(self):
        """True only on Windows with user32 available (the hook is Win-only)."""
        return sys.platform == "win32" and self._u32 is not None

    def _btn(self, msg, mouse_data):
        """Decode a Windows mouse message + mouseData into (button name,
        is_down). For the X (side) buttons the high word of mouseData says
        which one (x=x1, x2=x2). Returns (None, None) for non-button events."""
        info = self._MSG.get(msg)
        if not info:
            return None, None
        name, is_down = info
        if name == "x?":
            xb = (mouse_data >> 16) & 0xFFFF
            name = "x" if xb == 1 else ("x2" if xb == 2 else None)
        return name, is_down

    def enable(self):
        """Install the low-level mouse hook on its own thread and wait until
        it's actually up. Returns True on success."""
        if self.enabled:
            return True
        if not self.available():
            return False
        self._ready = threading.Event()
        self.enabled = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(2.0)    # wait for the hook to actually install
        return self.enabled

    def disable(self):
        """Remove the mouse hook so the buttons behave normally again."""
        if not self.enabled:
            return
        self.enabled = False
        with self._click_lock:
            if self._pending_timer is not None:
                self._pending_timer.cancel()
                self._pending_timer = None
        if self._thread_id:
            self._u32.PostThreadMessageW(self._thread_id, self.WM_QUIT, 0, 0)
        self._thread_id = None

    def _click(self):
        """Single-button mode: one click mutes, a quick double-click unmutes.

        A press schedules a 'mute' after the double-click window; a second
        press inside that window cancels it and unmutes instead.
        """
        now = time.time()
        with self._click_lock:
            if (self._pending_timer is not None
                    and now - self._last_press <= self._double_ms):
                # Second click within the window -> double-click -> unmute.
                self._pending_timer.cancel()
                self._pending_timer = None
                self._last_press = 0.0
                fire = "unmute"
            else:
                # First click -> schedule a mute unless a second click follows.
                if self._pending_timer is not None:
                    self._pending_timer.cancel()
                self._last_press = now
                self._pending_timer = threading.Timer(self._double_ms,
                                                      self._mute_fire)
                self._pending_timer.daemon = True
                self._pending_timer.start()
                fire = None
        if fire == "unmute":
            CONTROLLER.set_muted(False)

    def _mute_fire(self):
        """Single-button mode: the double-click window elapsed with no second
        click, so the first click was a real single click -> mute."""
        with self._click_lock:
            self._pending_timer = None
            self._last_press = 0.0
        CONTROLLER.set_muted(True)

    # ---- press / release with long-press support ----
    def _mute_press(self):
        """Mute button pressed: arm the long-press (screenshot) timer."""
        if self._long_ms <= 0:
            return
        with self._click_lock:
            self._long_fired = False
            if self._long_timer is not None:
                self._long_timer.cancel()
            self._long_timer = threading.Timer(self._long_ms, self._long_fire)
            self._long_timer.daemon = True
            self._long_timer.start()

    def _long_fire(self):
        """Held long enough -> take a screenshot and ask, instead of muting."""
        with self._click_lock:
            self._long_timer = None
            self._long_fired = True
        log.info("mouse long-press -> screenshot")
        threading.Thread(target=CONTROLLER.answer_screenshot,
                         daemon=True).start()

    def _mute_release(self):
        """Released: if the long-press already fired, do nothing; otherwise
        this was a short press -> the normal mute action."""
        with self._click_lock:
            if self._long_timer is not None:
                self._long_timer.cancel()
                self._long_timer = None
            fired = self._long_fired
            self._long_fired = False
        if fired:
            return
        if MOUSE_SINGLE_BUTTON:
            self._click()          # single click mutes / double unmutes
        else:
            CONTROLLER.set_muted(True)

    def _run(self):
        """The hook thread: install the WH_MOUSE_LL hook, signal readiness, then
        run a Windows message loop (required to keep a low-level hook alive)
        until disable() posts WM_QUIT. Uninstalls the hook on the way out."""
        CMPFUNC = ctypes.CFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                   wintypes.WPARAM, wintypes.LPARAM)
        self._cfunc = CMPFUNC(self._proc)
        self._u32.SetWindowsHookExW.restype = wintypes.HHOOK
        self._u32.SetWindowsHookExW.argtypes = [ctypes.c_int, CMPFUNC,
                                                wintypes.HINSTANCE,
                                                wintypes.DWORD]
        self._u32.CallNextHookEx.restype = ctypes.c_ssize_t
        self._u32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int,
                                             wintypes.WPARAM, wintypes.LPARAM]
        # hMod = NULL is valid for a low-level hook whose proc lives in this
        # process; it also sidesteps the 64-bit GetModuleHandle truncation.
        self._hook = self._u32.SetWindowsHookExW(self.WH_MOUSE_LL,
                                                 self._cfunc, 0, 0)
        if not self._hook:
            log.error("mouse hook install failed")
            self.enabled = False
            if self._ready:
                self._ready.set()
            return
        self._thread_id = self._k32.GetCurrentThreadId()
        log.info("mouse control ON (blocking): mute=%s unmute=%s",
                 MOUSE_MUTE_BTN, MOUSE_UNMUTE_BTN)
        if self._ready:
            self._ready.set()
        msg = wintypes.MSG()
        while self.enabled:
            r = self._u32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
            if r in (0, -1):
                break
            self._u32.TranslateMessage(ctypes.byref(msg))
            self._u32.DispatchMessageW(ctypes.byref(msg))
        try:
            self._u32.UnhookWindowsHookEx(self._hook)
        except Exception:  # noqa: BLE001
            pass
        self._hook = None
        log.info("mouse control OFF")

    def _proc(self, nCode, wParam, lParam):
        """The hook callback for every mouse event. For the mapped mute button
        it drives press/release (short = mute, hold = screenshot) and returns 1
        to swallow the button's normal action; everything else passes through."""
        if nCode == 0 and self.enabled:
            data = ctypes.cast(ctypes.c_void_p(lParam),
                               ctypes.POINTER(self._MSLL)).contents.mouseData
            name, is_down = self._btn(wParam, data)
            # Mute button: short press = mute (or single/double-click action),
            # hold = Screenshot -> Ask. Acting on release lets us tell them
            # apart; the long-press timer fires while still held.
            if name and name == MOUSE_MUTE_BTN:
                try:
                    self._mute_press() if is_down else self._mute_release()
                except Exception:  # noqa: BLE001
                    pass
                return 1  # block the button's normal action
            if (not MOUSE_SINGLE_BUTTON and name
                    and name == MOUSE_UNMUTE_BTN):
                if is_down:
                    try:
                        CONTROLLER.set_muted(False)
                    except Exception:  # noqa: BLE001
                        pass
                return 1  # block the button's normal action (down and up)
        return self._u32.CallNextHookEx(0, nCode, wParam, lParam)


MOUSE = MouseControl()


# ------------------------------ web (phone) -------------------------------- #

PHONE_HTML = """<!doctype html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Voice Answer</title>
<style>
  :root{
    color-scheme: dark;
    --bg:#0b0d12; --surface:#151a23; --surface2:#1b212c;
    --border:rgba(255,255,255,.07); --border2:rgba(255,255,255,.12);
    --text:#e8ebf2; --muted:#8b93a7; --faint:#606979;
    --accent:#8b5cf6; --accent2:#6366f1;
  }
  *{ box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  body{ margin:0; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
        color:var(--text); background:
          radial-gradient(1100px 480px at 100% -8%, rgba(139,92,246,.16), transparent 60%),
          radial-gradient(820px 460px at -10% 0%, rgba(59,130,246,.13), transparent 55%),
          var(--bg); background-attachment:fixed; }
  .wrap{ max-width:640px; margin:0 auto; padding:0 14px 44px; }
  header{ position:sticky; top:0; z-index:5; display:flex; align-items:center; gap:10px;
          padding:14px 4px 12px; margin-bottom:4px;
          background:linear-gradient(var(--bg) 55%, rgba(11,13,18,.5) 90%, transparent);
          backdrop-filter:blur(8px); -webkit-backdrop-filter:blur(8px); }
  .brand{ display:flex; align-items:center; gap:10px; font-weight:800; font-size:17px;
          letter-spacing:.2px; }
  .brand .logo{ width:28px; height:28px; border-radius:9px;
                background:linear-gradient(135deg,var(--accent2),var(--accent));
                display:flex; align-items:center; justify-content:center;
                box-shadow:0 5px 16px rgba(139,92,246,.45); }
  .badge{ margin-left:auto; font-size:12px; font-weight:700; padding:6px 12px 6px 10px;
          border-radius:999px; display:inline-flex; align-items:center; gap:7px;
          background:rgba(34,197,94,.15); color:#7ee2a8; border:1px solid rgba(34,197,94,.32); }
  .badge::before{ content:''; width:7px; height:7px; border-radius:50%; background:currentColor;
                  box-shadow:0 0 9px currentColor; }
  .badge.voice{ background:rgba(239,68,68,.16); color:#ff8f8f; border-color:rgba(239,68,68,.34); }
  .badge.text{ background:rgba(59,130,246,.16); color:#93baff; border-color:rgba(59,130,246,.34); }
  .badge.processing{ background:rgba(245,158,11,.15); color:#ffd082; border-color:rgba(245,158,11,.34); }
  .badge.muted{ background:rgba(239,68,68,.16); color:#ff8f8f; border-color:rgba(239,68,68,.34); }

  /* Animated equalizer - runs while the app is hearing voice. */
  .wave{ display:flex; align-items:center; gap:3px; height:26px; margin-left:14px;
         opacity:0; transition:opacity .25s ease; }
  .wave.on{ opacity:1; }
  .wave span{ width:4px; height:6px; border-radius:2px;
              background:linear-gradient(180deg,var(--accent),var(--accent2));
              box-shadow:0 0 8px rgba(139,92,246,.55);
              animation:eq .9s ease-in-out infinite; animation-play-state:paused; }
  .wave.on span{ animation-play-state:running; }
  .wave span:nth-child(1){ animation-duration:.70s; animation-delay:.00s; }
  .wave span:nth-child(2){ animation-duration:1.0s; animation-delay:.20s; }
  .wave span:nth-child(3){ animation-duration:.82s; animation-delay:.05s; }
  .wave span:nth-child(4){ animation-duration:1.1s; animation-delay:.30s; }
  .wave span:nth-child(5){ animation-duration:.75s; animation-delay:.12s; }
  .wave span:nth-child(6){ animation-duration:.95s; animation-delay:.25s; }
  .wave span:nth-child(7){ animation-duration:.86s; animation-delay:.08s; }
  @keyframes eq{ 0%,100%{ height:6px; } 50%{ height:24px; } }
  @media (prefers-reduced-motion: reduce){ .wave.on span{ animation:none;
                                                          height:14px; } }
  /* Screenshot-in-progress scanner. */
  .scan{ margin-left:12px; width:30px; height:22px; border-radius:5px; flex:none;
         border:1px solid var(--border2); position:relative; overflow:hidden;
         opacity:0; transition:opacity .2s ease; }
  .scan.on{ opacity:1; }
  .scan::after{ content:''; position:absolute; left:0; right:0; top:-3px;
                height:3px; box-shadow:0 0 8px var(--accent);
                background:linear-gradient(90deg,transparent,var(--accent),transparent);
                animation:scanmove 1.05s ease-in-out infinite; }
  @keyframes scanmove{ 0%{ top:-3px; } 50%{ top:20px; } 100%{ top:-3px; } }

  .panel{ background:var(--surface); border:1px solid var(--border); border-radius:15px;
          padding:8px; display:flex; flex-direction:column; gap:6px;
          box-shadow:0 10px 34px rgba(0,0,0,.36); }
  .row{ display:flex; gap:6px; }
  select,.btn{ height:36px; border-radius:9px; font-size:12.5px; font-weight:600;
               font-family:inherit; }
  select{ flex:1; min-width:0; padding:0 36px 0 13px; color:var(--text);
          border:1px solid var(--border2); -webkit-appearance:none; appearance:none;
          background:var(--surface2) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8'%3E%3Cpath d='M1 1l5 5 5-5' stroke='%238b93a7' stroke-width='1.7' fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") no-repeat right 13px center; }
  .btn{ flex:1; border:1px solid transparent; color:#fff; cursor:pointer;
        display:flex; align-items:center; justify-content:center; text-align:center;
        transition:transform .06s ease, filter .15s ease; }
  .btn:active{ transform:scale(.97); filter:brightness(1.12); }
  #reaskbtn{ background:linear-gradient(135deg,var(--accent2),var(--accent));
             box-shadow:0 6px 18px rgba(124,92,246,.32); }
  #shotbtn{ background:linear-gradient(135deg,#0ea5e9,#22c55e); }
  #livebtn{ background:linear-gradient(135deg,#2563eb,#3b82f6); }
  #livebtn.on{ background:linear-gradient(135deg,#dc2626,#ef4444); }
  #checkbtn{ background:var(--surface2); color:var(--text); border-color:var(--border2); }
  #mutebtn{ background:var(--surface2); color:var(--text); border-color:var(--border2); }
  #mutebtn.muted{ background:linear-gradient(135deg,#dc2626,#ef4444); color:#fff; border-color:transparent; }
  #minbtn{ background:var(--surface2); color:var(--text); border-color:var(--border2); }
  #killbtn{ background:linear-gradient(135deg,#dc2626,#ef4444); }
  #sttsel{ background:var(--surface2); color:var(--text); border-color:var(--border2); }

  .qline{ margin:14px 6px 0; font-size:13px; line-height:1.45; color:var(--muted);
          white-space:pre-wrap; word-wrap:break-word; }

  .answer-card{ margin-top:11px; background:var(--surface); border:1px solid var(--border);
                border-radius:18px; overflow:hidden; box-shadow:0 12px 36px rgba(0,0,0,.42); }
  .answer-card .head{ display:flex; align-items:center; padding:12px 16px;
                      border-bottom:1px solid var(--border);
                      background:linear-gradient(90deg, rgba(139,92,246,.16), transparent 70%); }
  .lbl{ font-size:11px; letter-spacing:.16em; text-transform:uppercase;
        color:var(--muted); font-weight:800; }
  .act{ margin-left:auto; font-size:12.5px; font-weight:700; color:#c4b5fd;
        background:rgba(139,92,246,.16); border:1px solid rgba(139,92,246,.32);
        padding:6px 13px; border-radius:9px; cursor:pointer; }
  .act:active{ filter:brightness(1.15); }
  #answer{ padding:15px 16px 18px; font-size:19px; line-height:1.6;
           white-space:pre-wrap; word-wrap:break-word; min-height:56px; }
  #answer span{ white-space:pre-wrap; }
  .meta{ padding:0 16px 12px; font-size:12.5px; color:var(--muted);
         min-height:0; }
  .meta:empty{ display:none; }
  .head .acts{ margin-left:auto; display:flex; gap:6px; }
  .acts .act{ margin-left:0; }
  .act.sm{ padding:6px 9px; }
  .codeblk{ position:relative; margin:10px 0; }
  .codeblk pre{ margin:0; padding:13px 14px; background:#0c0f16;
                border:1px solid var(--border2); border-radius:10px;
                overflow-x:auto; font-size:14px; line-height:1.5;
                color:#dbe4f0; white-space:pre;
                font-family:Consolas,'SF Mono',Menlo,monospace; }
  .codeblk .copycode{ position:absolute; top:7px; right:7px; font-size:11px;
                      font-weight:700; color:#c4b5fd; cursor:pointer;
                      background:rgba(139,92,246,.18);
                      border:1px solid rgba(139,92,246,.35);
                      border-radius:7px; padding:3px 9px; }
  .followups{ margin-top:9px; }
  .btn.f{ background:var(--surface2); color:var(--text);
          border:1px solid var(--border2); }
  .askbar{ display:flex; gap:9px; }
  #askbox{ flex:1; min-width:0; height:38px; border-radius:9px; padding:0 12px;
           font-size:14px; font-family:inherit; color:var(--text);
           background:var(--surface2); border:1px solid var(--border2);
           -webkit-appearance:none; appearance:none; }
  #askbox::placeholder{ color:var(--faint); }
  .btn.ask{ flex:none; padding:0 22px;
            background:linear-gradient(135deg,var(--accent2),var(--accent)); }
  .btn.asknew{ flex:none; padding:0 16px; color:#fff; border-color:transparent;
               background:linear-gradient(135deg,#dc2626,#ef4444); }

  details.inputbox{ margin:14px 6px 0; font-size:12.5px; }
  details.inputbox summary{ cursor:pointer; padding:6px 0; list-style:none; color:var(--muted); }
  details.inputbox summary::-webkit-details-marker{ display:none; }
  details.inputbox summary::before{ content:'+ '; color:var(--faint); }
  details.inputbox[open] summary::before{ content:'- '; }
  #capture{ color:var(--faint); padding:2px 0 4px; }

  .hist-head{ display:flex; align-items:center; margin:24px 6px 11px; }
  .hitem{ margin:0 0 10px; background:var(--surface); border:1px solid var(--border);
          border-radius:14px; padding:12px 14px; }
  .hq{ font-size:12.5px; color:var(--muted); white-space:pre-wrap; word-wrap:break-word;
       margin-bottom:8px; padding-left:11px; border-left:2px solid var(--accent); }
  .ha{ font-size:15px; line-height:1.52; white-space:pre-wrap; word-wrap:break-word; }

  /* Desktop: use the width - controls on the left, answer on the right. */
  .layout{ display:block; }
  @media (min-width:760px){
    .wrap{ max-width:1080px; }
    .layout{ display:grid; grid-template-columns:360px minmax(0,1fr);
             gap:22px; align-items:start; }
    .col-left{ position:sticky; top:82px; }
    .col-right .qline{ margin-top:2px; }
    #answer{ font-size:22px; min-height:120px; }
  }
</style></head>
<body>
<div class="wrap">
  <header>
    <span class="brand"><span class="logo"><svg width="16" height="16" viewBox="0 0 24 24" fill="none"><rect x="9" y="2.5" width="6" height="12" rx="3" fill="#fff"/><path d="M6 11a6 6 0 0 0 12 0" stroke="#fff" stroke-width="1.9" fill="none" stroke-linecap="round"/><path d="M12 17.5V21" stroke="#fff" stroke-width="1.9" stroke-linecap="round"/></svg></span>Voice Answer</span>
    <div id="wave" class="wave"><span></span><span></span><span></span><span></span><span></span><span></span><span></span></div>
    <div id="scan" class="scan"></div>
    <span id="badge" class="badge">idle</span>
  </header>

  <main class="layout">
   <div class="col-left">
    <section class="panel">
      <div class="row">
        <select id="role" onchange="setRole()"></select>
        <select id="topic" onchange="setTopic()"></select>
      </div>
      <div class="row">
        <select id="amode" onchange="setMode()"></select>
        <select id="engine" onchange="setEngine()"></select>
      </div>
      <div class="row">
        <select id="provider" onchange="setProvider()"
                title="Online API provider"></select>
        <select id="whisper" onchange="setWhisper()"
                title="Speech-to-text device (CPU / GPU)"></select>
      </div>
      <div class="row">
        <select id="sttsel" onchange="setStt()"
                title="Speech-to-text engine (local Whisper or a cloud STT API)"></select>
        <select id="monitor" onchange="setMonitor()" style="display:none"></select>
      </div>
      <div class="row">
        <button id="livebtn" class="btn" onclick="toggleLive()">Live: OFF</button>
        <button id="reaskbtn" class="btn" onclick="reask()">Re-ask</button>
        <button id="mutebtn" class="btn" onclick="toggleMute()">Mute</button>
      </div>
      <div class="row">
        <button id="shotbtn" class="btn" onclick="screenshot()">Screenshot &rarr; ask</button>
        <button id="checkbtn" class="btn" onclick="checkConn()">Check</button>
      </div>
      <div class="row">
        <button id="minbtn" class="btn" onclick="toggleMinimize()">Minimize PC</button>
        <button id="killbtn" class="btn" onclick="killApp()">Kill app</button>
      </div>
    </section>
   </div>
   <div class="col-right">
    <div class="askbar">
      <input id="askbox" type="text" autocomplete="off"
             placeholder="Type a question or follow-up..."
             onkeydown="if(event.key==='Enter')ask()">
      <button class="btn ask" onclick="ask()"
              title="Ask as a follow-up (keeps chat context)">Ask</button>
      <button class="btn asknew" onclick="ask(true)"
              title="Ask as a NEW question (ignore previous context)">New</button>
    </div>
    <div id="transcript" class="qline">-</div>

    <section class="answer-card">
      <div class="head"><span class="lbl">Answer</span>
        <span class="acts">
          <button class="act sm" onclick="fontStep(-1)">A-</button>
          <button class="act sm" onclick="fontStep(1)">A+</button>
          <button class="act" onclick="copyAnswer()">Copy</button>
        </span></div>
      <div id="answer">Waiting... use Right Ctrl (talk) or the keyboard on the PC.</div>
      <div id="meta" class="meta"></div>
    </section>

    <div class="row followups">
      <button class="btn f" onclick="elaborate('example')">Example</button>
      <button class="btn f" onclick="elaborate('explain')">Explain more</button>
      <button class="btn f" onclick="elaborate('simpler')">Simpler</button>
    </div>

    <details class="inputbox">
      <summary>Capture details</summary>
      <div id="capture">Nothing yet.</div>
    </details>

    <div class="hist-head" id="hlabel" style="display:none">
      <span class="lbl">History</span>
      <button class="act" onclick="clearHistory()">Clear</button>
    </div>
    <div id="history"></div>
   </div>
  </main>
</div>
<script>
let last = -1;
let rolesBuilt = false;
let monitorsBuilt = false;
let builtTopics = '';
let modesBuilt = false;
let enginesBuilt = false;
function labelFor(s){
  if (s.status === 'reading') return ['READING SCREEN','processing'];
  if (s.mode === 'live')
    return [s.status === 'processing' ? 'LIVE - answering' : 'LIVE - listening',
            'voice'];
  if (s.mode === 'voice') return ['VOICE - recording','voice'];
  if (s.mode === 'text')  return ['TEXT - typing','text'];
  if (s.status === 'processing') return ['processing','processing'];
  return ['idle',''];
}
function syncRoles(s){
  const sel = document.getElementById('role');
  if (!rolesBuilt && s.roles && s.roles.length){
    sel.innerHTML = '';
    s.roles.forEach(t => {
      const o = document.createElement('option');
      o.value = t; o.textContent = t; sel.appendChild(o);
    });
    rolesBuilt = true;
  }
  if (document.activeElement !== sel && s.role) sel.value = s.role;
}
async function setRole(){
  const sel = document.getElementById('role');
  try{ await fetch('/role?name=' + encodeURIComponent(sel.value),
                   {method:'POST'}); }catch(e){}
  poll();
}
function syncTopics(s){
  const sel = document.getElementById('topic');
  const sig = (s.topics || []).join('|');
  if (sig && sig !== builtTopics){   // rebuild when the role changes the list
    sel.innerHTML = '';
    s.topics.forEach(t => {
      const o = document.createElement('option');
      o.value = t; o.textContent = t; sel.appendChild(o);
    });
    builtTopics = sig;
  }
  if (document.activeElement !== sel && s.topic) sel.value = s.topic;
}
async function setTopic(){
  const sel = document.getElementById('topic');
  try{ await fetch('/topic?name=' + encodeURIComponent(sel.value),
                   {method:'POST'}); }catch(e){}
}
function syncModes(s){
  const sel = document.getElementById('amode');
  if (!modesBuilt && s.answer_modes && s.answer_modes.length){
    sel.innerHTML = '';
    s.answer_modes.forEach(t => {
      const o = document.createElement('option');
      o.value = t; o.textContent = t; sel.appendChild(o);
    });
    modesBuilt = true;
  }
  if (document.activeElement !== sel && s.answer_mode) sel.value = s.answer_mode;
}
async function setMode(){
  const sel = document.getElementById('amode');
  try{ await fetch('/mode?name=' + encodeURIComponent(sel.value),
                   {method:'POST'}); }catch(e){}
}
function syncEngine(s){
  const sel = document.getElementById('engine');
  if (!enginesBuilt && s.engines && s.engines.length){
    sel.innerHTML = '';
    s.engines.forEach(t => {
      const o = document.createElement('option');
      o.value = t; o.textContent = (t === 'offline') ? 'Offline (local)'
                                                     : 'Online (cloud)';
      sel.appendChild(o);
    });
    enginesBuilt = true;
  }
  if (document.activeElement !== sel && s.engine) sel.value = s.engine;
  const lb = document.getElementById('livebtn');
  const on = (s.mode === 'live');
  lb.textContent = on ? 'Live: ON' : 'Live: OFF';
  lb.classList.toggle('on', on);
}
async function setEngine(){
  const sel = document.getElementById('engine');
  try{ await fetch('/engine?name=' + encodeURIComponent(sel.value),
                   {method:'POST'}); }catch(e){}
}
let providersBuilt = false;
function syncProvider(s){
  const sel = document.getElementById('provider');
  const list = s.providers || [];
  if (!providersBuilt && list.length){
    sel.innerHTML = '';
    list.forEach(t => {
      const o = document.createElement('option');
      o.value = t; o.textContent = t; sel.appendChild(o);
    });
    // Only worth showing when there's more than one provider to pick.
    sel.style.display = list.length > 1 ? '' : 'none';
    providersBuilt = true;
  }
  if (document.activeElement !== sel && s.provider) sel.value = s.provider;
}
async function setProvider(){
  const sel = document.getElementById('provider');
  try{ await fetch('/provider?name=' + encodeURIComponent(sel.value),
                   {method:'POST'}); }catch(e){}
}
let whisperBuilt = false;
const WLABEL = {auto:'Speech: Auto', cuda:'Speech: GPU', cpu:'Speech: CPU'};
function syncWhisper(s){
  const sel = document.getElementById('whisper');
  const list = s.whisper_devices || [];
  if (!whisperBuilt && list.length){
    sel.innerHTML = '';
    list.forEach(v => {
      const o = document.createElement('option');
      o.value = v; o.textContent = WLABEL[v] || v; sel.appendChild(o);
    });
    whisperBuilt = true;
  }
  if (document.activeElement !== sel && s.whisper_device)
    sel.value = s.whisper_device;
}
async function setWhisper(){
  const sel = document.getElementById('whisper');
  try{ await fetch('/whisperdevice?name=' + encodeURIComponent(sel.value),
                   {method:'POST'}); }catch(e){}
  poll();
}
let sttBuiltSig = '';
function syncStt(s){
  const sel = document.getElementById('sttsel');
  const list = s.stt_providers || ['local'];
  const sig = list.join('|');
  if (sig && sig !== sttBuiltSig){          // rebuild when the list changes
    sel.innerHTML = '';
    list.forEach(v => {
      const o = document.createElement('option');
      o.value = v; o.textContent = 'Speech: ' + v; sel.appendChild(o);
    });
    sttBuiltSig = sig;
  }
  if (document.activeElement !== sel && s.stt_provider) sel.value = s.stt_provider;
}
async function setStt(){
  const sel = document.getElementById('sttsel');
  try{ await fetch('/stt?name=' + encodeURIComponent(sel.value),
                   {method:'POST'}); }catch(e){}
  poll();
}
async function toggleLive(){
  try{ await fetch('/live', {method:'POST'}); }catch(e){}
  poll();
}
async function checkConn(){
  document.getElementById('answer').textContent = 'Checking connections...';
  try{ await fetch('/check', {method:'POST'}); }catch(e){}
  poll();
}
async function toggleMinimize(){
  try{ await fetch('/minimize', {method:'POST'}); }catch(e){}
  setTimeout(poll, 300);   // small delay so the toggle has run server-side
}
async function killApp(){
  const code = prompt('Enter passcode to stop Voice Answer on the PC:');
  if (code === null) return;
  const el = document.getElementById('answer');
  let j = null;
  try{
    const r = await fetch('/kill?code=' + encodeURIComponent(code.trim()),
                          {method:'POST'});
    j = await r.json();
  }catch(e){}
  if (j && j.ok){
    el.textContent = 'Stopping Voice Answer... this page will go offline.';
  } else {
    el.textContent = 'Kill failed: wrong passcode.';
  }
}
async function toggleMute(){
  try{ await fetch('/mute', {method:'POST'}); }catch(e){}
  poll();
}
async function reask(){
  document.getElementById('answer').textContent = 'Re-asking with the selected topic...';
  try{ await fetch('/reask', {method:'POST'}); }catch(e){}
  poll();
}
async function screenshot(){
  document.getElementById('answer').textContent = 'Reading the screen...';
  try{ await fetch('/screenshot', {method:'POST'}); }catch(e){}
  poll();
}
async function ask(fresh){
  const inp = document.getElementById('askbox');
  const t = (inp.value || '').trim();
  if (!t) return;
  inp.value = '';
  document.getElementById('answer').textContent = 'Thinking...';
  // fresh=true (red New button) answers as a standalone question, not a
  // follow-up, by dropping the prior chat context server-side.
  const url = fresh ? '/ask?fresh=1' : '/ask';
  try{ await fetch(url, {method:'POST',
       headers:{'Content-Type':'application/json'},
       body: JSON.stringify({text: t})}); }catch(e){}
  poll();
}
function syncMonitors(s){
  const sel = document.getElementById('monitor');
  const cnt = s.monitors || 1;
  if (!monitorsBuilt){
    if (cnt > 1){                       // only useful with 2+ screens
      sel.innerHTML = '';
      for (let i = 1; i <= cnt; i++){
        const o = document.createElement('option');
        o.value = i; o.textContent = 'Screen ' + i; sel.appendChild(o);
      }
      const a = document.createElement('option');
      a.value = 0; a.textContent = 'All screens'; sel.appendChild(a);
      sel.style.display = '';
    }
    monitorsBuilt = true;
  }
  if (document.activeElement !== sel && s.screenshot_monitor != null)
    sel.value = s.screenshot_monitor;
}
async function setMonitor(){
  const sel = document.getElementById('monitor');
  try{ await fetch('/monitor?name=' + encodeURIComponent(sel.value),
                   {method:'POST'}); }catch(e){}
}
async function elaborate(kind){
  const msg = {example:'Getting a worked example...',
               explain:'Getting a full explanation...',
               simpler:'Explaining it more simply...'}[kind] || 'Working...';
  document.getElementById('answer').textContent = msg;
  try{ await fetch('/elaborate?name=' + kind, {method:'POST'}); }catch(e){}
  poll();
}
async function copyText(t){
  try{ await navigator.clipboard.writeText(t); }
  catch(e){
    // Fallback for non-HTTPS/older mobile browsers where clipboard API is off.
    const ta = document.createElement('textarea');
    ta.value = t; document.body.appendChild(ta); ta.select();
    try{ document.execCommand('copy'); }catch(_){}
    document.body.removeChild(ta);
  }
}
async function copyAnswer(){
  copyText(document.getElementById('answer').textContent || '');
}
// Render an answer, turning ```fenced``` blocks into monospace code cards.
function renderAnswer(el, text){
  el.innerHTML = '';
  const t = String(text == null ? '' : text);
  const parts = t.split('```');
  if (parts.length < 2){ el.textContent = t; return; }
  parts.forEach((p, i) => {
    if (i % 2 === 1){                       // inside a code fence
      const code = p.replace(/^[a-zA-Z0-9+#.\\-]*\\r?\\n/, '');  // drop lang tag
      const wrap = document.createElement('div'); wrap.className = 'codeblk';
      const btn = document.createElement('button'); btn.className = 'copycode';
      btn.textContent = 'Copy'; btn.onclick = () => copyText(code);
      const pre = document.createElement('pre'); pre.textContent = code;
      wrap.appendChild(btn); wrap.appendChild(pre); el.appendChild(wrap);
    } else if (p){
      const span = document.createElement('span'); span.textContent = p;
      el.appendChild(span);
    }
  });
}
let ansFont = parseInt(localStorage.getItem('ansFont') || '20', 10);
function applyFont(){ document.getElementById('answer').style.fontSize = ansFont + 'px'; }
function fontStep(d){
  ansFont = Math.max(14, Math.min(34, ansFont + d * 2));
  localStorage.setItem('ansFont', ansFont); applyFont();
}
async function clearHistory(){
  try{ await fetch('/clear', {method:'POST'}); }catch(e){}
  poll();
}
function renderHistory(h){
  const box = document.getElementById('history');
  box.innerHTML = '';
  for (let i = h.length - 1; i >= 0; i--){
    const d = document.createElement('div'); d.className = 'hitem';
    const q = document.createElement('div'); q.className = 'hq';
    q.textContent = h[i].q;
    const a = document.createElement('div'); a.className = 'ha';
    renderAnswer(a, h[i].a);
    d.appendChild(q); d.appendChild(a); box.appendChild(d);
  }
  document.getElementById('hlabel').style.display = h.length ? '' : 'none';
}
function render(s){
  const [txt,cls] = labelFor(s);
  const b = document.getElementById('badge');
  if (s.muted){ b.textContent = 'MUTED'; b.className = 'badge muted'; }
  else { b.textContent = txt; b.className = 'badge ' + cls; }
  // Equalizer animates whenever the mic is live: voice recording, or any
  // time Live mode is on (it keeps listening even while answering).
  const hearing = (s.mode === 'voice') || (s.mode === 'live');
  document.getElementById('wave').classList.toggle('on', hearing);
  document.getElementById('scan').classList.toggle('on', s.status === 'reading');
  const mb = document.getElementById('mutebtn');
  mb.textContent = s.muted ? 'Unmute' : 'Mute';
  mb.classList.toggle('muted', s.muted);
  const minb = document.getElementById('minbtn');
  minb.textContent = s.gui_minimized ? 'Restore PC' : 'Minimize PC';
  syncRoles(s);
  syncTopics(s);
  syncMonitors(s);
  syncModes(s);
  syncEngine(s);
  syncProvider(s);
  syncWhisper(s);
  syncStt(s);
  if (s.version > last){          // '>' so a stale fallback poll can't regress
    last = s.version;
    document.getElementById('capture').textContent = s.capture || 'Nothing yet.';
    document.getElementById('transcript').textContent = s.transcript || '-';
    renderAnswer(document.getElementById('answer'), s.answer || 'Waiting...');
    document.getElementById('meta').textContent =
      s.elapsed ? ('⏱ ' + s.elapsed) : '';
    renderHistory(s.history || []);
  }
}
async function poll(){                 // fallback / catch-all
  try{
    const r = await fetch('/state',{cache:'no-store'});
    render(await r.json());
  }catch(e){}
}
// Real-time push: /stream sends the state the instant it changes, so streamed
// answers render with ~no lag (instead of waiting for the next poll). The slow
// poll below is only a safety net if the stream drops.
let es = null;
function startStream(){
  try{
    es = new EventSource('/stream');
    es.onmessage = (e) => { try{ render(JSON.parse(e.data)); }catch(_){} };
    es.onerror = () => { try{ es.close(); }catch(_){}
                         es = null; setTimeout(startStream, 2000); };
  }catch(e){ es = null; }
}
applyFont();
startStream();
setInterval(poll, 1500);
poll();
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    """The phone/LAN web server. GET '/' serves PHONE_HTML (the whole UI); GET
    '/state' returns the STATE snapshot the pages poll; GET '/stream' is a live
    Server-Sent-Events push. POST endpoints (/topic, /role, /mode, /engine,
    /live, /mute, /reask, /elaborate, /screenshot, /monitor, ...) invoke the
    matching CONTROLLER action; the heavier ones run in a daemon thread so the
    request returns immediately."""

    # HTTP/1.1 so the SSE stream flushes to the client immediately (keep-alive);
    # all fixed responses set Content-Length via _send, so this is safe.
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        """Silence the default per-request stderr logging (pythonw has no
        console; the app logs to its own file instead)."""

    def _send(self, code, body, ctype):
        """Write a full HTTP response (status, content-type, no-store, body)."""
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        """/state -> JSON snapshot the pages poll; /stream -> live SSE push;
        '/' or '/index' -> the UI."""
        if self.path.startswith("/state"):
            self._send(200, json.dumps(STATE.snapshot()), "application/json")
        elif self.path.startswith("/stream"):
            self._send_sse()
        elif self.path == "/" or self.path.startswith("/index"):
            self._send(200, PHONE_HTML, "text/html; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain")

    def _send_sse(self):
        """Server-Sent Events: push the state snapshot the instant `version`
        changes, so the page renders streamed answers with almost no lag
        (instead of waiting for the next poll). Runs in this request's own
        thread (ThreadingHTTPServer), and ends when the client disconnects
        (a write raises). A periodic comment keeps the connection alive.

        Uses HTTP/1.1 chunked transfer encoding (written by hand, since
        BaseHTTPRequestHandler won't frame a streaming body on its own)."""
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def chunk(payload):
                # one HTTP/1.1 chunk: <hex length>\r\n <bytes> \r\n
                self.wfile.write(f"{len(payload):X}\r\n".encode("ascii")
                                 + payload + b"\r\n")
                self.wfile.flush()

            last = -1
            ticks = 0
            while True:
                snap = STATE.snapshot()
                if snap["version"] != last:
                    last = snap["version"]
                    chunk(b"data: " + json.dumps(snap).encode("utf-8") + b"\n\n")
                    ticks = 0
                else:
                    ticks += 1
                    if ticks >= 300:      # ~15s heartbeat (300 * 50ms)
                        chunk(b": ping\n\n")
                        ticks = 0
                time.sleep(0.05)          # ~20 checks/s -> <=50ms display lag
        except Exception:  # noqa: BLE001 - client closed or write failed
            pass

    def do_POST(self):
        """Dispatch an action endpoint to the matching CONTROLLER method. The
        `name` query param carries the value (topic/role/mode/engine/monitor);
        /ask reads the question from the JSON body; the heavier actions are
        spawned in a daemon thread so this returns fast."""
        q = parse_qs(urlparse(self.path).query)
        name = (q.get("name") or [""])[0]
        if self.path.startswith("/ask"):
            # Type a question / follow-up from the phone (body: {"text": "..."}).
            # ?fresh=1 (the red 'New' button) answers it as a standalone
            # question, not a follow-up (drops the prior chat context).
            fresh = (q.get("fresh") or ["0"])[0] in ("1", "true")
            n = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
            try:
                text = json.loads(raw).get("text", "")
            except ValueError:
                text = raw
            text = (text or "").strip()
            if text:
                threading.Thread(
                    target=lambda: CONTROLLER.answer_text(text, fresh=fresh),
                    daemon=True).start()
            self._send(200, json.dumps({"ok": bool(text)}), "application/json")
            return
        if self.path.startswith("/role"):
            CONTROLLER.set_role(name)
            self._send(200, json.dumps({"ok": True, "role": CONTROLLER.role,
                       "topic": CONTROLLER.topic}), "application/json")
        elif self.path.startswith("/topic"):
            CONTROLLER.set_topic(name)
            self._send(200, json.dumps({"ok": True, "topic": CONTROLLER.topic}),
                       "application/json")
        elif self.path.startswith("/mode"):
            CONTROLLER.set_answer_mode(name)
            self._send(200, json.dumps({"ok": True,
                       "answer_mode": CONTROLLER.answer_mode}),
                       "application/json")
        elif self.path.startswith("/engine"):
            CONTROLLER.set_engine(name)
            self._send(200, json.dumps({"ok": True,
                       "engine": CONTROLLER.engine}), "application/json")
        elif self.path.startswith("/provider"):
            CONTROLLER.set_provider(name)
            self._send(200, json.dumps({"ok": True,
                       "provider": CONTROLLER.provider}), "application/json")
        elif self.path.startswith("/whisperdevice"):
            CONTROLLER.set_whisper_device(name)
            self._send(200, json.dumps({"ok": True,
                       "whisper_device": CONTROLLER.whisper_device}),
                       "application/json")
        elif self.path.startswith("/stt"):
            CONTROLLER.set_stt_provider(name)
            self._send(200, json.dumps({"ok": True,
                       "stt_provider": CONTROLLER.stt_provider
                       if hasattr(CONTROLLER, "stt_provider")
                       else STATE.snapshot()["stt_provider"]}),
                       "application/json")
        elif self.path.startswith("/live"):
            CONTROLLER.toggle_live()
            self._send(200, json.dumps({"ok": True, "mode": CONTROLLER.mode}),
                       "application/json")
        elif self.path.startswith("/clear"):
            STATE.clear_history()
            CONTROLLER.context = []
            self._send(200, json.dumps({"ok": True}), "application/json")
        elif self.path.startswith("/check"):
            res = check_connections()
            STATE.update(answer=res)
            self._send(200, json.dumps({"ok": True, "result": res}),
                       "application/json")
        elif self.path.startswith("/mute"):
            CONTROLLER.toggle_muted()
            self._send(200, json.dumps({"ok": True, "muted": CONTROLLER.muted}),
                       "application/json")
        elif self.path.startswith("/mousecontrol"):
            ok = CONTROLLER.set_mouse_control(not CONTROLLER.mouse_control)
            self._send(200, json.dumps({"ok": ok,
                       "mouse_control": CONTROLLER.mouse_control}),
                       "application/json")
        elif self.path.startswith("/reask"):
            threading.Thread(target=CONTROLLER.reask, daemon=True).start()
            self._send(200, json.dumps({"ok": True}), "application/json")
        elif self.path.startswith("/elaborate"):
            kind = name
            threading.Thread(target=lambda: CONTROLLER.elaborate(kind),
                             daemon=True).start()
            self._send(200, json.dumps({"ok": True}), "application/json")
        elif self.path.startswith("/screenshot"):
            threading.Thread(target=CONTROLLER.answer_screenshot,
                             daemon=True).start()
            self._send(200, json.dumps({"ok": True}), "application/json")
        elif self.path.startswith("/monitor"):
            CONTROLLER.set_screenshot_monitor(name)
            self._send(200, json.dumps({"ok": True, "screenshot_monitor":
                       CONTROLLER.screenshot_monitor}), "application/json")
        elif self.path.startswith("/minimize"):
            # Toggle the PC GUI window hidden/visible (phone button). Tk calls
            # must run on the Tk thread, so schedule via after().
            win = MIN_WINDOW
            ok = False
            if win is not None:
                try:
                    win.root.after(0, win.toggle_minimize)
                    ok = True
                except Exception:  # noqa: BLE001 - window may already be gone
                    pass
            self._send(200, json.dumps({"ok": ok}), "application/json")
        elif self.path.startswith("/kill"):
            # Stop the whole app from the phone. Requires the passcode
            # (config "kill_passcode"; default 1234) so a stray tap - or
            # someone else on the LAN - can't kill it.
            code = (q.get("code") or [""])[0].strip()
            if code != KILL_PASSCODE:
                log.warning("kill request rejected (wrong passcode)")
                self._send(200, json.dumps(
                    {"ok": False, "error": "wrong passcode"}),
                    "application/json")
                return
            win = MAIN_WINDOW
            if win is None:
                self._send(200, json.dumps(
                    {"ok": False, "error": "no window"}), "application/json")
                return
            log.info("kill requested from phone (passcode accepted)")

            def die():
                """Destroy the main window on the Tk thread -> the mainloop
                returns and the normal shutdown path (LIVE/KEYS/MOUSE/recorder)
                runs before the process exits."""
                try:
                    win.root.destroy()
                except Exception:  # noqa: BLE001 - may already be closed
                    pass
            try:
                # Slight delay so this response flushes before the server dies.
                win.root.after(400, die)
                self._send(200, json.dumps({"ok": True}), "application/json")
            except Exception:  # noqa: BLE001 - window may already be gone
                self._send(200, json.dumps(
                    {"ok": False, "error": "no window"}), "application/json")
        else:
            self._send(404, "not found", "text/plain")


def get_lan_ip():
    """Best-effort LAN IP of this PC (for the phone URL), found by opening a
    UDP socket toward a public address - no packets are actually sent."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


WEB_SERVER = None  # set in start_web_server; used for a clean restart
MAIN_WINDOW = None   # the window whose mainloop runs the app (kill target)
MIN_WINDOW = None    # the window the phone's Minimize/Restore button toggles
ASK_WINDOW = None    # the window whose ask/text bar the Right-Ctrl double-tap
#                      focuses (set by PhoneGuiWindow; the --gui window)


def start_web_server():
    """Bind the phone web server (trying a few ports if the first is busy),
    serve it in a background thread, write the reachable URL to PHONE_URL.txt,
    and return that URL."""
    # Try the configured port, then a few above it, so a busy port (e.g. the
    # app already running, or a leftover process) doesn't crash startup.
    global WEB_SERVER
    server = None
    port = WEB_PORT
    for candidate in range(WEB_PORT, WEB_PORT + 11):
        try:
            server = ThreadingHTTPServer(("0.0.0.0", candidate), Handler)
            port = candidate
            break
        except OSError:
            log.warning("web port %d busy; trying next", candidate)
    if server is None:
        msg = (f"Could not bind a web port near {WEB_PORT}. Is the app already "
               f"running? Close the other copy and restart.")
        log.error(msg)
        STATE.update(answer=msg)
        raise RuntimeError(msg)
    if port != WEB_PORT:
        log.info("using fallback web port %d (configured %d was busy)",
                 port, WEB_PORT)
    WEB_SERVER = server
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://{get_lan_ip()}:{port}"
    with open(os.path.join(BASE_DIR, "PHONE_URL.txt"), "w") as f:
        f.write("Open on your phone (same Wi-Fi):\n\n    " + url + "\n\n"
                "Voice: hold Right Ctrl 2s, release to send.\n"
                "Text : hold Caps Lock 2s, type, Enter twice to send.\n")
    log.info("phone URL: %s", url)
    return url


# ------------------------------ PC mini window ----------------------------- #

# PC window theme (matches the phone page palette).
UI_BG = "#0f131b"
UI_SURFACE = "#1c2330"
UI_TEXT = "#e8ebf2"
UI_MUTED = "#8b93a7"
UI_ACCENT = "#8b5cf6"
UI_BLUE = "#3b82f6"
UI_GREEN = "#22c55e"
UI_RED = "#ef4444"
UI_AMBER = "#f59e0b"


# --------------------------------------------------------------------------- #
# HiddenDropdown: a dropdown whose popup is our own Toplevel with
# WDA_EXCLUDEFROMCAPTURE applied BEFORE it is shown. Tk's tk.OptionMenu opens
# dropdowns as native Win32 popups (#32768/SysShadow) born without capture
# exclusion; the WinEvent hook can only hide them a few ms after they appear,
# which flashes in Teams/Zoom screen-share. A Toplevel we create ourselves can
# be given affinity while withdrawn, so it is never composed without exclusion —
# zero exposure by construction.
_ALL_DROPDOWNS = []


def _close_all_dropdown_popups():
    """Close any open HiddenDropdown popup (used when a menu is rebuilt)."""
    for dd in list(_ALL_DROPDOWNS):
        try:
            dd.close()
        except Exception:  # noqa: BLE001
            pass


class HiddenDropdown(tk.Frame):
    """Dark dropdown control replacing tk.OptionMenu. Shows the current value in
    a button; clicking opens a dark Toplevel popup that is hidden from
    screen-share capture because WDA_EXCLUDEFROMCAPTURE is applied before it is
    first shown."""

    _MAX_VISIBLE = 10    # beyond this many options the popup becomes scrollable
    _ROW_H = 28          # approx pixel height of one option row

    def __init__(self, parent, variable, values, command=None):
        super().__init__(parent, bg=UI_BG)
        self._variable = variable
        self._command = command
        self._popup = None
        self._values = list(values)
        self._btn = tk.Button(
            self, text="", font=("Segoe UI", 9),
            bg=UI_SURFACE, fg=UI_TEXT, activebackground=UI_SURFACE,
            activeforeground=UI_TEXT, relief="flat", bd=0,
            highlightthickness=0, anchor="w", cursor="arrow",
            padx=8, pady=4, command=self._toggle)
        self._btn.pack(side="left", fill="x", expand=True)
        _ALL_DROPDOWNS.append(self)
        self._sync()
        try:
            variable.trace_add("write", lambda *_: self._sync())
        except Exception:  # noqa: BLE001
            pass

    # -- public API --------------------------------------------------------- #
    def set_options(self, values):
        """Replace the option list; close any open popup first."""
        self.close()
        self._values = list(values)
        if self._values and self._variable.get() not in self._values:
            self._variable.set(self._values[0])
        self._sync()

    def close(self):
        """Destroy the popup if it is open."""
        if self._popup is not None:
            popup, self._popup = self._popup, None
            try:
                popup.grab_release()
            except Exception:  # noqa: BLE001
                pass
            try:
                popup.destroy()
            except Exception:  # noqa: BLE001
                pass

    # -- internals ---------------------------------------------------------- #
    def _sync(self):
        self._btn.config(text="{}  ▾".format(self._variable.get()))

    def _toggle(self):
        if self._popup is not None:
            self.close()
        else:
            self._open()

    def _open(self):
        if not self._values:
            return
        _close_all_dropdown_popups()   # only one popup open at a time
        top = self.winfo_toplevel()
        popup = tk.Toplevel(top)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.config(bg=UI_SURFACE)
        # The main window (ControlWindow/PhoneGuiWindow) is always-on-top; a
        # normal Toplevel would open BEHIND it and be invisible/unclickable.
        try:
            popup.transient(top)
            popup.attributes("-topmost", True)
        except Exception:  # noqa: BLE001
            pass
        self._popup = popup

        # --- build the option list (scrollable beyond _MAX_VISIBLE) ---------
        many = len(self._values) > self._MAX_VISIBLE
        scroll = canvas = None
        if many:
            scroll = tk.Scrollbar(popup, orient="vertical",
                                  bg=UI_SURFACE, troughcolor=UI_SURFACE,
                                  highlightthickness=0)
            canvas = tk.Canvas(popup, bg=UI_SURFACE, bd=0,
                               highlightthickness=0, width=240,
                               yscrollcommand=scroll.set)
            scroll.config(command=canvas.yview)
            canvas.pack(side="left", fill="both", expand=True)
            scroll.pack(side="right", fill="y")
            body = tk.Frame(canvas, bg=UI_SURFACE)
            body_win = canvas.create_window((0, 0), window=body, anchor="nw")
        else:
            body = tk.Frame(popup, bg=UI_SURFACE)
            body.pack(fill="both", expand=True)
            body_win = None

        current = self._variable.get()
        for v in self._values:
            is_cur = (v == current)
            b = tk.Button(
                body, text=v, font=("Segoe UI", 9),
                bg=UI_ACCENT if is_cur else UI_SURFACE,
                fg="white" if is_cur else UI_TEXT,
                activebackground=UI_ACCENT, activeforeground="white",
                relief="flat", bd=0, highlightthickness=0, anchor="w",
                cursor="arrow", padx=12, pady=4,
                command=lambda v=v: self._select(v))
            b.pack(fill="x")

        # --- size and position (below the trigger; flip up if it overflows) --
        popup.update_idletasks()
        width = max(body.winfo_reqwidth() + 10, self._btn.winfo_width(), 200)
        height = (min(self._MAX_VISIBLE, len(self._values)) * self._ROW_H
                  + 12 if many else body.winfo_reqheight() + 12)
        x = self._btn.winfo_rootx()
        y = self._btn.winfo_rooty() + self._btn.winfo_height()
        sw, sh = popup.winfo_screenwidth(), popup.winfo_screenheight()
        if y + height > sh - 8:
            y = max(8, self._btn.winfo_rooty() - height)
        if x + width > sw - 8:
            x = sw - width - 8
        popup.geometry("{}x{}+{}+{}".format(width, height, x, y))

        # --- hide from capture BEFORE the popup is shown ---------------------
        try:
            hwnd = int(popup.winfo_id())
            root_hwnd = ctypes.windll.user32.GetAncestor(
                wintypes.HWND(hwnd), GA_ROOT) or wintypes.HWND(hwnd)
            _apply_affinity_to_hwnd(root_hwnd)
        except Exception:  # noqa: BLE001
            pass

        if many:
            canvas.config(scrollregion=canvas.bbox("all"))
            canvas.itemconfig(body_win, width=width - 12)

        popup.deiconify()
        popup.lift()
        try:
            popup.grab_set()
        except Exception:  # noqa: BLE001
            pass
        popup.focus_force()
        popup.update_idletasks()

        popup.bind("<Escape>", lambda _e: self.close())
        popup.bind("<Button-1>", self._on_popup_click)
        if many:
            canvas.bind("<MouseWheel>",
                        lambda e: canvas.yview_scroll(-int(e.delta / 120),
                                                      "units"))

    def _on_popup_click(self, event):
        """Grab sends outside clicks here too — close if the click was outside
        the popup. Clicks inside fall through to the option buttons."""
        popup = self._popup
        if popup is None or not popup.winfo_exists():
            return
        try:
            px, py = popup.winfo_rootx(), popup.winfo_rooty()
            pw, ph = popup.winfo_width(), popup.winfo_height()
        except Exception:  # noqa: BLE001
            return
        if not (px <= event.x_root < px + pw
                and py <= event.y_root < py + ph):
            self.close()

    def _select(self, value):
        self._variable.set(value)
        if self._command is not None:
            try:
                self._command(value)
            except Exception:  # noqa: BLE001
                pass
        self.close()


class ControlWindow:
    """The always-on-top Tk window on the PC. Builds the dark-themed controls
    (dropdowns + buttons), then _refresh() polls STATE ~4x/s to keep the labels,
    button colours, and dropdowns in sync with whatever the phone or hooks did.
    Runs on the main thread (which is where Tk and WASAPI want to live)."""

    def __init__(self, phone_url):
        """Build the whole PC window: brand header, the Role/Topic/Mode/Engine
        (and Screen) dropdowns, the action buttons (record, keyboard, live,
        screenshot, mute + mouse-mute, check, restart), the status line, and the
        phone URL. Kicks off the _refresh polling loop at the end."""
        self.root = tk.Tk()
        self.root.title("Voice Answer")
        self.root.geometry("330x620")
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)
        self.root.configure(bg=UI_BG)

        brand = tk.Frame(self.root, bg=UI_BG)
        brand.pack(fill="x", pady=(12, 0))
        tk.Label(brand, text="●  Voice Answer", fg=UI_ACCENT, bg=UI_BG,
                 font=("Segoe UI", 12, "bold")).pack()

        self.mode_label = tk.Label(self.root, text="starting...", bg=UI_BG,
                                   fg=UI_MUTED, font=("Segoe UI", 16, "bold"))
        self.mode_label.pack(pady=(6, 10))

        self.role_var = tk.StringVar(value=CONTROLLER.role)
        self.topic_var = tk.StringVar(value=CONTROLLER.topic)
        self.amode_var = tk.StringVar(value=CONTROLLER.answer_mode)
        self.engine_var = tk.StringVar(value=CONTROLLER.engine)
        self._opt_row("Role", self.role_var, ROLE_NAMES, CONTROLLER.set_role)
        self.topic_om = self._opt_row(
            "Topic", self.topic_var,
            ROLES.get(CONTROLLER.role, TOPIC_NAMES), CONTROLLER.set_topic)
        self._built_topics = "|".join(ROLES.get(CONTROLLER.role, TOPIC_NAMES))
        self._opt_row("Mode", self.amode_var, ANSWER_MODE_NAMES,
                      CONTROLLER.set_answer_mode)
        self._opt_row("Engine", self.engine_var, ENGINE_NAMES,
                      CONTROLLER.set_engine)
        # Provider row only when more than one choice exists (providers + race).
        self.provider_var = None
        if len(PROVIDER_CHOICES) > 1:
            self.provider_var = tk.StringVar(value=CONTROLLER.provider)
            self._opt_row("Model", self.provider_var, PROVIDER_CHOICES,
                          CONTROLLER.set_provider)
        # Speech-to-text device: CPU / GPU / Auto.
        self.whisper_var = tk.StringVar(
            value=self._wlabel(CONTROLLER.whisper_device))
        self._opt_row("Speech", self.whisper_var,
                      [self._wlabel(m) for m in WHISPER_DEVICE_MODES],
                      self._set_whisper_label)
        # STT engine: local Whisper (offline) or a configured cloud provider.
        self.stt_var = tk.StringVar(value=STT_LABELS.get(
            CONTROLLER.stt_provider, CONTROLLER.stt_provider))
        self.stt_dd = self._opt_row(
            "STT", self.stt_var,
            [STT_LABELS.get(p, p) for p in stt_available_providers()],
            self._set_stt_label)
        self._built_stt = "|".join(stt_available_providers())
        self.monitor_var = None
        if MONITOR_COUNT > 1:      # only with 2+ screens
            self.monitor_var = tk.StringVar(
                value=self._mon_label(CONTROLLER.screenshot_monitor))
            labels = ([f"Screen {i}" for i in range(1, MONITOR_COUNT + 1)]
                      + ["All screens"])
            self._opt_row("Screen", self.monitor_var, labels,
                          self._set_monitor_label)

        self.button = self._btn(self.root, "Loading model...",
                                CONTROLLER.toggle, UI_SURFACE, UI_MUTED)
        self.button.config(state="disabled")
        self.button.pack(fill="x", padx=16, pady=(10, 3))
        self.kb_button = self._btn(self.root, "Start Keyboard",
                                   self._kb_clicked, UI_SURFACE, UI_TEXT)
        self.kb_button.config(state="disabled")
        self.kb_button.pack(fill="x", padx=16, pady=3)
        self.live_button = self._btn(self.root, "Start Live",
                                     CONTROLLER.toggle_live, UI_SURFACE, UI_TEXT)
        self.live_button.config(state="disabled")
        self.live_button.pack(fill="x", padx=16, pady=3)

        self.shot_button = self._btn(self.root, "Screenshot -> Ask",
                                     self._shot_clicked, UI_SURFACE, UI_TEXT)
        self.shot_button.pack(fill="x", padx=16, pady=3)

        mute_row = tk.Frame(self.root, bg=UI_BG)
        mute_row.pack(fill="x", padx=16, pady=(7, 3))
        self.mute_button = self._btn(mute_row, "Mute", CONTROLLER.toggle_muted,
                                     UI_SURFACE, UI_TEXT)
        self.mute_button.pack(side="left", expand=True, fill="x", padx=(0, 4))
        self.mouse_var = tk.BooleanVar(value=CONTROLLER.mouse_control)
        self.mouse_check = tk.Checkbutton(
            mute_row, text="Mouse mute", variable=self.mouse_var,
            command=self._toggle_mouse, font=("Segoe UI", 9),
            bg=UI_BG, fg=UI_MUTED, selectcolor=UI_SURFACE,
            activebackground=UI_BG, activeforeground=UI_TEXT,
            highlightthickness=0, bd=0)
        self.mouse_check.pack(side="left", padx=(6, 0))

        util_row = tk.Frame(self.root, bg=UI_BG)
        util_row.pack(fill="x", padx=16, pady=3)
        self.check_button = self._btn(util_row, "Check connections",
                                      self._check_clicked, UI_SURFACE, UI_TEXT)
        self.check_button.pack(side="left", expand=True, fill="x", padx=(0, 4))
        self.restart_button = self._btn(util_row, "Restart", self.restart,
                                        UI_SURFACE, UI_TEXT)
        self.restart_button.pack(side="left", padx=(4, 0))

        self.status = tk.Label(self.root, text="", fg=UI_MUTED, bg=UI_BG,
                               font=("Segoe UI", 9), wraplength=300)
        self.status.pack(pady=(9, 2))

        short = phone_url.replace("http://", "")
        tk.Label(self.root, text="Right Ctrl = talk   |   Caps Lock = type",
                 fg=UI_MUTED, bg=UI_BG, font=("Segoe UI", 8)).pack(pady=(6, 0))
        tk.Label(self.root, text=f"Answer on phone: {short}",
                 fg=UI_MUTED, bg=UI_BG, font=("Segoe UI", 8)).pack(pady=(0, 10))

        self.root.after(200, self._refresh)
        # Apply WDA_EXCLUDEFROMCAPTURE to the main window and all its dropdown
        # popups so they are invisible to Teams/Zoom screen-share capture.
        self.root.after(200, self._apply_affinity)

    def _apply_affinity(self):
        """Apply WDA_EXCLUDEFROMCAPTURE to this window and all its dropdown
        popups. Re-runs every 100 ms so newly opened dropdowns are covered."""
        if not _DXVA_AVAILABLE:
            return
        try:
            hwnd = int(self.root.winfo_id())
            if hwnd == 0:
                self.root.after(100, self._apply_affinity)
                return
            root_hwnd = ctypes.windll.user32.GetAncestor(
                wintypes.HWND(hwnd), GA_ROOT)
            if not root_hwnd:
                root_hwnd = wintypes.HWND(hwnd)
            ctypes.windll.user32.SetWindowDisplayAffinity(
                root_hwnd, WDA_EXCLUDEFROMCAPTURE)
            for win_hwnd in _get_all_process_windows():
                if win_hwnd != root_hwnd:
                    _apply_affinity_to_hwnd(win_hwnd)
            self.root.after(100, self._apply_affinity)
        except Exception:  # noqa: BLE001
            pass

    def _btn(self, parent, text, cmd, bg, fg):
        """Make a flat, dark-themed Tk button (the app's button style)."""
        return tk.Button(parent, text=text, command=cmd,
                         font=("Segoe UI", 10, "bold"),
                         bg=bg, fg=fg, activebackground=bg, activeforeground=fg,
                         relief="flat", bd=0, highlightthickness=0,
                         disabledforeground=UI_MUTED, cursor="arrow",
                         padx=8, pady=9)

    def _opt_row(self, label, var, names, cmd):
        """Build one 'Label + dropdown' settings row and return the dropdown
        (so the Topic menu can be rebuilt later when the role changes)."""
        row = tk.Frame(self.root, bg=UI_BG)
        row.pack(fill="x", padx=16, pady=2)
        tk.Label(row, text=label, width=6, anchor="w", fg=UI_MUTED, bg=UI_BG,
                 font=("Segoe UI", 9)).pack(side="left")
        dd = HiddenDropdown(row, var, names, cmd)
        dd.pack(side="left", fill="x", expand=True)
        return dd

    def _rebuild_topic_menu(self, topics):
        """Repopulate the Topic dropdown when the role changes its list."""
        _close_all_dropdown_popups()
        self.topic_om.set_options(topics)
        # Immediately re-apply affinity so any new popup HWND is protected
        # without waiting for the next _apply_affinity poll cycle.
        try:
            hwnd = int(self.root.winfo_id())
            if hwnd:
                root_hwnd = ctypes.windll.user32.GetAncestor(
                    wintypes.HWND(hwnd), GA_ROOT) or wintypes.HWND(hwnd)
                ctypes.windll.user32.SetWindowDisplayAffinity(
                    root_hwnd, WDA_EXCLUDEFROMCAPTURE)
                _apply_affinity_to_tree(root_hwnd)
                for wh in _get_all_process_windows():
                    if wh != root_hwnd:
                        _apply_affinity_to_hwnd(wh)
        except Exception:  # noqa: BLE001
            pass

    def enable(self):
        """Called by load_models() once models are ready -> unlock the UI."""
        CONTROLLER.ready = True

    def _kb_clicked(self):
        """'Start Keyboard' / 'Stop & Send' button: toggle text-capture mode."""
        if CONTROLLER.mode == "text":
            KEYS.stop_text_mode(send=True)
        else:
            KEYS.start_text_mode()

    def _shot_clicked(self):
        """'Screenshot -> Ask' button: OCR the screen and answer (in a thread)."""
        if CONTROLLER.ready and not CONTROLLER.busy:
            threading.Thread(target=CONTROLLER.answer_screenshot,
                             daemon=True).start()

    _WLABELS = {"auto": "Auto (GPU/CPU)", "cuda": "GPU", "cpu": "CPU"}

    def _wlabel(self, mode):
        """Whisper device mode -> friendly dropdown label."""
        return self._WLABELS.get(mode, mode)

    def _set_whisper_label(self, label):
        """Speech dropdown -> switch the Whisper device (map label back to mode)."""
        inv = {v: k for k, v in self._WLABELS.items()}
        CONTROLLER.set_whisper_device(inv.get(label, "auto"))

    def _set_stt_label(self, label):
        """STT dropdown -> switch the transcription engine (map label back)."""
        inv = {v: k for k, v in STT_LABELS.items()}
        CONTROLLER.set_stt_provider(inv.get(label, "local"))

    def _mon_label(self, n):
        """Monitor index -> dropdown label (0 = 'All screens', else 'Screen n')."""
        return "All screens" if n == 0 else f"Screen {n}"

    def _set_monitor_label(self, label):
        """Screen dropdown -> set the capture monitor (parse label back to n)."""
        n = 0 if label.startswith("All") else int(label.split()[-1])
        CONTROLLER.set_screenshot_monitor(n)

    def _toggle_mouse(self):
        """'Mouse mute' checkbox: enable/disable the mouse hook, then show a
        dialog explaining the bound buttons (or why it couldn't turn on)."""
        want = self.mouse_var.get()
        ok = CONTROLLER.set_mouse_control(want)
        self.mouse_var.set(CONTROLLER.mouse_control)  # reflect real state
        if want and not CONTROLLER.mouse_control:
            messagebox.showwarning(
                "Mouse control",
                "Couldn't enable mouse control (mouse hook failed).\n\n"
                "Try restarting the app.")
        elif CONTROLLER.mouse_control:
            if MOUSE_SINGLE_BUTTON:
                detail = (f"Single-button mode on '{MOUSE_MUTE_BTN}':\n"
                          f"   single click  =  mute\n"
                          f"   double click  =  unmute")
            else:
                detail = (f"Mute button:   {MOUSE_MUTE_BTN}\n"
                          f"Unmute button: {MOUSE_UNMUTE_BTN}")
            if MOUSE_LONGPRESS_MS > 0:
                detail += (f"\n   hold {MOUSE_LONGPRESS_MS} ms  =  "
                           f"Screenshot -> Ask")
            messagebox.showinfo(
                "Mouse control",
                "Mouse mute is ON - the button's normal action is blocked "
                "while this is on.\n\n" + detail + "\n\n"
                "Change these in config.json (names: left, right, middle, x, "
                "x2). To also block inside apps run as administrator, start "
                "Voice Answer as administrator too.")

    def _check_clicked(self):
        """'Check connections' button: probe Ollama/online in a thread and pop
        the result in a dialog (also mirrored to the phone via STATE)."""
        self.status.config(text="checking connections...")

        def run():
            """Worker: run the connection check and show the result."""
            res = check_connections()
            STATE.update(answer=res)  # also shows on the phone
            try:
                self.root.after(0, lambda: (
                    messagebox.showinfo("Connection check", res),
                    self.status.config(text="connection check done")))
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=run, daemon=True).start()

    def restart(self):
        """Relaunch the app in a fresh process and exit this one."""
        if not messagebox.askyesno("Restart", "Restart Voice Answer now?"):
            return
        log.info("restart requested from UI")
        self.status.config(text="restarting...")

        def do():
            """Worker: cleanly stop live/keys/recorder, free the web port, then
            relaunch a fresh process and exit this one."""
            try:
                LIVE.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                KEYS.cleanup()
            except Exception:  # noqa: BLE001
                pass
            try:
                if CONTROLLER.recorder is not None:
                    CONTROLLER.recorder.close()
            except Exception:  # noqa: BLE001
                pass
            # Free the web port before the new process tries to bind it.
            try:
                if WEB_SERVER is not None:
                    WEB_SERVER.shutdown()
                    WEB_SERVER.server_close()
            except Exception:  # noqa: BLE001
                pass
            try:
                subprocess.Popen([sys.executable, os.path.abspath(__file__)],
                                 close_fds=True)
            except Exception:  # noqa: BLE001
                log.exception("relaunch failed")
            os._exit(0)

        threading.Thread(target=do, daemon=True).start()

    def _refresh(self):
        """Poll STATE ~4x/s and repaint the window: mute button, dropdowns
        (incl. rebuilding the Topic list when the role changes), the live
        button, and the big mode label + status line for every state. Then
        reschedule itself. This is how the PC window stays in sync with the
        phone and the hooks."""
        snap = STATE.snapshot()
        mode, status = snap["mode"], snap["status"]
        # Mute button reflects state; mouse checkbox stays in sync with phone.
        muted = snap.get("muted", False)
        self.mute_button.config(
            text="Unmute" if muted else "Mute",
            bg=UI_RED if muted else UI_SURFACE,
            fg="white" if muted else UI_TEXT,
            activebackground=UI_RED if muted else UI_SURFACE)
        if self.mouse_var.get() != snap.get("mouse_control", False):
            self.mouse_var.set(snap.get("mouse_control", False))
        # A role change (possibly from the phone) rebuilds the Topic dropdown.
        role = snap.get("role")
        if role and self.role_var.get() != role:
            self.role_var.set(role)
        topics = snap.get("topics") or TOPIC_NAMES
        sig = "|".join(topics)
        if sig != self._built_topics:
            self._rebuild_topic_menu(topics)
            self._built_topics = sig
        # Keep the PC dropdowns in sync if changed on the phone.
        if self.topic_var.get() != snap["topic"]:
            self.topic_var.set(snap["topic"])
        if self.amode_var.get() != snap["answer_mode"]:
            self.amode_var.set(snap["answer_mode"])
        if self.engine_var.get() != snap["engine"]:
            self.engine_var.set(snap["engine"])
        if self.provider_var is not None and \
                self.provider_var.get() != snap.get("provider"):
            self.provider_var.set(snap.get("provider"))
        want_w = self._wlabel(snap.get("whisper_device", "auto"))
        if self.whisper_var.get() != want_w:
            self.whisper_var.set(want_w)
        # STT engine dropdown (rebuild if the provider list changed; keep the
        # selection in sync when it was switched from the phone).
        avail = snap.get("stt_providers") or ["local"]
        stt_sig = "|".join(avail)
        if stt_sig != self._built_stt:
            self.stt_dd.set_options(
                [STT_LABELS.get(p, p) for p in avail])
            self._built_stt = stt_sig
        want_stt = STT_LABELS.get(snap.get("stt_provider", "local"),
                                  "local")
        if self.stt_var.get() != want_stt:
            self.stt_var.set(want_stt)
        if self.monitor_var is not None:
            want = self._mon_label(snap.get("screenshot_monitor", 1))
            if self.monitor_var.get() != want:
                self.monitor_var.set(want)
        # Live button reflects live state everywhere.
        if mode == "live":
            self.live_button.config(text="Stop Live", bg=UI_RED, fg="white",
                                    activebackground=UI_RED, state="normal")
        else:
            self.live_button.config(text="Start Live", bg=UI_SURFACE,
                                    fg=UI_TEXT, activebackground=UI_SURFACE,
                                    state="normal" if CONTROLLER.ready
                                    and mode == "idle" else "disabled")
        if not CONTROLLER.ready:
            self.mode_label.config(text="LOADING", fg=UI_MUTED)
            self.button.config(text="Loading model...", state="disabled",
                               bg=UI_SURFACE, fg=UI_MUTED)
            self.kb_button.config(text="Start Keyboard", state="disabled",
                                  bg=UI_SURFACE, fg=UI_TEXT)
            self.status.config(text="loading speech model...")
        elif mode == "live":
            lbl = "LIVE - answering" if status == "processing" \
                else "LIVE - listening"
            self.mode_label.config(text=lbl, fg=UI_RED)
            self.button.config(text="(live mode)", state="disabled",
                               bg=UI_SURFACE, fg=UI_MUTED)
            self.kb_button.config(text="Start Keyboard", state="disabled",
                                  bg=UI_SURFACE, fg=UI_MUTED)
            self.status.config(text="listening continuously - Stop Live to end")
        elif mode == "voice" or status == "recording":
            self.mode_label.config(text="VOICE - recording", fg=UI_RED)
            self.button.config(text="Stop Recording", bg=UI_RED, fg="white",
                               activebackground=UI_RED, state="normal")
            self.kb_button.config(text="Start Keyboard", state="disabled",
                                  bg=UI_SURFACE, fg=UI_MUTED)
            self.status.config(text="release Right Ctrl (or click) to send")
        elif mode == "text":
            self.mode_label.config(text="TEXT - typing", fg=UI_BLUE)
            self.button.config(text="(typing...)", state="disabled",
                               bg=UI_SURFACE, fg=UI_MUTED)
            self.kb_button.config(text="Stop & Send", state="normal",
                                  bg=UI_BLUE, fg="white", activebackground=UI_BLUE)
            self.status.config(text="type now - click Stop & Send when done")
        elif status == "processing":
            self.mode_label.config(text="PROCESSING", fg=UI_AMBER)
            self.button.config(text="working...", state="disabled",
                               bg=UI_SURFACE, fg=UI_MUTED)
            self.kb_button.config(text="Start Keyboard", state="disabled",
                                  bg=UI_SURFACE, fg=UI_MUTED)
            self.status.config(text="transcribing / asking the model...")
        else:
            self.mode_label.config(text="IDLE", fg=UI_GREEN)
            self.button.config(text="Start Recording", bg=UI_GREEN, fg="white",
                               activebackground=UI_GREEN, state="normal")
            self.kb_button.config(text="Start Keyboard", state="normal",
                                  bg=UI_SURFACE, fg=UI_TEXT,
                                  activebackground=UI_SURFACE)
            self.status.config(text="talk: Right Ctrl  |  type / live: buttons")
        self.root.after(250, self._refresh)

    def _toggle_visible(self):
        """Show or hide the PC window (the Ctrl+Alt+W hotkey; used to get the
        window back when the app started hidden). Runs on the Tk main thread
        via root.after(), so it's safe from the hotkey thread. Mirrors the new
        state to STATE.gui_minimized so the phone's button label stays right."""
        try:
            if self.root.state() == "withdrawn":
                self.root.deiconify()
                hwnd = int(self.root.winfo_id())   # toplevel HWND on Windows
                if hwnd:
                    ctypes.windll.user32.ShowWindow(
                        wintypes.HWND(hwnd), 5)   # 5 = SW_SHOW
                self.root.lift()
                self.root.focus_force()
                STATE.update(gui_minimized=False)
            else:
                self.root.withdraw()
                STATE.update(gui_minimized=True)
        except Exception:  # noqa: BLE001 - window may already be destroyed
            pass

    def toggle_minimize(self):
        """Phone 'Minimize/Restore PC' button target - same as the hotkey."""
        self._toggle_visible()

    def run(self):
        """Enter the Tk event loop on the main thread (blocks until closed)."""
        self.root.mainloop()


# ---------------------------------- main ----------------------------------- #

def load_models(window):
    """Startup worker: build the AudioRecorder and load the Whisper model (both
    slow), then flip CONTROLLER.ready so the UI enables. Errors surface in STATE
    so the user sees why it didn't come up."""
    global STT
    try:
        CONTROLLER.recorder = AudioRecorder()
        log.info("audio device: %s", CONTROLLER.recorder.device_name)
    except Exception as e:  # noqa: BLE001
        log.exception("audio init failed")
        STATE.update(answer=f"Audio error: {e}")
        return
    try:
        CONTROLLER.transcriber = Transcriber()
        log.info("whisper loaded: %s on %s", WHISPER_MODEL_SIZE,
                 CONTROLLER.transcriber.device)
        STATE.update(whisper_active=CONTROLLER.transcriber.device)  # cuda/cpu
        CONTROLLER.transcriber.warmup()  # pay the first-decode cost now, not
        #                                  on the user's first real question
    except Exception:  # noqa: BLE001
        log.exception("whisper init failed")
        return
    # Build the STT facade around the (unchanged) local Transcriber.
    STT = STTFacade(CONTROLLER.transcriber)
    STT.provider_name = STATE.stt_provider
    log.info("stt providers available: %s (active: %s)",
             ", ".join(STT.available()), STT.provider_name)
    window.enable()
    log.info("ready")


# ---------------------- PhoneGuiWindow (hidden-from-screen-share) ------------------ #
class PhoneGuiWindow:
    """A normal resizable Tk window that mirrors the phone URL controls.
    SetWindowDisplayAffinity (WDA_NONE) makes it invisible to Teams/Zoom
    screen-share capture while it remains visible on-screen."""

    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Voice Answer")
        # Non-resizable so the OS never swaps the cursor to the resize/drag
        # ("length") pointer when hovering the window. Resizing is done with
        # the four custom corner grips below (drag them) — the cursor stays a
        # plain arrow. Move the window by dragging the title bar.
        self.root.geometry("500x740")
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)
        # Hide from taskbar (WS_EX_TOOLWINDOW on Windows).
        self.root.attributes("-toolwindow", True)
        self.root.configure(bg=UI_BG, cursor="arrow")

        # Apply WDA_NONE after the window is mapped so it's invisible to capture.
        self.root.after(200, self._apply_affinity)
        # Ensure the window is fully laid out before mainloop() takes over.
        self.root.update_idletasks()

        # ---- Header ---- #
        header = tk.Frame(self.root, bg=UI_BG)
        header.pack(fill="x", padx=12, pady=(10, 4))
        tk.Label(header, text="Voice Answer", fg=UI_ACCENT, bg=UI_BG,
                 font=("Segoe UI", 13, "bold")).pack(side="left")
        self.badge = tk.Label(header, text="idle", fg=UI_MUTED, bg=UI_BG,
                              font=("Segoe UI", 9))
        self.badge.pack(side="right")

        # ---- Settings panel ---- #
        panel = tk.Frame(self.root, bg=UI_BG)
        panel.pack(fill="x", padx=12, pady=4)

        self.role_var = tk.StringVar(value=CONTROLLER.role)
        self.topic_var = tk.StringVar(value=CONTROLLER.topic)
        self.amode_var = tk.StringVar(value=CONTROLLER.answer_mode)
        self.engine_var = tk.StringVar(value=CONTROLLER.engine)
        self._opt_row(panel, "Role", self.role_var, ROLE_NAMES,
                      CONTROLLER.set_role)
        self.topic_om = self._opt_row(
            panel, "Topic", self.topic_var,
            ROLES.get(CONTROLLER.role, TOPIC_NAMES), CONTROLLER.set_topic)
        self._built_topics = "|".join(
            ROLES.get(CONTROLLER.role, TOPIC_NAMES))
        self._opt_row(panel, "Mode", self.amode_var, ANSWER_MODE_NAMES,
                      CONTROLLER.set_answer_mode)
        self._opt_row(panel, "Engine", self.engine_var, ENGINE_NAMES,
                      CONTROLLER.set_engine)
        self.provider_var = None
        if len(PROVIDER_CHOICES) > 1:
            self.provider_var = tk.StringVar(value=CONTROLLER.provider)
            self._opt_row(panel, "Model", self.provider_var,
                          PROVIDER_CHOICES, CONTROLLER.set_provider)
        self.whisper_var = tk.StringVar(
            value={"auto": "Auto", "cuda": "GPU", "cpu": "CPU"}.get(
                CONTROLLER.whisper_device, "Auto"))
        self._opt_row(panel, "Speech", self.whisper_var,
                      ["Auto", "GPU", "CPU"], self._set_whisper)
        # STT engine: local Whisper (offline) or a configured cloud provider.
        self.stt_var = tk.StringVar(
            value=self._stt_label(CONTROLLER.stt_provider))
        self.stt_dd = self._opt_row(
            panel, "STT", self.stt_var,
            [self._stt_label(p) for p in stt_available_providers()],
            self._set_stt)
        self._built_stt = "|".join(stt_available_providers())
        self.monitor_var = None
        if MONITOR_COUNT > 1:
            self.monitor_var = tk.StringVar(
                value=f"Screen {CONTROLLER.screenshot_monitor}"
                if CONTROLLER.screenshot_monitor > 0 else "All screens")
            labels = [f"Screen {i}" for i in range(1, MONITOR_COUNT + 1)] \
                + ["All screens"]
            self._opt_row(panel, "Screen", self.monitor_var, labels,
                          self._set_monitor)

        # ---- Action buttons ---- #
        btn_row = tk.Frame(self.root, bg=UI_BG)
        btn_row.pack(fill="x", padx=12, pady=4)
        self.voice_btn = self._btn(btn_row, "🎤 Voice",
                                    CONTROLLER.toggle, UI_SURFACE, UI_TEXT)
        self.voice_btn.pack(side="left", expand=True, fill="x", padx=(0, 4))
        self.kb_btn = self._btn(btn_row, "⌨ Keyboard",
                                 self._kb_clicked, UI_SURFACE, UI_TEXT)
        self.kb_btn.pack(side="left", expand=True, fill="x", padx=4)
        self.live_btn = self._btn(btn_row, "🔴 Live",
                                  CONTROLLER.toggle_live, UI_SURFACE, UI_TEXT)
        self.live_btn.pack(side="left", expand=True, fill="x", padx=4)
        self.mute_btn = self._btn(btn_row, "🔇 Mute",
                                  CONTROLLER.toggle_muted, UI_SURFACE, UI_TEXT)
        self.mute_btn.pack(side="left", expand=True, fill="x", padx=(4, 0))

        # ---- More actions ---- #
        row2 = tk.Frame(self.root, bg=UI_BG)
        row2.pack(fill="x", padx=12, pady=4)
        self._btn(row2, "📸 Screenshot → Ask",
                  self._shot_clicked, UI_SURFACE, UI_TEXT).pack(
                      side="left", expand=True, fill="x", padx=(0, 4))
        self._btn(row2, "🔄 Re-ask",
                  lambda: threading.Thread(target=CONTROLLER.reask,
                                          daemon=True).start(),
                  UI_SURFACE, UI_TEXT).pack(
                      side="left", expand=True, fill="x", padx=4)
        self._btn(row2, "✅ Check",
                  self._check_clicked, UI_SURFACE, UI_TEXT).pack(
                      side="left", expand=True, fill="x", padx=(4, 0))

        # ---- Ask bar ---- #
        askbar = tk.Frame(self.root, bg=UI_BG)
        askbar.pack(fill="x", padx=12, pady=4)
        self.ask_var = tk.StringVar()
        self.ask_entry = tk.Entry(askbar, textvariable=self.ask_var,
                                  font=("Segoe UI", 10), bg=UI_SURFACE,
                                  fg=UI_TEXT, insertbackground=UI_TEXT,
                                  relief="flat", highlightthickness=0,
                                  cursor="arrow")
        self.ask_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
        # Enter in the ask bar sends the question (the phone page does the
        # same), so a question can be asked without the mouse.
        self.ask_entry.bind("<Return>", lambda _e: self._do_ask(False))
        self._btn(askbar, "Ask",
                  lambda: self._do_ask(False), UI_ACCENT, "white").pack(
                      side="left", padx=(0, 2))
        self._btn(askbar, "New",
                  lambda: self._do_ask(True), UI_SURFACE, UI_TEXT).pack(
                      side="left")

        # ---- Follow-up buttons ---- #
        fu_row = tk.Frame(self.root, bg=UI_BG)
        fu_row.pack(fill="x", padx=12, pady=4)
        fu_btns = [
            self._btn(fu_row, lbl,
                      lambda k=kind: threading.Thread(
                          target=lambda: CONTROLLER.elaborate(k),
                          daemon=True).start(),
                      UI_SURFACE, UI_TEXT)
            for lbl, kind in [("📝 Example", "example"),
                              ("📖 Explain more", "explain"),
                              ("💡 Simpler", "simpler")]
        ]
        fu_btns[0].pack(side="left", expand=True, fill="x", padx=(0, 4))
        fu_btns[1].pack(side="left", expand=True, fill="x", padx=(0, 4))
        fu_btns[2].pack(side="left", expand=True, fill="x")  # last — no trailing pad

        # ---- Transcript / question ---- #
        self.transcript_lbl = tk.Label(self.root, text="—", fg=UI_MUTED,
                                        bg=UI_BG, font=("Segoe UI", 9),
                                        wraplength=390, anchor="w", justify="left")
        self.transcript_lbl.pack(fill="x", padx=12, pady=(4, 2))

        # ---- Answer card ---- #
        ans_frame = tk.Frame(self.root, bg=UI_SURFACE)
        ans_frame.pack(fill="both", expand=True, padx=12, pady=6)
        ans_head = tk.Frame(ans_frame, bg=UI_SURFACE)
        ans_head.pack(fill="x")
        tk.Label(ans_head, text="Answer", fg=UI_MUTED, bg=UI_SURFACE,
                 font=("Segoe UI", 9, "bold")).pack(side="left")
        self.font_size = [20]
        tk.Button(ans_head, text="A-", command=self._font_minus,
                  bg=UI_SURFACE, fg=UI_TEXT, relief="flat", bd=0,
                  cursor="arrow", font=("Segoe UI", 8)).pack(side="right")
        tk.Button(ans_head, text="A+", command=self._font_plus,
                  bg=UI_SURFACE, fg=UI_TEXT, relief="flat", bd=0,
                  cursor="arrow", font=("Segoe UI", 8)).pack(side="right")
        # Scrollable text widget for the answer (replaces Label).
        ans_scroll = tk.Scrollbar(ans_frame)
        ans_scroll.pack(side="right", fill="y")
        self.answer_txt = tk.Text(ans_frame, height=8, wrap="word",
                                  bg=UI_SURFACE, fg=UI_TEXT,
                                  font=("Segoe UI", self.font_size[0]),
                                  relief="flat", highlightthickness=0,
                                  state="disabled", yscrollcommand=ans_scroll.set,
                                  cursor="arrow")
        self.answer_txt.pack(side="left", fill="both", expand=True, pady=(2, 0))
        ans_scroll.config(command=self.answer_txt.yview)
        self.answer_txt.tag_configure("muted", foreground=UI_MUTED)
        self.answer_txt.tag_configure("code", font=("Consolas", 10))
        self._set_answer_text("Waiting... use Voice or Keyboard to ask a question.",
                              muted=True)
        # Mouse wheel scrolling works on disabled widgets too. Bound to the
        # text AND the scrollbar (a wheel over the bar otherwise does nothing),
        # and deltas are accumulated so precision wheels/trackpads that send
        # small increments still scroll.
        self.answer_txt.bind("<MouseWheel>", self._wheel)
        ans_scroll.bind("<MouseWheel>", self._wheel)
        self.meta_lbl = tk.Label(ans_frame, text="", fg=UI_MUTED,
                                  bg=UI_SURFACE, font=("Segoe UI", 8))
        self.meta_lbl.pack(fill="x")

        # ---- History ---- #
        hist_head = tk.Frame(self.root, bg=UI_BG)
        hist_head.pack(fill="x", padx=12, pady=(4, 0))
        tk.Label(hist_head, text="History", fg=UI_MUTED, bg=UI_BG,
                 font=("Segoe UI", 9, "bold")).pack(side="left")
        tk.Button(hist_head, text="Clear", command=self._clear_history,
                  bg=UI_BG, fg=UI_MUTED, relief="flat", bd=0,
                  cursor="arrow", font=("Segoe UI", 8)).pack(side="right")
        self.history_list = tk.Text(self.root, height=4, bg=UI_SURFACE,
                                    fg=UI_MUTED, font=("Segoe UI", 8),
                                    relief="flat", highlightthickness=0,
                                    cursor="arrow")
        self.history_list.pack(fill="x", padx=12, pady=(0, 8))

        # ---- custom resize grips at the four corners ---- #
        # The window is non-resizable so the OS never swaps the cursor to the
        # resize/drag pointer. Instead, these four corner grips are dragged to
        # resize — they are ordinary widgets, so the cursor stays a plain arrow.
        self._grip = None  # active drag state
        self._MIN_W, self._MIN_H = 420, 560
        self._grips = []
        for corner, cfg in (("nw", {"x": 0, "y": 0, "anchor": "nw"}),
                            ("ne", {"relx": 1.0, "y": 0, "anchor": "ne"}),
                            ("sw", {"x": 0, "rely": 1.0, "anchor": "sw"}),
                            ("se", {"relx": 1.0, "rely": 1.0, "anchor": "se"})):
            grip = tk.Frame(self.root, width=14, height=14, bg=UI_SURFACE,
                            highlightthickness=1, highlightbackground=UI_MUTED,
                            cursor="arrow")
            grip.place(cfg)
            grip.bind("<Button-1>", lambda e, c=corner: self._grip_press(e, c))
            grip.bind("<B1-Motion>", self._grip_drag)
            self._grips.append(grip)

        self.root.after(250, self._refresh)

        # Right-Ctrl double-tap focuses this window's ask bar (the --gui
        # window is the one the user types into).
        global ASK_WINDOW
        ASK_WINDOW = self

    def focus_ask(self):
        """Give the ask text bar keyboard focus so a question can be typed
        without clicking it (Right-Ctrl double-tap routes here). If the
        window was hidden via the phone's Minimize button, show it first."""
        try:
            if self.root.state() == "withdrawn":
                self.root.deiconify()
                hwnd = int(self.root.winfo_id())
                if hwnd:
                    ctypes.windll.user32.ShowWindow(
                        wintypes.HWND(hwnd), 5)   # 5 = SW_SHOW
                self.root.lift()
            self.ask_entry.focus_force()
            self.ask_entry.icursor("end")
        except Exception:  # noqa: BLE001 - window may already be destroyed
            pass

    def _grip_press(self, event, corner):
        """Start a resize drag from one of the four corner grips."""
        self._grip = {
            "corner": corner,
            "sx": event.x_root,
            "sy": event.y_root,
            "w": self.root.winfo_width(),
            "h": self.root.winfo_height(),
            "x": self.root.winfo_x(),
            "y": self.root.winfo_y(),
        }

    def _grip_drag(self, event):
        """Resize the window while a corner grip is dragged. Only the corner
        being pulled changes size/position; the opposite corner stays put."""
        g = self._grip
        if not g:
            return
        dx = event.x_root - g["sx"]
        dy = event.y_root - g["sy"]
        w, h = g["w"], g["h"]
        x, y = g["x"], g["y"]
        if g["corner"] in ("se", "ne"):
            w = max(self._MIN_W, g["w"] + dx)
        else:
            w = max(self._MIN_W, g["w"] - dx)
            x = g["x"] + (g["w"] - w)
        if g["corner"] in ("se", "sw"):
            h = max(self._MIN_H, g["h"] + dy)
        else:
            h = max(self._MIN_H, g["h"] - dy)
            y = g["y"] + (g["h"] - h)
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        # Let the WM apply the new geometry before the next press reads
        # winfo_width/height, so drags from a different corner see fresh values.
        self.root.update_idletasks()

    def enable(self):
        """Called by load_models() once models are ready — unlock the UI."""
        CONTROLLER.ready = True

    def _btn(self, parent, text, cmd, bg, fg):
        return tk.Button(parent, text=text, command=cmd,
                         font=("Segoe UI", 9, "bold"),
                         bg=bg, fg=fg, activebackground=bg, activeforeground=fg,
                         relief="flat", bd=0, highlightthickness=0,
                         disabledforeground=UI_MUTED, cursor="arrow",
                         padx=6, pady=7)

    def _opt_row(self, parent, label, var, names, cmd):
        row = tk.Frame(parent, bg=UI_BG)
        row.pack(fill="x", pady=2)
        tk.Label(row, text=label, width=7, anchor="w", fg=UI_MUTED, bg=UI_BG,
                 font=("Segoe UI", 9)).pack(side="left")
        dd = HiddenDropdown(row, var, names, cmd)
        dd.pack(side="left", fill="x", expand=True)
        return dd

    def _rebuild_topic_menu(self, topics):
        # Close any open dropdown popups first so they don't linger
        # and get captured while the menu is being rebuilt.
        _close_all_dropdown_popups()
        self.topic_om.set_options(topics)

        # Flush the display and immediately re-apply affinity so any popup
        # HWND created during rebuild is protected without a timing gap.
        try:
            self.root.update_idletasks()
            hwnd = int(self.root.winfo_id())
            if hwnd:
                root_hwnd = ctypes.windll.user32.GetAncestor(
                    wintypes.HWND(hwnd), GA_ROOT) or wintypes.HWND(hwnd)
                ctypes.windll.user32.SetWindowDisplayAffinity(
                    root_hwnd, WDA_EXCLUDEFROMCAPTURE)
                _apply_affinity_to_tree(root_hwnd)
                for wh in _get_all_process_windows():
                    if wh != root_hwnd:
                        _apply_affinity_to_hwnd(wh)
        except Exception:  # noqa: BLE001
            pass

    def _set_whisper(self, label):
        inv = {"Auto": "auto", "GPU": "cuda", "CPU": "cpu"}
        CONTROLLER.set_whisper_device(inv.get(label, "auto"))

    @staticmethod
    def _stt_label(name):
        """Provider name -> dropdown label (local gets the offline hint)."""
        return STT_LABELS.get(name, name)

    def _set_stt(self, label):
        """STT dropdown -> switch the transcription engine (map label back)."""
        inv = {v: k for k, v in STT_LABELS.items()}
        CONTROLLER.set_stt_provider(inv.get(label, "local"))

    def _set_monitor(self, label):
        if label.startswith("All"):
            CONTROLLER.set_screenshot_monitor(0)
        else:
            CONTROLLER.set_screenshot_monitor(int(label.split()[-1]))

    def _kb_clicked(self):
        if CONTROLLER.mode == "text":
            KEYS.stop_text_mode(send=True)
        else:
            KEYS.start_text_mode()

    def _shot_clicked(self):
        if CONTROLLER.ready and not CONTROLLER.busy:
            threading.Thread(target=CONTROLLER.answer_screenshot,
                             daemon=True).start()

    def _check_clicked(self):
        threading.Thread(target=self._run_check, daemon=True).start()

    def _run_check(self):
        res = check_connections()
        STATE.update(answer=res)
        try:
            self.root.after(0, lambda: messagebox.showinfo(
                "Connection check", res))
        except Exception:  # noqa: BLE001
            pass

    def _do_ask(self, new_session):
        """Ask bar Ask/New buttons. `new_session` (the red New button) only
        drops the follow-up thread - answer_text(fresh=True) resets
        CONTROLLER.context; the visible History is kept, exactly like the
        phone page's red New button (/ask?fresh=1)."""
        text = self.ask_var.get().strip()
        if not text:
            return
        self.ask_var.set("")
        threading.Thread(target=CONTROLLER.answer_text,
                         args=(text, new_session), daemon=True).start()

    def _font_plus(self):
        self.font_size[0] = min(self.font_size[0] + 2, 32)
        self._apply_fonts()

    def _font_minus(self):
        self.font_size[0] = max(self.font_size[0] - 2, 12)
        self._apply_fonts()

    def _apply_fonts(self):
        """Resize both the prose and the code-block fonts together (A+/A−)."""
        size = self.font_size[0]
        self.answer_txt.config(font=("Segoe UI", size))
        self.answer_txt.tag_configure("code",
                                      font=("Consolas", max(8, size - 10)))

    def _clear_history(self):
        """Clear button: empty the visible history AND the follow-up context,
        exactly like the phone page's /clear endpoint."""
        STATE.clear_history()
        CONTROLLER.context = []
        self.history_list.delete("1.0", "end")

    def _set_answer_text(self, text, muted=False):
        """Set answer text widget content, optionally styled as muted.

        Skips the rebuild when the text is unchanged — the 250ms refresh calls
        this constantly, and a delete+reinsert of the same content snaps the
        scroll position back to the top, which is why the answer appeared
        un-scrollable. While streaming, only the newly arrived text is appended
        (O(delta) instead of re-rendering the whole answer every poll) and the
        first visible line is preserved so a mid-stream scroll isn't reset;
        when an answer finishes, _refresh scrolls to the top."""
        prev = getattr(self, '_last_answer', None)
        if text == prev:
            return  # unchanged — nothing to rebuild (a rebuild resets the view)
        # Remember the first visible line so a streaming update keeps position.
        try:
            top = self.answer_txt.index("@0,0")
        except tk.TclError:
            top = "1.0"
        self.answer_txt.config(state="normal")
        if muted:
            self.answer_txt.delete("1.0", "end")
            self.answer_txt.insert("1.0", text, "muted")
            self._in_code = False
        elif prev and text.startswith(prev):
            # Streaming continuation — insert only the new part. Tagging keeps
            # the fence state (`_in_code`) left by the previous content.
            self._insert_stream_delta(text[len(prev):])
        else:
            # Fresh/replaced answer — full rebuild.
            self.answer_txt.delete("1.0", "end")
            self._insert_full(text)
        self.answer_txt.config(state="disabled")
        self._last_answer = text
        if getattr(self, '_streaming', False):
            self.answer_txt.yview(top)  # mid-stream — keep the user's position
        else:
            self.answer_txt.yview_moveto(0)  # fresh/completed answer — from top

    def _insert_full(self, text):
        """Insert a complete answer with code-block rendering (split on ```)."""
        self._in_code = False
        parts = text.split("```")
        for i, part in enumerate(parts):
            if not part:
                continue
            if i % 2 == 1:  # inside backtick fence = code
                self.answer_txt.insert("end", part, "code")
            else:
                self.answer_txt.insert("end", part)
        self._in_code = (len(parts) - 1) % 2 == 1  # open fence if odd count

    def _insert_stream_delta(self, delta):
        """Append newly streamed text, tagging code spans from the fence state
        left by the existing content. O(len(delta)) — not a full re-render."""
        parts = delta.split("```")
        for i, part in enumerate(parts):
            if not part:
                continue
            if (self._in_code + i) % 2 == 1:  # currently inside a code fence
                self.answer_txt.insert("end", part, "code")
            else:
                self.answer_txt.insert("end", part)
        self._in_code = (self._in_code + len(parts) - 1) % 2

    def _render_answer(self, text):
        self._set_answer_text(text, muted=False)

    def _wheel(self, event):
        """Scroll the answer widget on a mouse wheel event. Windows notches are
        multiples of 120, but precision wheels/trackpads can send smaller
        deltas; accumulate them so a slow scroll still moves (the old
        int(-delta/120) rounded small deltas to 0 and did nothing)."""
        accum = getattr(self, '_wheel_accum', 0) + event.delta
        steps = int(accum / 120)
        if steps:
            self._wheel_accum = accum - steps * 120
            self.answer_txt.yview_scroll(-steps, "units")
        else:
            self._wheel_accum = accum

    def _apply_affinity(self):
        """After the window is mapped, apply WDA_EXCLUDEFROMCAPTURE so it
        is invisible to Teams/Zoom screen-share capture (DXGI/Desktop Duplication).
        Uses WDA_EXCLUDEFROMCAPTURE with the real top-level HWND (via GetAncestor),
        then walks the entire window tree (root + all descendants) and applies
        affinity to every HWND. Re-runs every 100 ms so newly opened dropdowns
        are immediately covered. Walking the tree (not just EnumWindows) is
        needed because Tk OptionMenu dropdown popups are children of the root
        that don't always appear in a top-level EnumWindows scan."""
        if not _DXVA_AVAILABLE:
            log.warning("SetWindowDisplayAffinity not available on this system")
            return
        try:
            hwnd = int(self.root.winfo_id())
            if hwnd == 0:
                self.root.after(100, self._apply_affinity)
                return
            # GetAncestor(GA_ROOT) returns the real top-level OS HWND.
            # Tk's winfo_id() returns an embedded handle that the API rejects.
            root_hwnd = ctypes.windll.user32.GetAncestor(
                wintypes.HWND(hwnd), GA_ROOT)
            if not root_hwnd:
                root_hwnd = wintypes.HWND(hwnd)
            ok = ctypes.windll.user32.SetWindowDisplayAffinity(
                root_hwnd, WDA_EXCLUDEFROMCAPTURE)
            if ok:
                # Steady-state 100ms poll — debug, not info, or the log fills
                # with ~1 MB/hour of repeated "applied" lines.
                log.debug("SetWindowDisplayAffinity applied (hwnd=%s)", root_hwnd)
            else:
                err = ctypes.windll.kernel32.GetLastError()
                log.warning("SetWindowDisplayAffinity failed, error=%d", err)

            # Walk the root window's entire child tree and apply affinity to
            # every HWND. This catches Tk OptionMenu popups that are children
            # of the root (via GW_CHILD) and may not appear in a process-wide
            # EnumWindows scan as top-level windows.
            GW_CHILD = 5
            GW_HWNDNEXT = 2
            _apply_affinity_to_tree(root_hwnd)

            # Fallback: also hit all process windows (visible or not) in case
            # any popups are top-level desktop windows not children of root.
            for win_hwnd in _get_all_process_windows():
                if win_hwnd != root_hwnd:
                    _apply_affinity_to_hwnd(win_hwnd)

            # Re-run every 100 ms to cover dropdowns that appear later.
            self.root.after(100, self._apply_affinity)
        except Exception as e:  # noqa: BLE001
            log.warning("SetWindowDisplayAffinity exception: %s", e)

    def toggle_minimize(self):
        """Hide the window (withdraw) or bring it back - the phone page's
        'Minimize PC' / 'Restore PC' button. A window hidden via withdraw()
        keeps its WDA_EXCLUDEFROMCAPTURE affinity, so it never shows in a
        screen share either way. The new state is mirrored to STATE so the
        phone button label flips."""
        try:
            if self.root.state() == "withdrawn":
                self.root.deiconify()
                hwnd = int(self.root.winfo_id())
                if hwnd:
                    # Windows: deiconify() alone can leave a never-shown OS
                    # window hidden - force a real SW_SHOW (same trick as
                    # ControlWindow._toggle_visible).
                    ctypes.windll.user32.ShowWindow(
                        wintypes.HWND(hwnd), 5)   # 5 = SW_SHOW
                self.root.lift()
                STATE.update(gui_minimized=False)
            else:
                self.root.withdraw()
                STATE.update(gui_minimized=True)
        except Exception:  # noqa: BLE001 - window may already be destroyed
            pass

    def _refresh(self):
        snap = STATE.snapshot()
        mode, status = snap["mode"], snap["status"]
        muted = snap.get("muted", False)

        # Track streaming: suppress scroll-to-top during token streaming.
        # When processing ends, scroll to top so user sees the full answer.
        if status == "processing":
            self._streaming = True
        elif getattr(self, '_streaming', False):
            self._streaming = False
            # Processing just ended — scroll to top to show the complete answer.
            self.answer_txt.after(0, lambda: self.answer_txt.yview_moveto(0))

        # Badge
        if status == "reading":
            self.badge.config(text="READING SCREEN", fg=UI_AMBER)
        elif mode == "live":
            lbl = "LIVE - answering" if status == "processing" \
                else "LIVE - listening"
            self.badge.config(text=lbl, fg=UI_RED)
        elif mode == "voice" or status == "recording":
            self.badge.config(text="VOICE - recording", fg=UI_RED)
        elif mode == "text":
            self.badge.config(text="TEXT - typing", fg=UI_BLUE)
        elif status == "processing":
            self.badge.config(text="PROCESSING", fg=UI_AMBER)
        else:
            self.badge.config(text="idle", fg=UI_MUTED)

        # Mute button
        self.mute_btn.config(
            text="🔇 Unmute" if muted else "🔇 Mute",
            bg=UI_RED if muted else UI_SURFACE,
            fg="white" if muted else UI_TEXT,
            activebackground=UI_RED if muted else UI_SURFACE)

        # Live button
        if mode == "live":
            self.live_btn.config(text="⏹ Stop Live", bg=UI_RED, fg="white",
                                  activebackground=UI_RED)
        else:
            self.live_btn.config(
                text="🔴 Live",
                bg=UI_SURFACE if mode == "idle" else UI_MUTED,
                fg=UI_TEXT,
                state="normal" if CONTROLLER.ready and mode == "idle"
                else "disabled")

        # Voice button
        if status == "recording":
            self.voice_btn.config(text="⏹ Stop Recording", bg=UI_RED,
                                   fg="white", activebackground=UI_RED)
        elif mode == "text":
            self.voice_btn.config(text="🎤 Voice", state="disabled",
                                   bg=UI_SURFACE, fg=UI_MUTED)
        else:
            self.voice_btn.config(
                text="🎤 Voice",
                bg=UI_GREEN if CONTROLLER.ready else UI_SURFACE,
                fg="white" if CONTROLLER.ready else UI_MUTED,
                state="normal" if CONTROLLER.ready else "disabled")

        # Dropdowns sync
        if self.role_var.get() != snap.get("role"):
            self.role_var.set(snap.get("role"))
        topics = snap.get("topics") or TOPIC_NAMES
        sig = "|".join(topics)
        if sig != self._built_topics:
            self._rebuild_topic_menu(topics)
            self._built_topics = sig
        if self.topic_var.get() != snap.get("topic"):
            self.topic_var.set(snap.get("topic"))
        if self.amode_var.get() != snap.get("answer_mode"):
            self.amode_var.set(snap.get("answer_mode"))
        if self.engine_var.get() != snap.get("engine"):
            self.engine_var.set(snap.get("engine"))
        if self.provider_var is not None and \
                self.provider_var.get() != snap.get("provider"):
            self.provider_var.set(snap.get("provider"))
        want_w = {"auto": "Auto", "cuda": "GPU", "cpu": "CPU"}.get(
            snap.get("whisper_device", "auto"), "Auto")
        if self.whisper_var.get() != want_w:
            self.whisper_var.set(want_w)
        # STT engine dropdown (list rebuilt if config changed; selection
        # synced when changed from the phone).
        avail = snap.get("stt_providers") or ["local"]
        stt_sig = "|".join(avail)
        if stt_sig != self._built_stt:
            self.stt_dd.set_options([self._stt_label(p) for p in avail])
            self._built_stt = stt_sig
        want_stt = self._stt_label(snap.get("stt_provider", "local"))
        if self.stt_var.get() != want_stt:
            self.stt_var.set(want_stt)
        if self.monitor_var is not None:
            mon = snap.get("screenshot_monitor", 1)
            want = "All screens" if mon == 0 else f"Screen {mon}"
            if self.monitor_var.get() != want:
                self.monitor_var.set(want)

        # Transcript & answer
        txt = snap.get("transcript", "")
        self.transcript_lbl.config(
            text=("Q: " + txt) if txt else "—")
        self._render_answer(snap.get("answer", ""))
        elapsed = snap.get("elapsed", "")
        tokens = snap.get("tokens", "")
        meta = " ".join(x for x in [elapsed, tokens] if x)
        self.meta_lbl.config(text=meta)

        # History — rebuild only when the visible history actually changed
        # (avoids re-rendering the widget on every 250ms poll).
        history = snap.get("history", [])
        hist_sig = tuple((h.get("q") or "")[:60] + "\x00" + (h.get("a") or "")[:60]
                         for h in history[-10:])
        if hist_sig != getattr(self, '_hist_sig', None):
            self._hist_sig = hist_sig
            self.history_list.delete("1.0", "end")
            for h in history[-10:]:
                q = (h.get("q") or "")[:60]
                a = (h.get("a") or "")[:60]
                self.history_list.insert("end", f"Q: {q}\n")
                self.history_list.insert("end", f"A: {a}\n\n")

        self.root.after(250, self._refresh)


# --------------------------------------------------------------------------- #
# ---------------------- PREMIUM DESKTOP WINDOW ------------------------------ #
# --------------------------------------------------------------------------- #

# Premium design constants
P_BG = "#0C0E14"
P_SURFACE = "#13161F"
P_SURFACE2 = "#1A1E2A"
P_SURFACE3 = "#212636"
P_BORDER = "#1C1F24"
P_BORDER2 = "#2B2D33"
P_TEXT = "#E8ECF4"
P_MUTED = "#8B93A7"
P_FAINT = "#565D70"
P_ACCENT = "#7C6FFF"
P_ACCENT_GLOW = "#1B1830"
P_ACCENT2 = "#6366F1"
P_GREEN = "#22C55E"
P_GREEN_GLOW = "#091A0C"
P_RED = "#EF4444"
P_RED_GLOW = "#190909"
P_BLUE = "#3B82F6"
P_BLUE_GLOW = "#090E1A"
P_AMBER = "#F59E0B"
P_AMBER_GLOW = "#181305"


class PremiumWindow:
    """The premium world-class WhisperDesk desktop GUI.

    Architecture: same STATE + CONTROLLER backend. This class ONLY replaces
    the Tk UI — all business logic is untouched.
    """

    # -- init -------------------------------------------------------------- #
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("WhisperDesk")
        self.root.geometry("1280x800")
        self.root.minsize(1024, 640)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=P_BG)

        # Sidebar collapse state
        self._sidebar_collapsed = False

        # Track conversation history for the UI
        self._displayed_q = ""
        self._displayed_a = ""
        self._conversation_frames = []  # [(transcript_frame, answer_frame), ...]
        self._pending_transcript = ""   # transcript received before answer
        self._in_refresh = False

        # Command palette state
        self._cmd_open = False

        # Overlay panel state
        self._overlay = None  # None | "context" | "history" | "settings" | "model"

        # Waveform animation state
        self._waveform_job = None
        self._waveform_bars = []

        self._build_ui()
        self.root.after(250, self._refresh)

    # -- enable (called by load_models) ------------------------------------- #
    def enable(self):
        CONTROLLER.ready = True

    # -- UI construction --------------------------------------------------- #
    def _build_ui(self):
        """Build the complete premium UI: top bar + sidebar + workspace."""
        # Custom window chrome removal — let tkinter handle native frame
        # but style everything deeply

        # Root background
        self.root.configure(bg=P_BG)

        # Build regions in order
        self._build_top_bar()
        self._build_sidebar()
        self._build_workspace()
        self._build_status_bar()

        # Command palette (hidden until Ctrl+K)
        self._build_command_palette()

        # Overlay container (context, history, settings panels)
        self._overlay_container = tk.Frame(self.root, bg=P_BG)
        self._overlay_container.place(x=220, y=48, relwidth=1, relheight=1, anchor="nw")
        self._overlay_container.place_forget()

    def _build_top_bar(self):
        """Top bar: logo + name | breathing room | status + controls."""
        self._top = tk.Frame(self.root, bg=P_BG, height=48)
        self._top.pack(fill="x")
        self._top.pack_propagate(False)

        # Left: logo + brand
        brand = tk.Frame(self._top, bg=P_BG)
        brand.pack(side="left", padx=(16, 0), fill="y")

        # Logo mark — subtle gradient square with inner glow
        logo_frame = tk.Frame(brand, width=28, height=28, bg=P_BG)
        logo_frame.pack_propagate(False)
        logo_frame.pack(side="left", pady=10, padx=(0, 10))
        logo_canvas = tk.Canvas(logo_frame, width=28, height=28,
                                bg=P_BG, highlightthickness=0)
        logo_canvas.pack()
        # Draw rounded rect background
        r = 7
        logo_canvas.create_oval(2, 2, 26, 26,
                                fill="#1A1E2A", outline="")
        # Draw inner accent circle
        logo_canvas.create_oval(6, 6, 22, 22,
                                fill=P_ACCENT, outline="")
        # Inner highlight
        logo_canvas.create_oval(8, 8, 12, 12,
                                fill="#B0B8FF", outline="")

        tk.Label(brand, text="WhisperDesk", fg=P_TEXT, bg=P_BG,
                 font=("Segoe UI", 13, "bold")).pack(side="left", pady=10)

        # Right cluster: status pill + privacy + settings + more
        cluster = tk.Frame(self._top, bg=P_BG)
        cluster.pack(side="right", padx=8, fill="y")

        # Status pill — colored label showing current state
        self._status_pill = tk.Frame(cluster, padx=10, pady=4,
                                      bg=P_GREEN_GLOW)
        self._status_pill.pack(side="left", pady=10, padx=4)
        self._status_dot = tk.Frame(self._status_pill, width=6, height=6,
                                     bg=P_GREEN)
        self._status_dot.pack(side="left", pady=0, padx=(0, 6))
        # Round the status pill
        self._round_pill(self._status_pill)
        self._status_label = tk.Label(self._status_pill, text="Ready",
                                      fg=P_GREEN, bg=P_GREEN_GLOW,
                                      font=("Segoe UI", 10, "bold"))
        self._status_label.pack(side="left", pady=0)

        # Privacy indicator
        priv_frame = tk.Frame(cluster, padx=8, pady=4, bg=P_SURFACE2)
        priv_frame.pack(side="left", pady=10, padx=4)
        self._round_pill(priv_frame)
        self._priv_icon = tk.Label(priv_frame, text="●",
                                    fg=P_GREEN, bg=P_SURFACE2,
                                    font=("Segoe UI", 7))
        self._priv_icon.pack(side="left", pady=0, padx=(0, 4))
        self._priv_label = tk.Label(priv_frame, text="Private",
                                      fg=P_MUTED, bg=P_SURFACE2,
                                      font=("Segoe UI", 10))
        self._priv_label.pack(side="left", pady=0)

        # Settings button
        self._settings_btn = self._icon_btn(cluster, "⚙",
                                            self._open_settings, P_BG)
        self._settings_btn.pack(side="left", pady=10, padx=2)

        # More menu button
        self._more_btn = self._icon_btn(cluster, "⋮",
                                        self._open_more, P_BG)
        self._more_btn.pack(side="left", pady=10, padx=(2, 8))

        # Separator line below top bar
        sep = tk.Frame(self.root, height=1, bg=P_BORDER)
        sep.pack(fill="x", side="top")

    def _build_sidebar(self):
        """Left sidebar: workspace nav + intelligence + system sections."""
        self._sidebar = tk.Frame(self.root, bg=P_SURFACE, width=220)
        self._sidebar.pack(side="left", fill="y")
        self._sidebar.pack_propagate(False)

        # Section: Workspace
        self._section("Workspace", [
            ("Live",         "∿",  self._nav_live),
            ("History",      "⏱",  self._nav_history),
            ("Context",      "▣",  self._nav_context),
            ("Screen",       "□",  self._nav_screen),
        ])

        # Section: Intelligence
        self._section("Intelligence", [
            ("Model",       "▣",  self._nav_model),
            ("Prompt",      "▣",  self._noop),
            ("Knowledge",    "▣",  self._noop),
        ])

        # Spacer
        spacer = tk.Frame(self._sidebar, bg=P_SURFACE, height=20)
        spacer.pack(fill="x")

        # Section: System
        self._section("System", [
            ("Audio",       "♫",  self._noop),
            ("Devices",     "▣",  self._noop),
            ("Performance", "▣",  self._noop),
        ])

        # Bottom: engine toggle
        bottom = tk.Frame(self._sidebar, bg=P_SURFACE)
        bottom.pack(side="bottom", fill="x", pady=8, padx=8)

        # Engine indicator
        self._engine_frame = tk.Frame(bottom, bg=P_SURFACE2, padx=8, pady=6)
        self._engine_frame.pack(fill="x")
        self._round_pill(self._engine_frame)
        self._engine_label = tk.Label(self._engine_frame, text="Offline",
                                       fg=P_MUTED, bg=P_SURFACE2,
                                       font=("Segoe UI", 9, "bold"))
        self._engine_label.pack(pady=2)

    def _section(self, title, items):
        """Build one sidebar section with a title and nav items."""
        header = tk.Frame(self._sidebar, bg=P_SURFACE, padx=12)
        header.pack(fill="x", pady=(16, 4))
        tk.Label(header, text=title.upper(), fg=P_FAINT, bg=P_SURFACE,
                 font=("Segoe UI", 9, "bold")).pack(anchor="w")

        for label_text, icon, cmd in items:
            self._sidebar_item(label_text, icon, cmd)

    def _sidebar_item(self, label_text, icon, cmd):
        """Build one sidebar nav item (icon + label, hover/active states)."""
        item = tk.Frame(self._sidebar, bg=P_SURFACE, cursor="arrow",
                        padx=12, pady=0)
        item.pack(fill="x")

        # Left accent bar (hidden until active)
        accent = tk.Frame(item, width=3, bg=P_ACCENT)
        accent.place(x=0, y=0, relheight=1)
        accent.pack(fill="y", side="left")

        # Icon
        icon_lbl = tk.Label(item, text=icon, fg=P_MUTED, bg=P_SURFACE,
                            font=("Segoe UI", 12), width=2, anchor="center")
        icon_lbl.pack(side="left", pady=6, padx=(4, 8))

        # Label
        lbl = tk.Label(item, text=label_text, fg=P_MUTED, bg=P_SURFACE,
                       font=("Segoe UI", 12))
        lbl.pack(side="left", pady=6)

        # Store reference for active state updates
        item._accent = accent
        item._icon = icon_lbl
        item._lbl = lbl
        item._cmd = cmd
        item._label_text = label_text

        def _on_enter(e, f=item):
            if f._lbl.cget("fg") != P_ACCENT:
                f.configure(bg=P_SURFACE2)
                f._icon.configure(bg=P_SURFACE2)
                f._lbl.configure(bg=P_SURFACE2, fg=P_TEXT)

        def _on_leave(e, f=item):
            if f._lbl.cget("fg") != P_ACCENT:
                f.configure(bg=P_SURFACE)
                f._icon.configure(bg=P_SURFACE)
                f._lbl.configure(bg=P_SURFACE, fg=P_MUTED)

        def _on_click(e, f=item):
            self._set_active_sidebar(f._label_text)
            f._cmd()

        item.bind("<Enter>", _on_enter)
        item.bind("<Leave>", _on_leave)
        item.bind("<Button-1>", _on_click)
        for child in item.winfo_children():
            child.bind("<Enter>", _on_enter)
            child.bind("<Leave>", _on_leave)
            child.bind("<Button-1>", _on_click)

        # Track items for active state
        if not hasattr(self, "_sidebar_items"):
            self._sidebar_items = []
        self._sidebar_items.append(item)

    def _set_active_sidebar(self, label_text):
        """Highlight the active sidebar item."""
        for item in getattr(self, "_sidebar_items", []):
            if item._label_text == label_text:
                item.configure(bg=P_SURFACE3)
                item._icon.configure(bg=P_SURFACE3)
                item._lbl.configure(bg=P_SURFACE3, fg=P_ACCENT)
                item._accent.configure(bg=P_ACCENT)
            else:
                item.configure(bg=P_SURFACE)
                item._icon.configure(bg=P_SURFACE)
                item._lbl.configure(bg=P_SURFACE, fg=P_MUTED)
                item._accent.configure(bg="transparent")

    def _build_workspace(self):
        """Main conversation workspace — the hero of the layout."""
        self._workspace = tk.Frame(self.root, bg=P_BG)
        self._workspace.pack(side="left", fill="both", expand=True)

        # Scrollable conversation canvas
        canvas_bg = tk.Frame(self._workspace, bg=P_BG)

        self._conv_canvas = tk.Canvas(canvas_bg, bg=P_BG,
                                      highlightthickness=0, bd=0)
        scrollbar = tk.Scrollbar(canvas_bg, orient="vertical",
                                  command=self._conv_canvas.yview)
        self._conv_canvas.configure(yscrollcommand=scrollbar.set)

        self._conv_frame = tk.Frame(self._conv_canvas, bg=P_BG, padx=40, pady=20)
        self._conv_window = self._conv_canvas.create_window(
            (0, 0), window=self._conv_frame, anchor="nw")

        scrollbar.pack(side="right", fill="y")
        canvas_bg.pack(fill="both", expand=True)
        self._conv_canvas.pack(side="left", fill="both", expand=True)

        # Auto-scroll when content changes
        self._conv_frame.bind("<Configure>",
                               lambda _: self._conv_canvas.configure(
                                   scrollregion=self._conv_canvas.bbox("all")))
        self._conv_canvas.bind("<Configure>",
                                lambda e: self._conv_canvas.itemconfig(
                                    self._conv_window, width=e.width))

        # Mouse wheel scrolling on canvas
        def _on_wheel(e):
            self._conv_canvas.yview_scroll(int(-e.delta / 120), "units")
        self._conv_canvas.bind("<MouseWheel>", _on_wheel)

        # Empty state
        self._empty_state()

        # Bind Ctrl+K for command palette
        self.root.bind("<Control-KeyPress-k>", lambda e: self._toggle_cmd())

    def _empty_state(self):
        """Show the beautiful empty state when no conversation exists."""
        if hasattr(self, "_empty_frame") and self._empty_frame.winfo_exists():
            return

        self._empty_frame = tk.Frame(self._conv_frame, bg=P_BG)
        self._empty_frame.pack(fill="both", expand=True)

        # Microphone icon (SVG path drawn on canvas)
        icon_f = tk.Frame(self._empty_frame, bg=P_BG, height=80)
        icon_f.pack(pady=(60, 0))
        icon_f.pack_propagate(False)
        icon_c = tk.Canvas(icon_f, width=64, height=64, bg=P_BG,
                           highlightthickness=0)
        icon_c.pack()
        icon_c.create_oval(8, 8, 56, 56, fill=P_SURFACE2, outline="")
        icon_c.create_oval(20, 20, 44, 44, fill=P_SURFACE3, outline="")
        icon_c.create_line(32, 24, 32, 36, fill=P_ACCENT, width=2,
                           capstyle="round")
        icon_c.create_arc(22, 32, 42, 52, start=0, extent=180,
                          style="arc", fill=P_ACCENT, width=2)

        tk.Label(self._empty_frame, text="Ready when you are",
                 fg=P_TEXT, bg=P_BG,
                 font=("Segoe UI", 20, "bold")).pack(pady=(24, 8))
        tk.Label(self._empty_frame,
                 text="Start talking, or press Ctrl+Alt+R to begin recording.",
                 fg=P_MUTED, bg=P_BG,
                 font=("Segoe UI", 13)).pack()

        # Subtle hint pills
        hint_row = tk.Frame(self._empty_frame, bg=P_BG)
        hint_row.pack(pady=(24, 0))
        for hint in ["Hold Right Ctrl to talk", "Caps Lock to type"]:
            p = tk.Frame(hint_row, bg=P_SURFACE2, padx=10, pady=5)
            p.pack(side="left", padx=4)
            self._round_pill(p)
            tk.Label(p, text=hint, fg=P_MUTED, bg=P_SURFACE2,
                     font=("Segoe UI", 10)).pack()

    def _build_status_bar(self):
        """Bottom status bar: audio state + primary controls."""
        self._status_bar = tk.Frame(self.root, bg=P_SURFACE, height=56)
        self._status_bar.pack(side="bottom", fill="x")
        self._status_bar.pack_propagate(False)

        sep = tk.Frame(self._status_bar, height=1, bg=P_BORDER)
        sep.pack(side="top", fill="x")

        inner = tk.Frame(self._status_bar, bg=P_SURFACE)
        inner.pack(fill="x", padx=16, pady=0)

        # Left: listening indicator
        left = tk.Frame(inner, bg=P_SURFACE)
        left.pack(side="left", fill="y", pady=8)

        # Animated waveform (5 bars)
        self._waveform_frame = tk.Frame(left, bg=P_SURFACE)
        self._waveform_frame.pack(side="left", padx=(0, 12))
        self._waveform_bars = []
        for i in range(5):
            bar = tk.Frame(self._waveform_frame, width=3, height=8,
                           bg=P_ACCENT if False else P_SURFACE3)
            bar.pack(side="left", padx=1)
            bar._target = 8
            self._waveform_bars.append(bar)

        # Status message
        self._status_msg = tk.Label(left, text="Idle — waiting for you",
                                     fg=P_MUTED, bg=P_SURFACE,
                                     font=("Segoe UI", 12))
        self._status_msg.pack(side="left", pady=8)

        # Right: control buttons
        right = tk.Frame(inner, bg=P_SURFACE)
        right.pack(side="right", fill="y", pady=8)

        self._pause_btn = self._text_btn(right, "Pause", self._noop,
                                          P_SURFACE2, P_TEXT)
        self._pause_btn.pack(side="left", padx=4)
        self._clear_btn = self._text_btn(right, "Clear", self._clear_conv,
                                          P_SURFACE2, P_MUTED)
        self._clear_btn.pack(side="left", padx=4)

    def _build_command_palette(self):
        """Ctrl+K command palette — floating modal."""
        self._cmd_root = tk.Frame(self.root, bg="#1A1A1A")
        self._cmd_root.place(relx=0.5, rely=0.38, relwidth=0.5, anchor="center")
        self._cmd_root.place_forget()

        # Modal card
        self._cmd_card = tk.Frame(self._cmd_root, bg=P_SURFACE,
                                  padx=0, pady=0)
        self._cmd_card.pack(fill="both", expand=True)
        self._round_pill(self._cmd_card, radius=12)

        # Search input
        self._cmd_input_frame = tk.Frame(self._cmd_card, bg=P_SURFACE2,
                                         padx=12, pady=12)
        self._cmd_input_frame.pack(fill="x")
        self._cmd_input = tk.Entry(self._cmd_input_frame, bg=P_SURFACE2,
                                    fg=P_TEXT, insertbackground=P_TEXT,
                                    font=("Segoe UI", 14), relief="flat",
                                    bd=0, highlightthickness=0)
        self._cmd_input.pack(fill="x")
        self._cmd_input.insert(0, "Type a command...")
        self._cmd_input.configure(fg=P_FAINT)
        self._cmd_input.bind("<FocusIn>", self._cmd_input_focus_in)
        self._cmd_input.bind("<FocusOut>", self._cmd_input_focus_out)
        self._cmd_input.bind("<KeyRelease>", self._cmd_filter)
        self._cmd_input.bind("<Return>", self._cmd_execute)
        self._cmd_input.bind("<Escape>", lambda _: self._cmd_hide())
        self._cmd_input.bind("<Up>", lambda _: self._cmd_nav(-1))
        self._cmd_input.bind("<Down>", lambda _: self._cmd_nav(1))

        # Command list
        self._cmd_list_frame = tk.Frame(self._cmd_card, bg=P_SURFACE)
        self._cmd_list_frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        # Divider
        tk.Frame(self._cmd_card, height=1, bg=P_BORDER).pack(fill="x")

        self._cmd_hint = tk.Frame(self._cmd_card, bg=P_SURFACE, padx=12, pady=6)
        self._cmd_hint.pack(fill="x")
        tk.Label(self._cmd_hint, text="↑↓ navigate  ·  Enter select  ·  Esc close",
                  fg=P_FAINT, bg=P_SURFACE, font=("Segoe UI", 9)).pack(side="left")
        tk.Label(self._cmd_hint, text="Ctrl+K", fg=P_FAINT, bg=P_SURFACE,
                 font=("Segoe UI", 9)).pack(side="right")

        # Commands data
        self._all_commands = [
            ("Start listening",         "ctrl+alt+r",  self._start_listening),
            ("Stop listening",           "ctrl+alt+r",  self._stop_listening),
            ("Toggle live mode",         "",             self._toggle_live),
            ("Clear conversation",      "",             self._clear_conv),
            ("Capture screen",          "",             self._do_screenshot),
            ("Open history",            "",             self._nav_history),
            ("Open settings",            "",             self._open_settings),
            ("Toggle mute",             "",             self._toggle_mute),
        ]
        self._cmd_selected_idx = 0
        self._cmd_filtered = list(self._all_commands)
        self._cmd_item_widgets = []
        self._render_cmd_list()

        # Global key binding for Ctrl+K
        self.root.bind("<Control-KeyPress-k>", lambda _: self._toggle_cmd())

    # -- command palette methods ------------------------------------------ #
    def _toggle_cmd(self):
        if self._cmd_open:
            self._cmd_hide()
        else:
            self._cmd_show()

    def _cmd_show(self):
        self._cmd_open = True
        self._cmd_root.place(relx=0.5, rely=0.38, relwidth=0.5, anchor="center")
        self._cmd_input.focus_set()
        self._cmd_input.select_all()
        self._cmd_filtered = list(self._all_commands)
        self._cmd_selected_idx = 0
        self._render_cmd_list()

    def _cmd_hide(self):
        self._cmd_open = False
        self._cmd_root.place_forget()
        self.root.focus()

    def _cmd_input_focus_in(self, e):
        if self._cmd_input.get() == "Type a command...":
            self._cmd_input.delete(0, "end")
            self._cmd_input.configure(fg=P_TEXT)

    def _cmd_input_focus_out(self, e):
        if not self._cmd_input.get():
            self._cmd_input.insert(0, "Type a command...")
            self._cmd_input.configure(fg=P_FAINT)

    def _cmd_filter(self, e):
        q = self._cmd_input.get().lower()
        if q in ("type a command...", ""):
            self._cmd_filtered = list(self._all_commands)
        else:
            self._cmd_filtered = [
                (name, key, cmd) for name, key, cmd in self._all_commands
                if q in name.lower()
            ]
        self._cmd_selected_idx = 0
        self._render_cmd_list()

    def _cmd_nav(self, delta):
        if not self._cmd_filtered:
            return
        self._cmd_selected_idx = max(0, min(
            len(self._cmd_filtered) - 1,
            self._cmd_selected_idx + delta))
        self._render_cmd_list()

    def _cmd_execute(self, e=None):
        if self._cmd_filtered and 0 <= self._cmd_selected_idx < len(self._cmd_filtered):
            _, _, cmd = self._cmd_filtered[self._cmd_selected_idx]
            self._cmd_hide()
            cmd()

    def _render_cmd_list(self):
        """Render the command list items."""
        # Remove old widgets
        for w in self._cmd_item_widgets:
            w.destroy()
        self._cmd_item_widgets = []

        if not self._cmd_filtered:
            lbl = tk.Label(self._cmd_list_frame, text="No commands found",
                            fg=P_FAINT, bg=P_SURFACE, font=("Segoe UI", 12))
            lbl.pack(fill="x", pady=12)
            self._cmd_item_widgets.append(lbl)
            return

        for idx, (name, key, _) in enumerate(self._cmd_filtered):
            item = tk.Frame(self._cmd_list_frame, bg=P_SURFACE, cursor="arrow",
                            padx=8, pady=6)
            item.pack(fill="x")
            if idx == self._cmd_selected_idx:
                item.configure(bg=P_SURFACE3)

            tk.Label(item, text=name, fg=P_TEXT if idx == self._cmd_selected_idx
                     else P_MUTED, bg=item.cget("bg"),
                     font=("Segoe UI", 12)).pack(side="left")
            if key:
                k = tk.Frame(item, bg=P_BORDER2, padx=6, pady=2)
                k.pack(side="right")
                self._round_pill(k, radius=4)
                tk.Label(k, text=key, fg=P_MUTED, bg=P_BORDER2,
                         font=("Segoe UI", 9)).pack()
            self._cmd_item_widgets.append(item)

            def _on_enter(e, f=item, i=idx):
                f.configure(bg=P_SURFACE3)
                f.winfo_children()[0].configure(fg=P_TEXT)
                self._cmd_selected_idx = i
                self._render_cmd_list()
            def _on_leave(e, f=item, i=idx):
                f.configure(bg=P_SURFACE)
                f.winfo_children()[0].configure(fg=P_MUTED)
                self._render_cmd_list()
            def _on_click(e, i=idx):
                self._cmd_selected_idx = i
                self._cmd_execute()
            item.bind("<Enter>", _on_enter)
            item.bind("<Leave>", _on_leave)
            item.bind("<Button-1>", _on_click)
            for child in item.winfo_children():
                child.bind("<Enter>", _on_enter)
                child.bind("<Leave>", _on_leave)
                child.bind("<Button-1>", _on_click)

    # -- sidebar navigation handlers -------------------------------------- #
    def _nav_live(self):
        self._close_overlay()

    def _nav_history(self):
        self._show_history_panel()

    def _nav_context(self):
        self._show_context_panel()

    def _nav_screen(self):
        self._do_screenshot()

    def _nav_model(self):
        self._show_model_panel()

    def _noop(self):
        pass

    # -- action handlers -------------------------------------------------- #
    def _start_listening(self):
        if CONTROLLER.ready:
            CONTROLLER.start_voice()

    def _stop_listening(self):
        if CONTROLLER.recording:
            CONTROLLER.stop_voice()

    def _toggle_live(self):
        if CONTROLLER.ready:
            CONTROLLER.toggle_live()

    def _clear_conv(self):
        STATE.update(transcript="", answer="")
        self._displayed_q = ""
        self._displayed_a = ""
        # Clear conversation bubbles
        for f in self._conversation_frames:
            try:
                f[0].destroy()
                f[1].destroy()
            except Exception:  # noqa: BLE001
                pass
        self._conversation_frames = []
        self._pending_transcript = ""
        self._show_empty_state()

    def _do_screenshot(self):
        if CONTROLLER.ready and not CONTROLLER.busy:
            threading.Thread(target=CONTROLLER.answer_screenshot,
                             daemon=True).start()

    def _toggle_mute(self):
        CONTROLLER.toggle_muted()

    def _open_settings(self):
        self._show_settings_panel()

    def _open_more(self):
        # Build a small dropdown menu
        menu = tk.Frame(self.root, bg=P_SURFACE2, padx=4, pady=4,
                        cursor="arrow")
        x = self.root.winfo_x() + self.root.winfo_width() - 160
        y = 48 + 4
        menu.place(x=x, y=y, width=160, anchor="nw")
        self._round_pill(menu, radius=10)

        items = [
            ("Check connections", self._check_conn),
            ("Restart",            self._restart_app),
            ("Quit",              self._quit_app),
        ]
        for label, cmd in items:
            row = tk.Frame(menu, bg=P_SURFACE2, padx=8, pady=6)
            row.pack(fill="x")
            lbl = tk.Label(row, text=label, fg=P_TEXT, bg=P_SURFACE2,
                           font=("Segoe UI", 11))
            lbl.pack(side="left")

            def _on_enter(e, r=row, l=lbl):
                r.configure(bg=P_SURFACE3)
                l.configure(bg=P_SURFACE3)
            def _on_leave(e, r=row, l=lbl):
                r.configure(bg=P_SURFACE2)
                l.configure(bg=P_SURFACE2)
            def _on_click(e, c=cmd, m=menu):
                menu.destroy()
                c()
            row.bind("<Enter>", _on_enter)
            row.bind("<Leave>", _on_leave)
            row.bind("<Button-1>", _on_click)
            for child in row.winfo_children():
                child.bind("<Enter>", _on_enter)
                child.bind("<Leave>", _on_leave)
                child.bind("<Button-1>", _on_click)

        # Dismiss on click-away
        def _dismiss(e):
            menu.destroy()
        self.root.bind("<Button-1>", _dismiss)

    def _check_conn(self):
        threading.Thread(target=self._run_check, daemon=True).start()

    def _run_check(self):
        res = check_connections()
        STATE.update(answer=res)

    def _restart_app(self):
        def _do():
            try:
                LIVE.stop()
            except Exception:  # noqa: BLE001
                pass
            try:
                KEYS.cleanup()
            except Exception:  # noqa: BLE001
                pass
            try:
                if CONTROLLER.recorder:
                    CONTROLLER.recorder.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                if WEB_SERVER:
                    WEB_SERVER.shutdown()
                    WEB_SERVER.server_close()
            except Exception:  # noqa: BLE001
                pass
            subprocess.Popen([sys.executable, os.path.abspath(__file__)],
                             close_fds=True)
            os._exit(0)
        threading.Thread(target=_do, daemon=True).start()

    def _quit_app(self):
        self.root.quit()

    # -- overlay panels -------------------------------------------------- #
    def _close_overlay(self):
        self._overlay_container.place_forget()
        self._overlay = None

    def _show_context_panel(self):
        """Slide-in context/topic selection panel."""
        self._overlay = "context"
        panel = tk.Frame(self._overlay_container, bg=P_SURFACE,
                         width=320, padx=0, pady=0)
        panel.pack(side="right", fill="y")
        panel.pack_propagate(False)

        # Header
        hdr = tk.Frame(panel, bg=P_SURFACE, padx=20, pady=16)
        hdr.pack(fill="x")
        tk.Label(hdr, text="Context", fg=P_TEXT, bg=P_SURFACE,
                 font=("Segoe UI", 15, "bold")).pack(side="left")
        close_btn = self._icon_btn(hdr, "✕", self._close_overlay, P_SURFACE)
        close_btn.pack(side="right")

        # Current topic
        snap = STATE.snapshot()
        current = snap.get("topic", "General")
        cur_frame = tk.Frame(panel, bg=P_ACCENT_GLOW, padx=12, pady=8)
        cur_frame.pack(fill="x", padx=16, pady=(0, 12))
        self._round_pill(cur_frame)
        tk.Label(cur_frame, text="Active: " + current, fg=P_ACCENT,
                 bg=P_ACCENT_GLOW, font=("Segoe UI", 10, "bold")).pack()

        # Search
        search_frame = tk.Frame(panel, bg=P_SURFACE2, padx=10, pady=8)
        search_frame.pack(fill="x", pady=(0, 12))
        self._round_pill(search_frame)
        tk.Entry(search_frame, bg=P_SURFACE2, fg=P_TEXT,
                 insertbackground=P_TEXT, font=("Segoe UI", 11),
                 relief="flat", bd=0, highlightthickness=0,
                 textvariable=tk.StringVar()).pack(fill="x")

        # Topic list
        list_frame = tk.Frame(panel, bg=P_SURFACE)
        list_frame.pack(fill="both", expand=True, padx=16)

        topics = snap.get("topics", [])
        roles = snap.get("roles", [])
        for topic in topics:
            row = tk.Frame(list_frame, bg=P_SURFACE, cursor="arrow",
                           padx=10, pady=6)
            row.pack(fill="x")
            tk.Label(row, text=topic, fg=P_TEXT if topic == current
                     else P_MUTED, bg=row.cget("bg"),
                     font=("Segoe UI", 11)).pack(side="left")

            def _sel(t=topic, r=row):
                CONTROLLER.set_topic(t)
                r.configure(bg=P_SURFACE3)
                self.root.after(300, self._close_overlay)

            def _on_enter(e, r=row):
                r.configure(bg=P_SURFACE2)
            def _on_leave(e, r=row, is_curr=topic == current):
                r.configure(bg=P_SURFACE if is_curr else P_SURFACE)
            row.bind("<Enter>", _on_enter)
            row.bind("<Leave>", _on_leave)
            row.bind("<Button-1>", lambda e, t=topic: CONTROLLER.set_topic(t))
            for child in row.winfo_children():
                child.bind("<Button-1>", lambda e, t=topic: CONTROLLER.set_topic(t))

        self._overlay_container.place(x=220, y=48, relwidth=1, relheight=1, anchor="nw")

    def _show_history_panel(self):
        """History overlay panel."""
        self._overlay = "history"
        panel = tk.Frame(self._overlay_container, bg=P_SURFACE,
                         width=400, padx=0, pady=0)
        panel.pack(side="right", fill="y")
        panel.pack_propagate(False)

        hdr = tk.Frame(panel, bg=P_SURFACE, padx=20, pady=16)
        hdr.pack(fill="x")
        tk.Label(hdr, text="History", fg=P_TEXT, bg=P_SURFACE,
                 font=("Segoe UI", 15, "bold")).pack(side="left")
        close_btn = self._icon_btn(hdr, "✕", self._close_overlay, P_SURFACE)
        close_btn.pack(side="right")
        tk.Button(hdr, text="Clear all", fg=P_MUTED, bg=P_SURFACE,
                  font=("Segoe UI", 9), relief="flat", bd=0,
                  cursor="arrow", command=lambda: (STATE.clear_history(),
                                                    CONTROLLER.context.clear(),
                                                    self._refresh_history())).pack(side="right", padx=8)

        list_frame = tk.Frame(panel, bg=P_SURFACE)
        list_frame.pack(fill="both", expand=True, padx=16, pady=8)
        self._refresh_history_panel(list_frame)

        self._overlay_container.place(x=220, y=48, relwidth=1, relheight=1, anchor="nw")

    def _refresh_history_panel(self, list_frame):
        for w in list_frame.winfo_children():
            w.destroy()
        snap = STATE.snapshot()
        history = snap.get("history", [])
        if not history:
            tk.Label(list_frame, text="No conversations yet.",
                     fg=P_FAINT, bg=P_SURFACE,
                     font=("Segoe UI", 12)).pack(pady=20)
            return
        for h in reversed(history[-20:]):
            item = tk.Frame(list_frame, bg=P_SURFACE2, padx=12, pady=10)
            item.pack(fill="x", pady=2)
            self._round_pill(item, radius=8)
            q = (h.get("q") or "")[:60]
            a = (h.get("a") or "")[:80]
            tk.Label(item, text=q, fg=P_TEXT, bg=P_SURFACE2,
                     font=("Segoe UI", 10, "bold"), anchor="w",
                     wraplength=340).pack(fill="x")
            tk.Label(item, text=a + ("..." if len(h.get("a", "")) > 80 else ""),
                     fg=P_MUTED, bg=P_SURFACE2,
                     font=("Segoe UI", 10), anchor="w",
                     wraplength=340).pack(fill="x", pady=(2, 0))

    def _show_model_panel(self):
        """Model selection floating panel."""
        self._overlay = "model"
        panel = tk.Frame(self._overlay_container, bg=P_SURFACE,
                         width=300, padx=0, pady=0)
        panel.pack(side="right", fill="y")
        panel.pack_propagate(False)

        hdr = tk.Frame(panel, bg=P_SURFACE, padx=20, pady=16)
        hdr.pack(fill="x")
        tk.Label(hdr, text="Model", fg=P_TEXT, bg=P_SURFACE,
                 font=("Segoe UI", 15, "bold")).pack(side="left")
        close_btn = self._icon_btn(hdr, "✕", self._close_overlay, P_SURFACE)
        close_btn.pack(side="right")

        snap = STATE.snapshot()
        engine = snap.get("engine", "offline")
        provider = snap.get("provider", "Offline")

        # Current model card
        cur = tk.Frame(panel, bg=P_SURFACE2, padx=16, pady=12)
        cur.pack(fill="x", pady=(0, 12))
        self._round_pill(cur, radius=10)
        name = provider if engine == "online" else OLLAMA_MODEL
        tk.Label(cur, text=name, fg=P_TEXT, bg=P_SURFACE2,
                 font=("Segoe UI", 13, "bold")).pack(anchor="w")
        engine_txt = "Cloud" if engine == "online" else "Local"
        badge = tk.Frame(cur, bg=P_GREEN_GLOW if engine == "offline"
                         else P_BLUE_GLOW, padx=8, pady=2)
        badge.pack(anchor="w", pady=(4, 0))
        self._round_pill(badge)
        tk.Label(badge, text=engine_txt + (" • Ollama" if engine == "offline" else ""),
                 fg=P_GREEN if engine == "offline" else P_BLUE,
                 bg=badge.cget("bg"), font=("Segoe UI", 9, "bold")).pack()

        # Switch buttons
        engines_frame = tk.Frame(panel, bg=P_SURFACE, padx=16)
        engines_frame.pack(fill="x")
        for eng, label, color in [("offline", "Offline (Local)", P_GREEN),
                                   ("online", "Online (Cloud)", P_BLUE)]:
            btn = tk.Frame(engines_frame, bg=color if engine == eng
                           else P_SURFACE2, cursor="arrow", padx=12, pady=8)
            btn.pack(fill="x", pady=2)
            self._round_pill(btn)
            tk.Label(btn, text=label, fg=P_TEXT if engine == eng
                     else P_MUTED, bg=btn.cget("bg"),
                     font=("Segoe UI", 11, "bold")).pack(anchor="w")

            def _set_eng(e=eng, b=btn):
                CONTROLLER.set_engine(e)
                self.root.after(200, self._close_overlay)

            def _on_enter(ev, b=btn, is_active=engine == eng):
                if not is_active:
                    b.configure(bg=P_SURFACE3)
            def _on_leave(ev, b=btn, is_active=engine == eng):
                if not is_active:
                    b.configure(bg=P_SURFACE2)
            btn.bind("<Button-1>", _set_eng)
            btn.bind("<Enter>", _on_enter)
            btn.bind("<Leave>", _on_leave)

        self._overlay_container.place(x=220, y=48, relwidth=1, relheight=1, anchor="nw")

    def _show_settings_panel(self):
        """Full-screen settings overlay."""
        self._overlay = "settings"
        panel = tk.Frame(self._overlay_container, bg=P_BG)
        panel.pack(side="right", fill="both", expand=True)

        hdr = tk.Frame(panel, bg=P_BG, padx=32, pady=20)
        hdr.pack(fill="x")
        tk.Label(hdr, text="Settings", fg=P_TEXT, bg=P_BG,
                 font=("Segoe UI", 22, "bold")).pack(side="left")
        close_btn = self._icon_btn(hdr, "✕", self._close_overlay, P_BG)
        close_btn.pack(side="right")

        # Two-column layout
        content = tk.Frame(panel, bg=P_BG)
        content.pack(fill="both", expand=True, padx=32, pady=(0, 32))

        nav = tk.Frame(content, bg=P_BG, width=180)
        nav.pack(side="left", fill="y", padx=(0, 32))
        nav.pack_propagate(False)

        pages = ["General", "Audio", "AI", "Privacy", "Screen", "Phone", "Advanced"]
        self._settings_nav_items = []
        for i, page in enumerate(pages):
            row = tk.Frame(nav, bg=P_BG, cursor="arrow", padx=8, pady=6)
            row.pack(fill="x")
            lbl = tk.Label(row, text=page, fg=P_TEXT if i == 0 else P_MUTED,
                           bg=P_BG, font=("Segoe UI", 12))
            lbl.pack(side="left")
            row._lbl = lbl

            def _sel(p=page, r=row):
                self._show_settings_page(p)
            def _on_enter(e, r=row): r.configure(bg=P_SURFACE2)
            def _on_leave(e, r=row): r.configure(bg=P_BG)
            row.bind("<Button-1>", _sel)
            lbl.bind("<Button-1>", _sel)
            row.bind("<Enter>", _on_enter)
            row.bind("<Leave>", _on_leave)
            self._settings_nav_items.append(row)

        # Settings page container
        self._settings_page = tk.Frame(content, bg=P_SURFACE, padx=24, pady=20)
        self._settings_page.pack(side="left", fill="both", expand=True)
        self._round_pill(self._settings_page, radius=12)

        self._show_settings_page("General")

    def _show_settings_page(self, page):
        """Render settings page content for the given category."""
        for w in self._settings_page.winfo_children():
            w.destroy()

        title_map = {
            "General": "General",
            "Audio": "Audio",
            "AI": "AI",
            "Privacy": "Privacy & Security",
            "Screen": "Screen Capture",
            "Phone": "Phone",
            "Advanced": "Advanced",
        }
        tk.Label(self._settings_page, text=title_map.get(page, page),
                 fg=P_TEXT, bg=P_SURFACE,
                 font=("Segoe UI", 16, "bold")).pack(anchor="w", pady=(0, 16))

        snap = STATE.snapshot()

        if page == "General":
            self._add_settings_section("Startup", [
                ("Start hidden on launch", False, "start_hidden"),
                ("Always on top", True, "always_on_top"),
            ])
            self._add_settings_section("Display", [
                ("Font size", 12, "font_size"),
            ])

        elif page == "Audio":
            self._add_settings_section("Input", [
                ("Live threshold", 500, "live_threshold"),
                ("Silence gap (ms)", 800, "live_silence_ms"),
            ])
            self._add_settings_section("Voice Activity", [
                ("Use VAD", True, "live_vad"),
            ])

        elif page == "AI":
            engine = snap.get("engine", "offline")
            tk.Label(self._settings_page, text="Engine", fg=P_TEXT, bg=P_SURFACE,
                     font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(0, 4))
            for eng, label in [("offline", "Offline — Local Ollama"),
                                ("online", "Online — Cloud API")]:
                btn = tk.Frame(self._settings_page, bg=P_SURFACE2, cursor="arrow",
                               padx=12, pady=8)
                btn.pack(fill="x", pady=2)
                self._round_pill(btn)
                tk.Label(btn, text=label, fg=P_TEXT if engine == eng
                         else P_MUTED, bg=btn.cget("bg"),
                         font=("Segoe UI", 11)).pack(anchor="w")
                btn.bind("<Button-1>", lambda e, eng=eng: CONTROLLER.set_engine(eng))

        elif page == "Privacy":
            items = [
                ("Private — all processing on your machine", True, None),
                ("Cloud — questions sent to API", False, None),
            ]
            self._add_settings_section("Processing Mode", items)

        elif page == "Screen":
            self._add_settings_section("Capture", [
                ("Monitor", snap.get("screenshot_monitor", 1), "screenshot_monitor"),
            ])

        elif page == "Phone":
            tk.Label(self._settings_page, text="Open this URL on your phone browser:",
                     fg=P_MUTED, bg=P_SURFACE, font=("Segoe UI", 11)).pack(anchor="w")
            try:
                with open(os.path.join(BASE_DIR, "PHONE_URL.txt")) as f:
                    url_text = f.read().strip()
            except Exception:  # noqa: BLE001
                url_text = "Run the app to see the phone URL"
            url_frame = tk.Frame(self._settings_page, bg=P_SURFACE2, padx=12, pady=8)
            url_frame.pack(fill="x", pady=4)
            self._round_pill(url_frame)
            tk.Label(url_frame, text=url_text.split("\n")[-1].strip()
                     if url_text else "Not available",
                     fg=P_ACCENT, bg=P_SURFACE2,
                     font=("Segoe UI", 11)).pack(anchor="w")

        elif page == "Advanced":
            snap = STATE.snapshot()
            info = [
                ("Speech model", WHISPER_MODEL_SIZE),
                ("Speech device", snap.get("whisper_active", "cpu")),
                ("Ollama model", OLLAMA_MODEL),
                ("Web port", WEB_PORT),
            ]
            for k, v in info:
                row = tk.Frame(self._settings_page, bg=P_SURFACE)
                row.pack(fill="x", pady=2)
                tk.Label(row, text=k, fg=P_MUTED, bg=P_SURFACE,
                         font=("Segoe UI", 10)).pack(side="left")
                tk.Label(row, text=str(v), fg=P_TEXT, bg=P_SURFACE,
                         font=("Segoe UI", 10)).pack(side="right")

    def _add_settings_section(self, title, items):
        tk.Label(self._settings_page, text=title, fg=P_TEXT, bg=P_SURFACE,
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(12, 4))
        for label, default_val, key in items:
            row = tk.Frame(self._settings_page, bg=P_SURFACE2, padx=12, pady=8)
            row.pack(fill="x", pady=2)
            self._round_pill(row)
            tk.Label(row, text=label, fg=P_TEXT, bg=P_SURFACE2,
                     font=("Segoe UI", 11)).pack(side="left")

    # -- conversation bubble rendering ----------------------------------- #
    def _show_empty_state(self):
        """Ensure empty state is visible."""
        if not hasattr(self, "_empty_frame"):
            self._empty_state()
        if hasattr(self, "_empty_frame") and self._empty_frame.winfo_exists():
            self._empty_frame.pack()

    def _hide_empty_state(self):
        """Hide the empty state."""
        if hasattr(self, "_empty_frame") and self._empty_frame.winfo_exists():
            self._empty_frame.pack_forget()

    def _add_conversation_pair(self, transcript, answer, meta=""):
        """Add a new transcript + answer bubble pair to the conversation."""
        self._hide_empty_state()

        pair = tk.Frame(self._conv_frame, bg=P_BG)
        pair.pack(fill="x", pady=4)
        self._conversation_frames.append(pair)

        # Transcript bubble (You)
        transcript_frame = tk.Frame(pair, bg=P_SURFACE2, padx=14, pady=10)
        transcript_frame.pack(fill="x", pady=(0, 4), anchor="w")
        self._round_pill(transcript_frame, radius=12, sides=("tl", "tr", "bl", "br"))

        header_row = tk.Frame(transcript_frame, bg=P_SURFACE2)
        header_row.pack(fill="x", pady=(0, 4))
        tk.Label(header_row, text="You", fg=P_MUTED, bg=P_SURFACE2,
                 font=("Segoe UI", 9, "bold")).pack(side="left")
        if meta:
            tk.Label(header_row, text=meta, fg=P_FAINT, bg=P_SURFACE2,
                     font=("Segoe UI", 9)).pack(side="right")

        tk.Label(transcript_frame, text=transcript, fg=P_TEXT, bg=P_SURFACE2,
                 font=("Segoe UI", 13), wraplength=700, anchor="w",
                 justify="left").pack(fill="x")

        # Answer bubble (WhisperDesk)
        answer_frame = tk.Frame(pair, bg=P_SURFACE, padx=14, pady=10)
        answer_frame.pack(fill="x", anchor="w")
        self._round_pill(answer_frame, radius=12, sides=("tl", "tr", "bl", "br"))

        header_row2 = tk.Frame(answer_frame, bg=P_SURFACE)
        header_row2.pack(fill="x", pady=(0, 4))
        tk.Label(header_row2, text="WhisperDesk", fg=P_ACCENT, bg=P_SURFACE,
                 font=("Segoe UI", 9, "bold")).pack(side="left")

        answer_lbl = tk.Label(answer_frame, text=answer, fg=P_TEXT, bg=P_SURFACE,
                              font=("Segoe UI", 13), wraplength=700,
                              anchor="w", justify="left")
        answer_lbl.pack(fill="x")

        # Scroll to bottom
        self.root.after(10, lambda: self._conv_canvas.yview_moveto(1.0))

    def _update_last_answer(self, answer_text):
        """Update the text of the most recent answer bubble."""
        if not self._conversation_frames:
            return
        last_pair = self._conversation_frames[-1]
        # Find the answer label (second child of last pair, second child of answer_frame)
        try:
            answer_frame = last_pair.winfo_children()[1]  # answer_frame
            answer_lbl = answer_frame.winfo_children()[1]  # answer_lbl
            answer_lbl.configure(text=answer_text)
        except Exception:  # noqa: BLE001
            pass

    # -- refresh loop (4 Hz) -------------------------------------------- #
    def _refresh(self):
        """Poll STATE and update all UI elements. Runs at 4 Hz."""
        if self._in_refresh:
            self.root.after(250, self._refresh)
            return
        self._in_refresh = True

        try:
            snap = STATE.snapshot()
            mode = snap.get("mode", "idle")
            status = snap.get("status", "idle")
            transcript = snap.get("transcript", "")
            answer = snap.get("answer", "")
            engine = snap.get("engine", "offline")
            muted = snap.get("muted", False)

            # Update status pill + dot
            self._update_status_pill(mode, status, muted)

            # Update privacy indicator
            self._update_privacy(engine)

            # Update engine label in sidebar
            self._engine_label.configure(
                text="Offline" if engine == "offline" else "Online")

            # Update waveform animation
            self._update_waveform(mode, status)

            # Update status message
            self._update_status_msg(mode, status, transcript)

            # Update conversation
            self._update_conversation(transcript, answer, mode, status)

            # Update pause button
            if mode == "live":
                self._pause_btn.configure(text="Stop Live", bg=P_RED, fg="white")
            elif mode == "idle":
                self._pause_btn.configure(text="Pause", bg=P_SURFACE2, fg=P_TEXT)

        except Exception:  # noqa: BLE001
            pass
        finally:
            self._in_refresh = False
            self.root.after(250, self._refresh)

    def _update_status_pill(self, mode, status, muted):
        """Update the top-bar status pill color + label."""
        if muted:
            self._status_pill.configure(bg=P_RED_GLOW)
            self._round_pill(self._status_pill)
            self._status_dot.configure(bg=P_RED)
            self._status_label.configure(text="Muted", fg=P_RED, bg=P_RED_GLOW)
        elif mode == "live":
            self._status_pill.configure(bg=P_RED_GLOW)
            self._round_pill(self._status_pill)
            self._status_dot.configure(bg=P_RED)
            self._status_label.configure(
                text="LIVE" if status == "idle" else "LIVE",
                fg=P_RED, bg=P_RED_GLOW)
        elif mode == "voice" or status == "recording":
            self._status_pill.configure(bg=P_RED)
            self._round_pill(self._status_pill)
            self._status_dot.configure(bg="white")
            self._status_label.configure(text="REC", fg="white", bg=P_RED)
        elif status == "processing":
            self._status_pill.configure(bg=P_AMBER_GLOW)
            self._round_pill(self._status_pill)
            self._status_dot.configure(bg=P_AMBER)
            self._status_label.configure(text="Processing", fg=P_AMBER, bg=P_AMBER_GLOW)
        else:
            self._status_pill.configure(bg=P_GREEN_GLOW)
            self._round_pill(self._status_pill)
            self._status_dot.configure(bg=P_GREEN)
            self._status_label.configure(text="Ready", fg=P_GREEN, bg=P_GREEN_GLOW)

    def _update_privacy(self, engine):
        if engine == "offline":
            self._priv_icon.configure(text="🔒", fg=P_GREEN)
            self._priv_label.configure(text="Private", fg=P_MUTED)
        else:
            self._priv_icon.configure(text="☁️", fg=P_MUTED)
            self._priv_label.configure(text="Cloud AI", fg=P_MUTED)

    def _update_waveform(self, mode, status):
        """Start or stop the waveform animation based on listening state."""
        is_listening = (mode in ("voice", "live") or status == "recording"
                        or status == "processing")
        if is_listening:
            if not self._waveform_job:
                self._animate_waveform()
        else:
            if self._waveform_job:
                self.root.after_cancel(self._waveform_job)
                self._waveform_job = None
                for bar in self._waveform_bars:
                    bar.configure(height=8, bg=P_SURFACE3)

    def _animate_waveform(self):
        """Animate the 5-bar waveform while listening."""
        import random
        for bar in self._waveform_bars:
            h = random.randint(6, 22)
            bar.configure(height=h, bg=P_ACCENT)
        self._waveform_job = self.root.after(120, self._animate_waveform)

    def _update_status_msg(self, mode, status, transcript):
        """Update the bottom status bar message."""
        msg = ""
        if mode == "voice" or status == "recording":
            msg = "Listening... release to send"
        elif mode == "live":
            msg = "Live mode — listening continuously" if status == "idle" else "Live mode — answering..."
        elif mode == "text":
            msg = "Type your question and press Enter twice to send"
        elif status == "processing":
            msg = "Processing your question..."
        elif status == "reading":
            msg = "Reading the screen..."
        elif transcript and len(transcript) > 2:
            msg = "Transcript ready"
        else:
            msg = "Idle — waiting for you"
        self._status_msg.configure(text=msg)

    def _update_conversation(self, transcript, answer, mode, status):
        """Update the conversation view based on current STATE."""
        # If both transcript and answer are new (different from last display), add a pair
        has_transcript = bool(transcript and len(transcript) > 1)
        has_answer = bool(answer and len(answer) > 1)
        is_thinking = (answer == "Thinking...")

        if has_transcript and has_answer and not is_thinking:
            if (transcript != self._displayed_q
                    or (answer != self._displayed_a and answer != self._displayed_a)):
                # New complete answer
                if transcript != self._displayed_q:
                    # New question — add fresh bubble pair
                    snap = STATE.snapshot()
                    cap = snap.get("capture", "")
                    meta = ""
                    if cap:
                        parts = cap.split("|")
                        if len(parts) >= 2:
                            meta = parts[0].strip() + " · " + parts[-1].strip()
                    self._add_conversation_pair(transcript, answer, meta)
                    self._displayed_q = transcript
                    self._displayed_a = answer
                else:
                    # Same transcript, streaming answer update
                    self._displayed_a = answer
                    self._update_last_answer(answer)

    # -- helper widget factories ----------------------------------------- #
    def _icon_btn(self, parent, icon, cmd, bg=None):
        """Create a minimal icon button."""
        if bg is None:
            bg = P_BG
        btn = tk.Label(parent, text=icon, fg=P_MUTED, bg=bg,
                       font=("Segoe UI", 14), cursor="arrow",
                       padx=6, pady=4)
        btn.bind("<Button-1>", lambda e: cmd())
        btn.bind("<Enter>", lambda e: btn.configure(fg=P_TEXT))
        btn.bind("<Leave>", lambda e: btn.configure(fg=P_MUTED))
        return btn

    def _text_btn(self, parent, text, cmd, bg, fg):
        """Create a text button."""
        btn = tk.Label(parent, text=text, fg=fg, bg=bg,
                       font=("Segoe UI", 11, "bold"), cursor="arrow",
                       padx=12, pady=6)
        btn.bind("<Button-1>", lambda e: cmd())
        btn.bind("<Enter>", lambda e: btn.configure(bg=P_SURFACE3))
        btn.bind("<Leave>", lambda e: btn.configure(bg=bg))
        return btn

    def _round_pill(self, widget, radius=None, sides=None):
        """Apply rounded corners to a widget via canvas overlay trick.

        For simplicity, we skip the canvas drawing and rely on
        the background color + border-radius via tkinter's built-in
        styling where available. For true rounded corners, we use
        a Canvas-based approach for specific widgets only.
        """
        # tkinter doesn't support border-radius natively; we use a
        # canvas overlay for decorative frames. For buttons and labels,
        # the rounded appearance comes from the contained text and
        # matching background. This is a best-effort approach.

    def _round_pill_canvas(self, parent, radius=8, bg=P_SURFACE2):
        """Create a canvas with a rounded rect fill for use as a rounded bg."""
        c = tk.Canvas(parent, width=10, height=10, bg=bg,
                      highlightthickness=0, bd=0)
        c.configure(bg=bg)
        # Draw rounded rect (simplified — just an oval)
        c.create_oval(0, 0, 10, 10, fill=bg, outline="")
        return c

    def toggle_minimize(self):
        """Phone 'Minimize/Restore PC' button target for premium mode."""
        try:
            if self.root.state() == "withdrawn":
                self.root.deiconify()
                self.root.lift()
                STATE.update(gui_minimized=False)
            else:
                self.root.withdraw()
                STATE.update(gui_minimized=True)
        except Exception:  # noqa: BLE001 - window may already be destroyed
            pass

    # -- window run loop ------------------------------------------------- #
    def run(self):
        """Enter the Tk event loop on the main thread (blocks until closed)."""
        self.root.mainloop()


def main():
    """Entry point: start the web server, build the PC window, kick off model
    loading, register the global hotkeys + hold-keys (+ mouse control if
    configured), then run the Tk event loop. On exit, tear everything down."""
    global MAIN_WINDOW, MIN_WINDOW   # phone Kill / Minimize button targets
    log.info("starting up")
    # Process-wide: hide every Tk dropdown popup from screen-share capture at
    # the instant it opens (native #32768/SysShadow windows the 100ms poll
    # would otherwise leave exposed for up to one cycle).
    _install_win_event_affinity_hook()
    try:
        phone_url = start_web_server()
    except Exception as e:  # noqa: BLE001
        # No web server = no phone display; tell the user instead of dying
        # silently with no window.
        try:
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("Voice Answer", str(e))
            root.destroy()
        except Exception:  # noqa: BLE001
            pass
        return
    # Three launch modes:
    #   --hidden : phone URL only, no windows at all
    #   --gui    : only the PhoneGuiWindow (hidden-from-capture), no ControlWindow
    #   normal   : both ControlWindow and PhoneGuiWindow shown

    window = None
    phone_gui = None

    if START_GUI:
        # GUI mode: PhoneGuiWindow owns the sole Tk root + mainloop.
        # ControlWindow is not created at all.
        phone_gui = PhoneGuiWindow()
        MAIN_WINDOW = phone_gui
        MIN_WINDOW = phone_gui
        threading.Thread(target=load_models, args=(phone_gui,), daemon=True).start()
        if CONTROLLER.engine == "offline":
            threading.Thread(target=warm_up_llm, daemon=True).start()
        try:
            import keyboard
            keyboard.add_hotkey(HOTKEY_TOGGLE, CONTROLLER.toggle)
            keyboard.add_hotkey(HOTKEY_QUIT,
                                lambda: phone_gui.root.after(0,
                                                            phone_gui.root.destroy))
            log.info("hotkeys ready: %s / %s", HOTKEY_TOGGLE, HOTKEY_QUIT)
        except Exception:  # noqa: BLE001
            log.exception("keyboard hotkeys unavailable")
        KEYS.install()
        if MOUSE_CONTROL_DEFAULT:
            if CONTROLLER.set_mouse_control(True):
                log.info("mouse control auto-enabled from config")
            else:
                log.warning("mouse_control set but 'mouse' package missing")
        phone_gui.root.mainloop()

    elif START_PREMIUM:
        # Premium mode: new world-class desktop UI
        window = PremiumWindow()
        if START_HIDDEN:
            window.root.withdraw()
            phone_gui = None
        else:
            phone_gui = PhoneGuiWindow()
        MAIN_WINDOW = window
        MIN_WINDOW = phone_gui if phone_gui is not None else window
        if START_HIDDEN:
            STATE.update(gui_minimized=True)

        threading.Thread(target=load_models, args=(window,), daemon=True).start()
        if CONTROLLER.engine == "offline":
            threading.Thread(target=warm_up_llm, daemon=True).start()

        try:
            import keyboard
            keyboard.add_hotkey(HOTKEY_TOGGLE, CONTROLLER.toggle)
            keyboard.add_hotkey(HOTKEY_QUIT,
                                lambda: window.root.after(0, window.root.destroy))
            keyboard.add_hotkey(HOTKEY_SHOW,
                                lambda: window.root.after(0,
                                                          window.root.deiconify))
            log.info("hotkeys ready: %s / %s / %s", HOTKEY_TOGGLE,
                     HOTKEY_QUIT, HOTKEY_SHOW)
        except Exception:  # noqa: BLE001
            log.exception("keyboard hotkeys unavailable")

        KEYS.install()

        if MOUSE_CONTROL_DEFAULT:
            if CONTROLLER.set_mouse_control(True):
                log.info("mouse control auto-enabled from config")
            else:
                log.warning("mouse_control set but 'mouse' package missing")

        window.run()

    else:
        # Normal or hidden: ControlWindow (Tk root) drives the mainloop.
        window = ControlWindow(phone_url)
        if START_HIDDEN:
            window.root.withdraw()
            phone_gui = None   # no extra windows in hidden mode
        else:
            # Normal mode: PhoneGuiWindow syncs in background, invisible to capture.
            phone_gui = PhoneGuiWindow()
        MAIN_WINDOW = window
        MIN_WINDOW = phone_gui if phone_gui is not None else window
        if START_HIDDEN:
            STATE.update(gui_minimized=True)

        threading.Thread(target=load_models, args=(window,), daemon=True).start()
        if CONTROLLER.engine == "offline":
            threading.Thread(target=warm_up_llm, daemon=True).start()

        try:
            import keyboard
            keyboard.add_hotkey(HOTKEY_TOGGLE, CONTROLLER.toggle)
            keyboard.add_hotkey(HOTKEY_QUIT,
                                lambda: window.root.after(0, window.root.destroy))
            keyboard.add_hotkey(HOTKEY_SHOW,
                                lambda: window.root.after(0,
                                                          window._toggle_visible))
            log.info("hotkeys ready: %s / %s / %s", HOTKEY_TOGGLE,
                     HOTKEY_QUIT, HOTKEY_SHOW)
        except Exception:  # noqa: BLE001
            log.exception("keyboard hotkeys unavailable")

        KEYS.install()

        if MOUSE_CONTROL_DEFAULT:
            if CONTROLLER.set_mouse_control(True):
                log.info("mouse control auto-enabled from config")
            else:
                log.warning("mouse_control set but 'mouse' package missing")

        window.run()

    log.info("shutting down")
    LIVE.stop()
    KEYS.cleanup()
    MOUSE.disable()
    if CONTROLLER.recorder is not None:
        try:
            CONTROLLER.recorder.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    main()
