r"""Configuration loader for Voice Answer.

Loads config.json from this app's directory (copied from D:\voiceapp with all
settings and API keys). Falls back to D:\voiceapp\config.json if local copy
is missing.
"""

import glob
import json
import logging
import os
import re
import site
import sys
import tempfile
from logging.handlers import RotatingFileHandler

try:
    import mss as _mss
except ImportError:
    _mss = None


def app_dir():
    """Directory for runtime files (log, history.json, PHONE_URL.txt)."""
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = app_dir()
SOURCE_APP_DIR = r"D:\voiceapp"


def _is_writable_dir(path):
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, f".va_probe_{os.getpid()}")
        with open(probe, "w", encoding="ascii") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def data_dir():
    """Runtime data directory. VA_DATA_DIR (set by the stealth launcher) moves
    logs, history, window state, PHONE_URL and config out of the app folder.
    Falls back to BASE_DIR if the override cannot be created/written.
    When unset, behavior is unchanged (BASE_DIR)."""
    override = os.environ.get("VA_DATA_DIR", "").strip()
    if override and _is_writable_dir(override):
        return override
    return BASE_DIR


DATA_DIR = data_dir()

LOG_NAME = os.environ.get("VA_LOG_NAME", "").strip() or "voice_answer.log"
HISTORY_FILE = os.path.join(
    DATA_DIR, os.environ.get("VA_HISTORY_NAME", "").strip() or "history.json"
)
WINDOW_STATE_FILE = os.path.join(
    DATA_DIR, os.environ.get("VA_WINDOW_STATE_NAME", "").strip() or "window_state.json"
)
PHONE_URL_FILE = os.path.join(
    DATA_DIR, os.environ.get("VA_PHONE_URL_NAME", "").strip() or "PHONE_URL.txt"
)
WINDOW_TITLE = os.environ.get("VA_WINDOW_TITLE", "Voice Answer")
WINDOW_CLASS = os.environ.get("VA_WINDOW_CLASS", "Tk")
WEB_RANDOM_PORT = os.environ.get("VA_RANDOM_PORT", "").strip().lower() in (
    "1", "true", "yes", "on"
)
LOG_DISABLE = os.environ.get("VA_LOG_DISABLE", "").strip().lower() in (
    "1", "true", "yes", "on"
)

# Configure rotating log once in DATA_DIR (never crash import if unwritable).
_log_path = os.path.join(DATA_DIR, LOG_NAME)
log = logging.getLogger("voice_answer")
if not log.handlers:
    _handler = None
    if LOG_DISABLE:
        _handler = logging.NullHandler()
    else:
        try:
            _handler = RotatingFileHandler(
                _log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
            )
        except OSError:
            try:
                _fallback_log = os.path.join(tempfile.gettempdir(), LOG_NAME)
                _handler = RotatingFileHandler(
                    _fallback_log, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
                )
            except OSError:
                _handler = logging.NullHandler()
    _handler.setFormatter(
        logging.Formatter("%(asctime)s  %(levelname)s  %(message)s")
    )
    logging.basicConfig(level=logging.INFO, handlers=[_handler])
log.setLevel(logging.INFO)


def resolve_config_path():
    r"""Return config.json path: env override -> VA_DATA_DIR -> local -> parent (when run from dist\) -> D:\voiceapp."""
    env_path = os.environ.get("VA_CONFIG_PATH")
    if env_path and os.path.exists(env_path):
        return env_path
    for candidate in (
        os.path.join(DATA_DIR, "config.json"),
        os.path.join(BASE_DIR, "config.json"),
        os.path.join(os.path.dirname(BASE_DIR), "config.json"),
        os.path.join(SOURCE_APP_DIR, "config.json"),
    ):
        if os.path.exists(candidate):
            return candidate
    return os.path.join(BASE_DIR, "config.json")


