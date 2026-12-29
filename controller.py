"""Central application Controller: settings, prompt composition, and every
action entry point (voice, live, text, screenshot, re-ask, elaborate, mute)."""

import os
import re
import requests
import threading
import time

import config
from config import log
import stt as _stt
from llm import ask_llm, to_english_letters, warm_up_llm
from ocr import grab_screen, ocr_image
from state import STATE, level_word, timing_phrase
from stt import STTError, Transcriber

# Wired at startup before mainloop runs.
LIVE = None
MOUSE = None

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
        self.role = config.DEFAULT_ROLE
        self.topic = config.DEFAULT_TOPIC
        self.answer_mode = config.DEFAULT_ANSWER_MODE
        self.engine = config.DEFAULT_ENGINE
        self.provider = config.ONLINE_PROVIDER   # active online provider
        self.stt_provider = STATE.stt_provider   # active STT provider
        self.whisper_device = config.WHISPER_DEVICE   # auto | cuda | cpu
        self.context = []  # last (question, answer) pairs for follow-ups
        self.muted = False
        self.mouse_control = config.MOUSE_CONTROL_DEFAULT
        self._nav_owns_hook = False
        self.screenshot_monitor = config.SCREENSHOT_MONITOR
        self.last_question = ""    # for re-asking with a different topic
        self.last_source = "voice"

    def set_engine(self, name):
        """Switch offline (local Ollama) vs online (cloud API). Switching to
        offline warms the Ollama model so the next answer has no load stall."""
        if name in config.ENGINE_NAMES:
            self.engine = name
            STATE.update(engine=name)
            log.info("engine set: %s", name)
            if name == "offline":
                threading.Thread(target=warm_up_llm, daemon=True).start()

    def set_provider(self, name):
        """Switch the active online provider (e.g. DeepSeek <-> Kimi), or select
        the '{Fastest}' race option which queries several at once. Reassigns the
        online client's url/key/model via config.apply_provider() for a real provider.
        No effect on the offline engine.""".replace("{Fastest}", config.RACE_SENTINEL)
        if name == config.RACE_SENTINEL and len(config.RACE_PROVIDERS) >= 2:
            self.provider = config.RACE_SENTINEL
            STATE.update(provider=self.provider)
            log.info("online provider set: race %s", config.RACE_PROVIDERS)
        elif name in config.ONLINE_PROVIDERS:
            self.provider = config.apply_provider(name)
            STATE.update(provider=self.provider)
            log.info("online provider set: %s (model=%s)",
                     self.provider, config.ONLINE_MODEL)

    def race_providers(self):
        """The list of providers to race for this answer, or None for the
        normal single-provider path. Only when the 'Fastest' option is picked."""
        return list(config.RACE_PROVIDERS) if self.provider == config.RACE_SENTINEL else None

    def answered_by(self, usage):
        """Which model produced the answer, for the 'who answered' label. In a
        race it's the winner (set in `usage['provider']`); otherwise the chosen
        online provider, or 'Offline' for the local model."""
        if self.engine != "online":
            return "Offline"
        who = (usage or {}).get("provider")   # race winner, if any
        if who:
            return who
        return self.provider if self.provider != config.RACE_SENTINEL else None

    def set_whisper_device(self, mode):
        """Switch where speech-to-text runs: 'cpu', 'cuda' (GPU), or 'auto' (GPU
        if available, else CPU). Rebuilds the Whisper model on the new device in
        a background thread (loading is slow) and swaps it in when ready; the
        old model keeps serving until then, so this never interrupts an answer.
        Falls back to CPU if the GPU can't load."""
        if mode not in config.WHISPER_DEVICE_MODES or not self.transcriber:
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
                _stt.STT.swap_transcriber(t)   # keep the local _stt.STT path in sync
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
        if want:
            ok = MOUSE.enable()
            self.mouse_control = MOUSE.enabled
            if self.mouse_control:
                self._nav_owns_hook = False
        else:
            self.mouse_control = False
            # Keep the hook alive only if Auto Nav is currently using it.
            if STATE.auto_nav:
                self._nav_owns_hook = True
            else:
                MOUSE.disable()
                self._nav_owns_hook = False
            ok = True
        STATE.update(mouse_control=self.mouse_control)
        return ok

    # ---- Auto-mode Prev/Next navigation + background hold ----
    def set_auto_nav(self, value):
        """Enable or disable Prev/Next navigation & background answer hold.
        Only affects Auto mode (leaves idle/voice/text/live untouched)."""
        want = bool(value)
        if want:
            hist = STATE.snapshot().get("history") or []
            idx = len(hist) - 1 if hist else -1
            STATE.update(auto_nav=True, nav_index=idx, nav_unread=0)
            if not MOUSE.enabled and MOUSE.available():
                if MOUSE.enable():
                    self._nav_owns_hook = True
            log.info("auto nav ON (mouse %s/%s, hook=%s)",
                     config.MOUSE_PREV_BTN, config.MOUSE_NEXT_BTN, MOUSE.enabled)
        else:
            STATE.update(auto_nav=False, nav_index=-1, nav_unread=0)
            if self._nav_owns_hook and not self.mouse_control:
                MOUSE.disable()
                self._nav_owns_hook = False
            log.info("auto nav OFF")

    def toggle_auto_nav(self):
        """Flip the Auto-mode Prev/Next + background-hold feature ON/OFF."""
        self.set_auto_nav(not bool(STATE.snapshot().get("auto_nav")))

    def _show_nav_index(self, idx):
        snap = STATE.snapshot()
        hist = snap.get("history") or []
        if not hist:
            return False
        idx = max(0, min(idx, len(hist) - 1))
        item = hist[idx]
        q = item.get("q", "")
        a = item.get("a", "")
        unread = max(0, (len(hist) - 1) - idx)
        self.last_question = q
        STATE.update(
            transcript=q,
            answer=a,
            elapsed=f"Q {idx + 1}/{len(hist)}",
            nav_index=idx,
            nav_unread=unread,
        )
        return True

    def nav_prev(self):
        """Show the previous Q&A in history (mouse Back or ◀ button)."""
        snap = STATE.snapshot()
        hist = snap.get("history") or []
        if not hist:
            return False
        cur = snap.get("nav_index", -1)
        if cur < 0:
            cur = len(hist) - 1
        return self._show_nav_index(max(0, cur - 1))

    def nav_next(self):
        """Show the next Q&A in history (mouse Forward or ▶ button)."""
        snap = STATE.snapshot()
        hist = snap.get("history") or []
        if not hist:
            return False
        cur = snap.get("nav_index", -1)
        if cur < 0:
            return self._show_nav_index(len(hist) - 1)
        return self._show_nav_index(min(len(hist) - 1, cur + 1))

    def recent_context(self):
        """The last few (question, answer) pairs to send as follow-up context
        (so 'explain that more' works). Length is `context_turns`."""
        return self.context[-config.CONTEXT_TURNS:] if config.CONTEXT_TURNS else []

    def remember(self, q, a):
        """Record a completed Q&A for follow-up context (capped to
        `context_turns`)."""
        if config.CONTEXT_TURNS and a:
            self.context.append((q, a))
            del self.context[:-config.CONTEXT_TURNS]

    def set_role(self, name):
        """Pick a role (Developer/Support/...). Filters the topic list to that
        role's topics; keeps the current topic if still valid, else picks the
        first."""
        if name in config.ROLES:
            self.role = name
            topics = config.ROLES[name]
            # Keep the current topic if it still belongs to this role,
            # otherwise fall back to the role's first topic.
            if self.topic not in topics and topics:
                self.topic = topics[0]
            STATE.update(role=name, topic=self.topic)
            log.info("role set: %s (topic=%s)", name, self.topic)

    def set_topic(self, name):
        """Set the topic whose context is prepended to the question (and whose
        terms bias Whisper)."""
        if name in config.TOPICS:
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
        if 0 <= n <= config.MONITOR_COUNT:      # 0 = all, 1..N = specific screen
            self.screenshot_monitor = n
            STATE.update(screenshot_monitor=n)
            log.info("screenshot monitor set: %s", n)

    def set_answer_mode(self, name):
        """Set the answer style (General / Crisp Interview / Normal Interview /
        Study) appended to the system prompt."""
        if name in config.ANSWER_MODES:
            self.answer_mode = name
            STATE.update(answer_mode=name)
            log.info("answer mode set: %s", name)

    def set_stt_provider(self, name):
        """Switch the speech-to-text engine: 'local' (the existing offline
        faster-whisper) or a configured cloud provider. The choice applies to
        voice mode and live mode alike; text typed at the keyboard is not
        affected. Requires the app to be started (STT built)."""
        if name not in config.stt_available_providers():
            STATE.update(answer=f"STT provider '{name}' is not available - "
                         "add its api_key under stt_providers in config.json "
                         "and restart.")
            return
        if _stt.STT is None:            # before load_models() finished
            self.stt_provider = name
            STATE.update(stt_provider=name)
            log.info("stt provider set (pre-startup): %s", name)
            return
        try:
            _stt.STT.set_provider(name)
            self.stt_provider = name
            STATE.update(stt_provider=name)
        except STTError as e:
            STATE.update(answer=f"Could not switch STT provider: {e}")

    def style(self):
        """The extra system-prompt text for the current answer mode ('' for
        General)."""
        return config.ANSWER_MODES.get(self.answer_mode, "")

    def mode_max_tokens(self):
        """The answer-length cap (tokens) for the current mode: a per-mode value
        if configured (e.g. Crisp Interview = short + fast), else the global
        MAX_ANSWER_TOKENS. None means 'use the global cap'."""
        return config.ANSWER_MODE_TOKENS.get(self.answer_mode)

    def vocab_hint(self):
        """Base Whisper vocab plus extra terms for the current topic, so
        domain words in that area transcribe more accurately."""
        extra = config.TOPIC_VOCAB.get(self.topic, "")
        base = config.WHISPER_VOCAB or ""
        if extra:
            return (base + ", " + extra) if base else extra
        return base or None

    def compose(self, text, source="voice"):
        """Build a clearly-labelled user message: topic context on its own
        line, and the question tagged with how it was captured so the LLM
        knows whether to expect recognition errors."""
        ctx = config.TOPICS.get(self.topic, "")
        if source == "text":
            label = "Question (typed, exact)"
        elif source == "screen":
            label = (
                "The text below was captured from a full-screen screenshot via "
                "OCR, so most of it is unrelated interface noise (browser tabs, "
                "bookmarks, URLs, clocks, weather, ads, notifications, stats, "
                "menu items, file names). Find ONLY the actual question(s), "
                "quiz item(s), coding problem, or task in it and IGNORE all "
                "surrounding UI text. Output strictly in this exact format:\n"
                "QUESTION: <the exact question(s) only, concise, no UI noise>\n"
                "ANSWER:\n"
                "<the direct answer(s) only - if code/SQL/command, put the "
                "fenced ```code block``` FIRST>\n"
                "If there is no clear question or task, output:\n"
                "QUESTION: (none found)\n"
                "ANSWER:\n"
                "No clear question found on screen.\n\nCaptured screen text")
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
            if not self.ready or self.busy or self.mode in ("text", "live", "auto"):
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
                    or self.mode in ("text", "live", "auto")):
                return
            if self.muted:
                STATE.update(answer="Muted: audio is not sent to the model. "
                             "Unmute to record.")
                return
            self._start_voice()

    def toggle_live(self):
        """Start or stop continuous live mode (switches off Auto if running)."""
        if self.mode == "live":
            LIVE.stop()
        elif self.mode == "auto":
            LIVE.stop()
            if self.ready and not self.busy:
                threading.Thread(target=lambda: LIVE.start(smart_auto=False),
                                 daemon=True).start()
        elif self.ready and self.mode == "idle" and not self.busy:
            LIVE.start(smart_auto=False)

    def toggle_auto_detect(self):
        """Start or stop Smart Auto-Detect mode (hysteresis VAD + pre-roll +
        hmm/aah filler handling). Switches off basic Live if running."""
        if self.mode == "auto":
            LIVE.stop()
        elif self.mode == "live":
            LIVE.stop()
            if self.ready and not self.busy:
                threading.Thread(target=lambda: LIVE.start(smart_auto=True),
                                 daemon=True).start()
        elif self.ready and self.mode == "idle" and not self.busy:
            LIVE.start(smart_auto=True)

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
            # _stt.STT facade: local faster-whisper (unchanged) or the selected
            # cloud provider. STTError keeps the recording for a retry.
            transcript = _stt.STT.text(wav, vocab=self.vocab_hint())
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
            if config.STT_ALWAYS_ENGLISH:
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
        """Begin a manual answer action, preserving live/auto mode if on.
        Returns True when live/auto mode is active (restore it afterwards)."""
        live = LIVE.active
        if live:
            self.mode = "auto" if getattr(LIVE, "smart_auto", False) else "live"
        else:
            self.mode = "idle"
        return live

    def _action_end(self, live):
        """Finish a manual action: release busy and restore live/auto state."""
        self.busy = False
        if live:
            m = "auto" if getattr(LIVE, "smart_auto", False) else "live"
            STATE.update(mode=m, status="idle")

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
            if len(text) > config.SCREENSHOT_MAX_CHARS:
                text = text[:config.SCREENSHOT_MAX_CHARS]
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
    @staticmethod
    def _split_screen_qa(raw_text):
        """Parse 'QUESTION: ...\\nANSWER:\\n...' emitted for screenshot OCR.
        Returns (question_or_None, answer_body)."""
        s = (raw_text or "").lstrip()
        if not s:
            return None, ""
        m = re.match(
            r"(?is)^QUESTION:\s*(.*?)(?:\r?\n\s*ANSWER:\s*(.*))?$",
            s,
        )
        if not m:
            # Handle partial opening prefix while streaming ("QUES...")
            if "QUESTION:".startswith(s.upper()):
                return None, ""
            return None, s
        q_txt = " ".join((m.group(1) or "").split()).strip()
        a_txt = (m.group(2) or "").lstrip()
        return (q_txt or None), a_txt

    @staticmethod
    def _ocr_fallback_preview(raw_ocr, max_chars=140):
        """Compact preview when OCR text has no parsed QUESTION: header."""
        lines = [" ".join(ln.split()) for ln in (raw_ocr or "").splitlines()]
        lines = [ln for ln in lines if len(ln) >= 6]
        # Prefer question lines first
        q_lines = [ln for ln in lines if "?" in ln or ln.lower().startswith("question ")]
        pick = " | ".join(q_lines[:2]) if q_lines else (" ".join(lines[:3]) if lines else "Screen capture")
        return (pick[:max_chars - 1].rstrip() + "…") if len(pick) > max_chars else pick

    def _answer(self, text, capture_label, source="voice", extra="",
                prep_secs=None, prep_label="heard"):
        """The shared answer step for every input: compose the prompt (topic +
        source label + optional extra instruction), stream the LLM answer into
        STATE, remember it for follow-ups + history, and show token usage.

        For `source == "screen"`, raw OCR stays internal (never dumped into the
        UI's Q header); only the exact extracted question and answer are shown
        and saved to history."""
        is_screen = (source == "screen")
        composed = self.compose(text, source)
        if extra:
            composed = composed + "\n\n" + extra
        display_q = (
            "(extracting question from screen...)" if is_screen else text
        )
        if not is_screen:
            self.last_question = text
        self.last_source = source
        STATE.update(capture=f"{capture_label}  |  {self.topic} / "
                     f"{self.answer_mode} / {self.engine}",
                     transcript=display_q, answer="Thinking...", elapsed="")
        usage = {}
        t0 = time.monotonic()

        def _on_delta(partial):
            if is_screen:
                qp, ap = self._split_screen_qa(partial)
                upd = {"answer": ap or "Thinking..."}
                if qp:
                    upd["transcript"] = qp
                STATE.update(**upd)
            else:
                STATE.update(answer=partial)

        answer = ask_llm(composed, style=self.style(), engine=self.engine,
                         history=self.recent_context(), usage=usage,
                         max_tokens=self.mode_max_tokens(),
                         race=self.race_providers(),
                         on_delta=_on_delta)

        final_q = text
        final_a = answer
        if is_screen:
            qp, ap = self._split_screen_qa(answer)
            if qp:
                final_q = qp
                final_a = ap or answer
            else:
                # Model returned plain text / error without markers: keep Q compact!
                final_q = self._ocr_fallback_preview(text)
                final_a = answer
        self.last_question = final_q
        self.last_source = "text" if is_screen else source

        elapsed = timing_phrase(prep_secs, prep_label,
                                time.monotonic() - t0)
        who = self.answered_by(usage)
        if who and elapsed:
            elapsed += f"  ·  by {who}"
        self.remember(final_q, final_a)
        STATE.add_history(final_q, final_a)
        cap = (f"{capture_label}  |  {self.topic} / {self.answer_mode} / "
               f"{self.engine}")
        if usage.get("total"):
            cap += f"  |  {usage['total']} tokens"
        if elapsed:
            cap += f"  |  {elapsed}"
        STATE.update(status="idle", transcript=final_q, answer=final_a,
                     capture=cap, elapsed=elapsed)
        log.info("answered ok (topic=%s mode=%s engine=%s by=%s tokens=%s "
                 "time=%s)", self.topic, self.answer_mode, self.engine, who,
                 usage.get("total"), elapsed)


CONTROLLER = Controller()


