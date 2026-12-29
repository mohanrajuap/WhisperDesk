"""Global input hooks: hold-key voice/text capture (KeyControl) and
low-level Windows mouse mute/screenshot hook (MouseControl)."""

import ctypes
import sys
import threading
import time
from ctypes import wintypes

import config
from config import log
from state import STATE

# Wired at startup before installing hooks.
CONTROLLER = None
ASK_WINDOW = None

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
        self._enter_count = 0      # consecutive Enters (config.ENTERS_TO_SEND -> send)
        self._last_voice_release = float("-inf")  # for the double-tap gesture
        # Double-tap Left Shift (below Caps Lock) -> Screenshot OCR.
        self._ocr_hook = None
        self._ocr_down = False
        self._ocr_press_t = 0.0
        self._ocr_last_tap = float("-inf")
        self._ocr_dirty = False
        self._ocr_sc = None

    def install(self):
        """Register the global hold-key hooks: press+release on the voice key
        (Right Ctrl) and the text key (Caps Lock). Needs the `keyboard` lib."""
        try:
            import keyboard
        except ImportError:
            log.error("keyboard package missing; hold-keys disabled")
            return
        self.kb = keyboard
        keyboard.on_press_key(config.VOICE_KEY, self._voice_press)
        keyboard.on_release_key(config.VOICE_KEY, self._voice_release)
        keyboard.on_press_key(config.TEXT_KEY, self._text_press)
        keyboard.on_release_key(config.TEXT_KEY, self._text_release)
        log.info("hold keys ready: voice=%s text=%s (%.1fs)",
                 config.VOICE_KEY, config.TEXT_KEY, config.HOLD_SECONDS)
        # Double-tap Left Shift (below Caps Lock) -> Screenshot OCR.
        ocr_key = (config.HOTKEY_OCR_DOUBLE_TAP or "").strip().lower()
        if ocr_key:
            try:
                scs = keyboard.key_to_scan_codes(ocr_key)
                self._ocr_sc = scs[0] if scs else 42
                self._ocr_hook = keyboard.hook(self._on_ocr_key_event, suppress=False)
                log.info("OCR double-tap ready: %s (scan=%s, window=%.2fs)",
                         ocr_key, self._ocr_sc, config.OCR_DOUBLE_TAP_S)
            except Exception:  # noqa: BLE001
                log.exception("could not register OCR double-tap key '%s'", ocr_key)

    # ---- double-tap Left Shift -> Screenshot OCR ----
    def _on_ocr_key_event(self, ev):
        """Trigger Screenshot OCR on two clean quick taps of Left Shift
        (scan code 42, right below Caps Lock). Ignores Right Shift, held-down
        repeats, and any Shift+key combinations so normal typing never misfires."""
        if ev.scan_code == self._ocr_sc:
            now = time.monotonic()
            if ev.event_type == "down":
                if self._ocr_down:
                    return   # ignore OS key-repeat while held
                self._ocr_down = True
                self._ocr_press_t = now
                self._ocr_dirty = False
            elif ev.event_type == "up":
                was_down = self._ocr_down
                held = now - self._ocr_press_t
                dirty = self._ocr_dirty
                self._ocr_down = False
                if not was_down or dirty or held > 0.35:
                    # Held too long or used as Shift+Key -> not a tap.
                    self._ocr_last_tap = float("-inf")
                    return
                if (now - self._ocr_last_tap) <= config.OCR_DOUBLE_TAP_S:
                    self._ocr_last_tap = float("-inf")
                    if (CONTROLLER is not None
                            and CONTROLLER.ready
                            and not CONTROLLER.busy):
                        log.info("double-tap Left Shift -> screenshot OCR")
                        threading.Thread(
                            target=CONTROLLER.answer_screenshot, daemon=True
                        ).start()
                else:
                    self._ocr_last_tap = now
        elif ev.event_type == "down":
            # Any other key pressed cancels an in-progress tap/double-tap.
            self._ocr_dirty = True
            self._ocr_last_tap = float("-inf")

    # ---- voice hold ----
    def _voice_press(self, e):
        """Voice key pressed: a HOLD (past config.HOLD_SECONDS) starts recording; a
        quick double-tap (two presses within config.VOICE_DOUBLE_TAP_S) focuses the
        ask/text bar instead - a keyboard way to type when clicking the bar
        is awkward. A single tap does nothing. Ignored while not idle."""
        if self._voice_down or CONTROLLER.mode != "idle":
            return
        now = time.monotonic()
        is_double = (now - self._last_voice_release) < config.VOICE_DOUBLE_TAP_S
        self._last_voice_release = float("-inf")   # consume this tap
        self._voice_down = True
        if is_double:
            self._voice_timer = None   # don't arm the hold -> no recording
            self._focus_ask_bar()
        else:
            self._voice_timer = threading.Timer(config.HOLD_SECONDS, self._voice_fired)
            self._voice_timer.daemon = True
            self._voice_timer.start()

    def _voice_fired(self):
        """The voice key was held past config.HOLD_SECONDS -> begin recording."""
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
        self._text_timer = threading.Timer(config.HOLD_SECONDS, self._text_fired)
        self._text_timer.daemon = True
        self._text_timer.start()

    def _text_fired(self):
        """The text key was held past config.HOLD_SECONDS -> enter text-capture mode."""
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
                     f"Enter x{config.ENTERS_TO_SEND} to send.  (Esc cancels)")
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
            if self._enter_count >= config.ENTERS_TO_SEND:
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
        """Remove the text-capture and OCR double-tap hooks on shutdown/restart."""
        if self._text_hook is not None and self.kb is not None:
            try:
                self.kb.unhook(self._text_hook)
            except Exception:  # noqa: BLE001
                pass
        if self._ocr_hook is not None and self.kb is not None:
            try:
                self.kb.unhook(self._ocr_hook)
            except Exception:  # noqa: BLE001
                pass
            self._ocr_hook = None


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
        self._double_ms = config.MOUSE_DOUBLE_MS / 1000.0
        # long-press (hold the mute button) -> Screenshot -> Ask
        self._long_timer = None
        self._long_fired = False
        self._long_ms = config.MOUSE_LONGPRESS_MS / 1000.0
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
        if config.MOUSE_SINGLE_BUTTON:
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
                 config.MOUSE_MUTE_BTN, config.MOUSE_UNMUTE_BTN)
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
            # In Smart Auto-Detect mode with the separate Nav toggle ON, map
            # mouse prev/next buttons to browse background-answered Q&As.
            # Leaves all other modes (idle/voice/text/live) 100% untouched.
            if (CONTROLLER is not None
                    and CONTROLLER.mode == "auto"
                    and bool(STATE.auto_nav)):
                if name and name == config.MOUSE_PREV_BTN:
                    if is_down:
                        threading.Thread(
                            target=CONTROLLER.nav_prev, daemon=True
                        ).start()
                    return 1
                if name and name == config.MOUSE_NEXT_BTN:
                    if is_down:
                        threading.Thread(
                            target=CONTROLLER.nav_next, daemon=True
                        ).start()
                    return 1
            # If mouse_control itself is OFF (hook only kept alive for Auto
            # Nav), pass every button through untouched to normal apps.
            if CONTROLLER is not None and not CONTROLLER.mouse_control:
                return self._u32.CallNextHookEx(0, nCode, wParam, lParam)
            # Mute button: short press = mute (or single/double-click action),
            # hold = Screenshot -> Ask. Acting on release lets us tell them
            # apart; the long-press timer fires while still held.
            if name and name == config.MOUSE_MUTE_BTN:
                try:
                    self._mute_press() if is_down else self._mute_release()
                except Exception:  # noqa: BLE001
                    pass
                return 1  # block the button's normal action
            if (not config.MOUSE_SINGLE_BUTTON and name
                    and name == config.MOUSE_UNMUTE_BTN):
                if is_down:
                    try:
                        CONTROLLER.set_muted(False)
                    except Exception:  # noqa: BLE001
                        pass
                return 1  # block the button's normal action (down and up)
        return self._u32.CallNextHookEx(0, nCode, wParam, lParam)


MOUSE = MouseControl()