def resolve_vad_model_path():
    r"""Locate silero_vad.onnx from local folder, PyInstaller bundle, or D:\voiceapp."""
    candidates = [
        os.path.join(BASE_DIR, "silero_vad.onnx"),
        os.path.join(getattr(sys, "_MEIPASS", ""), "silero_vad.onnx"),
        os.path.join(SOURCE_APP_DIR, "silero_vad.onnx"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return os.path.join(BASE_DIR, "silero_vad.onnx")


def register_cuda_dlls():
    """Add pip-installed NVIDIA CUDA DLL directories to Windows DLL search path."""
    try:
        roots = list(site.getsitepackages())
        try:
            roots.append(site.getusersitepackages())
        except Exception:  # noqa: BLE001
            pass
        bindirs = []
        for root in roots:
            bindirs += glob.glob(os.path.join(root, "nvidia", "*", "bin"))
        if bindirs:
            os.environ["PATH"] = (
                os.pathsep.join(bindirs)
                + os.pathsep
                + os.environ.get("PATH", "")
            )
            for d in bindirs:
                try:
                    os.add_dll_directory(d)
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass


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
    "hotkey_minimize": "num -",
    "hotkey_ocr_double_tap": "left shift",
    "ocr_double_tap_s": 0.45,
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
        "Crisp Interview": "Answer as briefly and precisely as possible. "
                           "If the answer involves a SQL query, command, or code, "
                           "output the fenced ```code block``` FIRST on line 1, "
                           "then at most 1 short sentence below (never before). "
                           "Otherwise state the direct answer in 1-2 short "
                           "sentences and stop. No preamble, no restating the "
                           "question, no extra points.",
        "Normal Interview": "Answer concisely, as if speaking aloud in a job "
                            "interview. If the answer involves a SQL query, "
                            "command, or code, output the fenced ```code block``` "
                            "FIRST on line 1, and put the brief explanation (1-2 "
                            "sentences + at most 2-3 short points) BELOW it, never "
                            "before. Otherwise give the direct answer first in 1-2 "
                            "sentences, then at most 2-3 short points.",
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
    # Smart Auto-Detect (separate toggle button): hysteresis VAD + pre-roll +
    # filler-pause grace + leading/trailing "hmm"/"aah"/"um" filler stripping.
    "auto_start_ms": 180,         # sustained voiced speech to confirm start
    "auto_preroll_ms": 400,       # pre-roll kept before start trigger
    "auto_vad_start": 0.55,       # Silero prob threshold to start speech
    "auto_vad_end": 0.38,         # lower threshold to stay in speech (hysteresis)
    "auto_end_silence_ms": 1350,  # trailing pause confirming end of question
    "auto_short_grace_ms": 2200,  # extra pause grace for short "hmm..." starts
    "auto_min_voiced_ms": 350,    # min voiced speech required to run STT
    "auto_max_ms": 25000,         # max utterance length (prevents mid-Q cutoffs)
    "auto_strip_fillers": True,   # strip/drop "hmm", "aah", "um", "uh" fillers
    # Auto-mode Prev/Next navigation + background answering (separate toggle button).
    "auto_nav_enabled": False,    # keep displayed Q&A pinned while Auto answers in background
    "mouse_prev_button": "x",     # mouse button -> previous Q&A (only in Auto mode + Nav ON)
    "mouse_next_button": "x2",    # mouse button -> next Q&A (only in Auto mode + Nav ON)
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


CONFIG_PATH = resolve_config_path()


def load_config():
    """Load config.json overlaid onto DEFAULT_CONFIG (read-only)."""
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                user = json.load(f)
            for k in DEFAULT_CONFIG:
                if k in user:
                    cfg[k] = user[k]
            unknown = [k for k in user if k not in DEFAULT_CONFIG]
            if unknown:
                log.warning(
                    "config.json has unknown keys (ignored - typo?): %s",
                    ", ".join(unknown),
                )
            log.info("loaded config from %s", CONFIG_PATH)
        except Exception:  # noqa: BLE001
            log.exception("bad config.json at %s; using defaults", CONFIG_PATH)
    else:
        log.warning("config.json not found at %s; using built-in defaults", CONFIG_PATH)
    return cfg


CFG = load_config()

WHISPER_MODEL_SIZE = os.environ.get("VA_WHISPER_MODEL", CFG["whisper_model"])
WHISPER_DEVICE = (
    os.environ.get("VA_WHISPER_DEVICE") or CFG.get("whisper_device", "auto")
).lower()
WHISPER_DEVICE_MODES = ["auto", "cuda", "cpu"]
if WHISPER_DEVICE not in WHISPER_DEVICE_MODES:
    WHISPER_DEVICE = "auto"
WHISPER_COMPUTE_CUDA = CFG.get("whisper_compute_cuda", "float16")
WHISPER_COMPUTE_CPU = CFG.get("whisper_compute_cpu", "int8")
OLLAMA_URL = os.environ.get("VA_OLLAMA_URL", CFG["ollama_url"])
OLLAMA_MODEL = os.environ.get("VA_OLLAMA_MODEL", CFG["ollama_model"])

SYSTEM_PROMPT = (
    "You are an expert technical assistant. "
    "CRITICAL ORDER RULE: Whenever the answer includes a SQL query, shell/CLI "
    "command, or code snippet, ALWAYS output the fenced ```code block``` FIRST "
    "on line 1 — NEVER put any sentence, intro, or explanation before the code "
    "block. Put any brief explanation (1-2 short sentences) BELOW the code "
    "block. "
    "Lead with the answer - no preamble, and never restate the question. Write "
    "explanations in plain prose (no markdown headings or ** bold **). When you "
    "show a command, code, or SQL, put it in a fenced ```code block``` on its "
    "own lines. "
    "When writing code, lead with a clear, fundamental solution that shows the "
    "underlying logic - a simple loop or direct approach - rather than clever "
    "one-liners or unnecessary library/framework machinery. If a more concise "
    "idiomatic shortcut exists (e.g. a stream/LINQ/comprehension one-liner), "
    "you may mention it in a single line after, but do not lead with it unless "
    "the user asks. Keep answers compact: the user reads them live while "
    "speaking. Default to one short code block first (about 10 lines), then 1-3 short sentences below. Do not add alternatives, extra examples, "
    "walkthroughs, or commentary unless the user explicitly asks. For SQL "
    "questions give only the single simplest correct query - plain "
    "SELECT/JOIN/WHERE/GROUP BY when it works, no comments, and no CTEs or "
    "window functions unless strictly required - with no explanation unless "
    "asked. "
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

ROLES = {
    r: [t for t in tl if t in TOPICS]
    for r, tl in (CFG.get("roles") or {}).items()
    if tl
}
ROLE_NAMES = list(ROLES.keys())
if not ROLE_NAMES:
    ROLES = {"All": TOPIC_NAMES}
    ROLE_NAMES = ["All"]
DEFAULT_ROLE = CFG.get("default_role") or ROLE_NAMES[0]
if DEFAULT_ROLE not in ROLES:
    DEFAULT_ROLE = ROLE_NAMES[0]
if DEFAULT_TOPIC not in ROLES.get(DEFAULT_ROLE, []):
    DEFAULT_TOPIC = (
        ROLES[DEFAULT_ROLE][0] if ROLES.get(DEFAULT_ROLE) else DEFAULT_TOPIC
    )

ANSWER_MODES = CFG.get("answer_modes", {"General": ""})
ANSWER_MODE_NAMES = list(ANSWER_MODES.keys())
DEFAULT_ANSWER_MODE = CFG.get("default_answer_mode") or ANSWER_MODE_NAMES[0]
if DEFAULT_ANSWER_MODE not in ANSWER_MODES:
    DEFAULT_ANSWER_MODE = ANSWER_MODE_NAMES[0]
ANSWER_MODE_TOKENS = {
    k: int(v)
    for k, v in (CFG.get("answer_mode_tokens", {}) or {}).items()
    if str(v).lstrip("-").isdigit() and int(v) > 0
}

ENGINE_NAMES = ["offline", "online"]
DEFAULT_ENGINE = CFG.get("engine", "offline")
if DEFAULT_ENGINE not in ENGINE_NAMES:
    DEFAULT_ENGINE = "offline"

ONLINE_PROVIDERS = dict(CFG.get("online_providers") or {})
if not ONLINE_PROVIDERS:
    ONLINE_PROVIDERS = {
        "Online": {
            "api_url": CFG.get("online_api_url", ""),
            "api_key": CFG.get("online_api_key", ""),
            "model": CFG.get("online_model", ""),
        }
    }
PROVIDER_NAMES = list(ONLINE_PROVIDERS.keys())
ONLINE_PROVIDER = CFG.get("online_provider") or PROVIDER_NAMES[0]
if ONLINE_PROVIDER not in ONLINE_PROVIDERS:
    ONLINE_PROVIDER = PROVIDER_NAMES[0]

ONLINE_API_URL = ONLINE_API_KEY = ONLINE_MODEL = ""
ONLINE_TEMPERATURE = None


def apply_provider(name):
    """Switch active online provider globals in this module."""
    global ONLINE_PROVIDER, ONLINE_API_URL, ONLINE_API_KEY, ONLINE_MODEL
    global ONLINE_TEMPERATURE
    if name not in ONLINE_PROVIDERS:
        name = ONLINE_PROVIDER
    p = ONLINE_PROVIDERS.get(name, {})
    ONLINE_PROVIDER = name
    ONLINE_API_URL = os.environ.get("VA_ONLINE_URL", p.get("api_url", ""))
    ONLINE_API_KEY = os.environ.get("VA_ONLINE_KEY", p.get("api_key", ""))
    ONLINE_MODEL = os.environ.get("VA_ONLINE_MODEL", p.get("model", ""))
    t = p.get("temperature")
    ONLINE_TEMPERATURE = float(t) if isinstance(t, (int, float)) else None
    return name


apply_provider(ONLINE_PROVIDER)

RACE_SENTINEL = "Fastest (race)"
RACE_PROVIDERS = [
    n for n in (CFG.get("race_providers") or []) if n in ONLINE_PROVIDERS
]
PROVIDER_CHOICES = list(PROVIDER_NAMES)
if len(RACE_PROVIDERS) >= 2:
    PROVIDER_CHOICES.append(RACE_SENTINEL)

LIVE_THRESHOLD = int(CFG.get("live_threshold", 500))
LIVE_SILENCE_MS = int(CFG.get("live_silence_ms", 1000))
LIVE_MIN_MS = int(CFG.get("live_min_ms", 500))
LIVE_MAX_MS = int(CFG.get("live_max_ms", 7000))
LIVE_MUTE_TO_SEND = bool(CFG.get("live_mute_to_send", False))
LIVE_MUTE_MAX_MS = int(CFG.get("live_mute_max_ms", 120000))
LIVE_VAD = bool(CFG.get("live_vad", True))
LIVE_VAD_THRESHOLD = float(CFG.get("live_vad_threshold", 0.5))
AUTO_START_MS = max(40, int(CFG.get("auto_start_ms", 180)))
AUTO_PREROLL_MS = max(100, int(CFG.get("auto_preroll_ms", 400)))
AUTO_VAD_START = float(CFG.get("auto_vad_start", 0.55))
AUTO_VAD_END = float(CFG.get("auto_vad_end", 0.38))
AUTO_END_SILENCE_MS = max(400, int(CFG.get("auto_end_silence_ms", 1350)))
AUTO_SHORT_GRACE_MS = max(AUTO_END_SILENCE_MS, int(CFG.get("auto_short_grace_ms", 2200)))
AUTO_MIN_VOICED_MS = max(150, int(CFG.get("auto_min_voiced_ms", 350)))
AUTO_MAX_MS = max(5000, int(CFG.get("auto_max_ms", 25000)))
AUTO_STRIP_FILLERS = bool(CFG.get("auto_strip_fillers", True))
AUTO_NAV_DEFAULT = bool(CFG.get("auto_nav_enabled", False))
MOUSE_PREV_BTN = str(CFG.get("mouse_prev_button", "x")).lower()
MOUSE_NEXT_BTN = str(CFG.get("mouse_next_button", "x2")).lower()
VAD_MODEL_PATH = resolve_vad_model_path()

OLLAMA_KEEP_ALIVE = str(CFG.get("ollama_keep_alive", "30m"))
MAX_ANSWER_TOKENS = int(CFG.get("max_answer_tokens", 0) or 0)
LLM_TEMPERATURE = float(CFG.get("llm_temperature", 0.3))
LLM_STALL_SECS = float(CFG.get("llm_stall_secs", 30) or 30)
LLM_TOTAL_SECS = 300.0
LLM_CONNECT_SECS = 15.0
RACE_CONFIRM_SECS = 12.0
STALL_MARK = "stopped responding"

WHISPER_LANGUAGE = (CFG.get("whisper_language") or "").strip() or None
STT_ALWAYS_ENGLISH = bool(CFG.get("stt_always_english", True))
WHISPER_VOCAB = (CFG.get("whisper_vocab") or "").strip() or None
WHISPER_BEAM = max(1, int(CFG.get("whisper_beam_size", 5)))
LIVE_BEAM = max(1, int(CFG.get("live_beam_size", 1)))
TOPIC_VOCAB = CFG.get("topic_vocab") or {}
WHISPER_VAD = bool(CFG.get("whisper_vad", False))
AUDIO_NORMALIZE = bool(CFG.get("audio_normalize", True))
_CORRECTIONS = [
    (re.compile(r"\b" + re.escape(k) + r"\b", re.IGNORECASE), v)
    for k, v in sorted(
        (CFG.get("corrections") or {}).items(), key=lambda kv: -len(kv[0])
    )
]
CONTEXT_TURNS = max(0, int(CFG.get("context_turns", 3)))
HISTORY_MAX = max(0, int(CFG.get("history_max", 20)))
LOG_REQUESTS = bool(CFG.get("log_requests", False))
SCREENSHOT_MAX_CHARS = max(200, int(CFG.get("screenshot_max_chars", 4000)))
SCREENSHOT_MONITOR = int(CFG.get("screenshot_monitor", 1))

STT_PROVIDERS = dict(CFG.get("stt_providers") or {})
STT_PROVIDER_DEFAULT = (CFG.get("stt_provider") or "local").lower()


def stt_available_providers():
    """['local'] plus every configured cloud STT provider with an api_key."""
    names = ["local"]
    for name, p in (STT_PROVIDERS or {}).items():
        if not isinstance(p, dict):
            continue
        if str(p.get("api_key", "")).strip():
            names.append(name)
    return names


def _detect_monitor_count():
    if _mss is None:
        return 1
    try:
        with _mss.mss() as s:
            return max(1, len(s.monitors) - 1)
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
KILL_PASSCODE = str(CFG.get("kill_passcode", "1234") or "1234")

VOICE_KEY = os.environ.get("VA_VOICE_KEY", CFG["voice_key"])
TEXT_KEY = os.environ.get("VA_TEXT_KEY", CFG["text_key"])
HOLD_SECONDS = float(os.environ.get("VA_HOLD_SECONDS", CFG["hold_seconds"]))
ENTERS_TO_SEND = max(1, int(CFG["enters_to_send"]))
VOICE_DOUBLE_TAP_S = 0.5

HOTKEY_TOGGLE = os.environ.get("VA_HOTKEY", CFG["hotkey_toggle"])
HOTKEY_QUIT = os.environ.get("VA_HOTKEY_QUIT", CFG["hotkey_quit"])
HOTKEY_SHOW = os.environ.get("VA_HOTKEY_SHOW", CFG.get("hotkey_show", "ctrl+alt+w"))
HOTKEY_MINIMIZE = os.environ.get("VA_HOTKEY_MINIMIZE", CFG.get("hotkey_minimize", "num -"))
HOTKEY_OCR_DOUBLE_TAP = os.environ.get(
    "VA_HOTKEY_OCR_DOUBLE_TAP", CFG.get("hotkey_ocr_double_tap", "left shift")
)
OCR_DOUBLE_TAP_S = float(CFG.get("ocr_double_tap_s", 0.45))
WEB_PORT = int(os.environ.get("VA_WEB_PORT", CFG["web_port"]))
