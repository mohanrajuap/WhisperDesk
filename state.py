"""Shared thread-safe application state and timing/level helpers."""

import json
import os
import threading

import config
from config import log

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
        self.role = config.DEFAULT_ROLE
        self.topic = config.DEFAULT_TOPIC
        self.answer_mode = config.DEFAULT_ANSWER_MODE
        self.engine = config.DEFAULT_ENGINE
        self.provider = config.ONLINE_PROVIDER   # active online provider (DeepSeek/Kimi)
        self.whisper_device = config.WHISPER_DEVICE   # auto | cuda | cpu (selected mode)
        self.whisper_active = ""          # the device actually loaded (cuda/cpu)
        self.capture = ""
        self.transcript = ""
        self.answer = ""
        self.elapsed = ""        # response time of the last answer, e.g. "2.3s"
        self.history = self._load_history()  # persists across restarts
        self.muted = False        # when True, audio is not sent to the model
        self.mouse_control = config.MOUSE_CONTROL_DEFAULT
        self.screenshot_monitor = config.SCREENSHOT_MONITOR
        self.gui_minimized = False   # PC window hidden via phone Minimize button
        self.stt_provider = config.STT_PROVIDER_DEFAULT   # selected STT provider
        self.auto_detect = False     # True while Smart Auto-Detect is active
        self.auto_hearing = False    # True while speech is actively detected in Auto mode
        self.auto_nav = bool(config.AUTO_NAV_DEFAULT)  # Prev/Next + background-hold toggle
        self.nav_index = -1          # -1 = latest; 0..len(history)-1 = pinned item
        self.nav_unread = 0          # background answers waiting after nav_index

    _HIST_FILE = config.HISTORY_FILE

    def _load_history(self):
        """Load the persisted Q&A history from disk (capped to config.HISTORY_MAX),
        tolerating a missing/corrupt file by returning an empty list."""
        try:
            if os.path.exists(self._HIST_FILE):
                with open(self._HIST_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return [{"q": str(x.get("q", "")), "a": str(x.get("a", ""))}
                            for x in data if isinstance(x, dict)][-config.HISTORY_MAX:]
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
        if config.HISTORY_MAX <= 0 or not a:
            return
        with self._lock:
            self.history.append({"q": q, "a": a})
            overflow = max(0, len(self.history) - config.HISTORY_MAX)
            if overflow:
                del self.history[:overflow]
            if self.nav_index >= 0:
                self.nav_index = max(0, self.nav_index - overflow)
            self.version += 1
            self._save_history()

    def add_history_background(self, q, a):
        """Append a background Auto-Detect answer WITHOUT overwriting the
        currently displayed Q&A; increments nav_unread so the user knows a
        newer answer is ready via Next (▶ / mouse forward)."""
        if not a:
            return
        with self._lock:
            self.history.append({"q": q, "a": a})
            cap = max(1, config.HISTORY_MAX)
            overflow = max(0, len(self.history) - cap)
            if overflow:
                del self.history[:overflow]
            if self.nav_index < 0:
                # Pin to the item just before this new background answer.
                self.nav_index = max(0, len(self.history) - 2)
            else:
                self.nav_index = max(0, self.nav_index - overflow)
            self.nav_unread = max(0, (len(self.history) - 1) - self.nav_index)
            self.version += 1
            self._save_history()

    def clear_history(self):
        """Empty the history (phone 'Clear' button) and persist the change."""
        with self._lock:
            self.history = []
            self.nav_index = -1
            self.nav_unread = 0
            self.version += 1
            self._save_history()

    def snapshot(self):
        """An immutable copy of the whole state - what /state returns and what
        the PC window reads each refresh. Topics are already filtered by role."""
        with self._lock:
            return {
                "version": self.version, "mode": self.mode,
                "status": self.status, "role": self.role,
                "roles": config.ROLE_NAMES, "topic": self.topic,
                "topics": config.ROLES.get(self.role, config.TOPIC_NAMES),
                "answer_mode": self.answer_mode,
                "answer_modes": config.ANSWER_MODE_NAMES, "engine": self.engine,
                "engines": config.ENGINE_NAMES, "provider": self.provider,
                "providers": config.PROVIDER_CHOICES,
                "whisper_device": self.whisper_device,
                "whisper_devices": config.WHISPER_DEVICE_MODES,
                "whisper_active": self.whisper_active,
                "capture": self.capture,
                "transcript": self.transcript, "answer": self.answer,
                "elapsed": self.elapsed,
                "history": [dict(h) for h in self.history],
                "muted": self.muted, "mouse_control": self.mouse_control,
                "screenshot_monitor": self.screenshot_monitor,
                "gui_minimized": self.gui_minimized,
                "stt_provider": self.stt_provider,
                "stt_providers": config.stt_available_providers(),
                "auto_detect": self.auto_detect,
                "auto_hearing": self.auto_hearing,
                "auto_nav": self.auto_nav,
                "nav_index": self.nav_index,
                "nav_count": len(self.history),
                "nav_unread": self.nav_unread,
                "monitors": config.MONITOR_COUNT,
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

