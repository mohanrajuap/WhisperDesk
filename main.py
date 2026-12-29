"""Single entry point for Voice Answer (clean modular rewrite).

Starts:
  1. WinEvent capture-exclusion hook (hides any native popup windows)
  2. LAN phone web server (writes PHONE_URL.txt)
  3. Redesigned, resizable, screen-share-invisible PC window
  4. Background model loader (AudioRecorder + Whisper + STTFacade)
  5. Global hotkeys + hold-keys (+ optional mouse hook)
"""

import threading
import tkinter as tk
from tkinter import messagebox

import audio
import capture_guard
import config
import controller as ctrl_mod
import hooks
import llm
import stt
import ui
import web_server
from config import log
from state import STATE


def wire_modules():
    """Connect shared singletons across modules (no circular imports)."""
    ctrl = ctrl_mod.CONTROLLER
    ctrl_mod.LIVE = audio.LIVE
    ctrl_mod.MOUSE = hooks.MOUSE
    audio.CONTROLLER = ctrl
    hooks.CONTROLLER = ctrl
    web_server.CONTROLLER = ctrl
    ui.CONTROLLER = ctrl
    ui.KEYS = hooks.KEYS
    ui.ASK_WINDOW_CB = lambda win: setattr(hooks, "ASK_WINDOW", win)


def load_models(window):
    """Startup worker: initialize WASAPI loopback recorder and STT layer."""
    ctrl = ctrl_mod.CONTROLLER
    try:
        ctrl.recorder = audio.AudioRecorder()
        log.info("audio device: %s", ctrl.recorder.device_name)
    except Exception as exc:  # noqa: BLE001
        log.exception("audio init failed")
        STATE.update(answer=f"Audio init failed: {exc}")
    try:
        tr = stt.Transcriber()
        ctrl.transcriber = tr
        tr.warmup()
        stt.STT = stt.STTFacade(tr)
        chosen = ctrl.stt_provider or STATE.stt_provider
        if chosen not in stt.STT.available():
            chosen = "local"
        stt.STT.provider_name = chosen
        ctrl.stt_provider = chosen
        STATE.update(
            whisper_active=tr.device,
            stt_provider=chosen,
        )
        log.info(
            "STT ready (local=%s/%s, active=%s)",
            config.WHISPER_MODEL_SIZE,
            tr.device,
            stt.STT.provider_name,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("STT init failed")
        STATE.update(answer=f"Speech model failed to load: {exc}")
    window.enable()


def main():
    log.info("starting Voice Answer (config=%s)", config.CONFIG_PATH)
    wire_modules()
    capture_guard.install_win_event_affinity_hook()

    try:
        phone_url = web_server.start_web_server()
    except Exception as exc:  # noqa: BLE001
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("Voice Answer", str(exc))
            root.destroy()
        except Exception:  # noqa: BLE001
            pass
        return

    window = ui.VoiceAnswerWindow(phone_url=phone_url)
    web_server.MAIN_WINDOW = window
    web_server.MIN_WINDOW = window

    threading.Thread(target=load_models, args=(window,), daemon=True).start()
    if ctrl_mod.CONTROLLER.engine == "offline":
        threading.Thread(target=llm.warm_up_llm, daemon=True).start()

    try:
        import keyboard

        keyboard.add_hotkey(config.HOTKEY_TOGGLE, ctrl_mod.CONTROLLER.toggle)
        keyboard.add_hotkey(
            config.HOTKEY_QUIT, lambda: window.root.after(0, window.quit)
        )
        keyboard.add_hotkey(
            config.HOTKEY_SHOW,
            lambda: window.root.after(0, window.toggle_minimize),
        )
        min_key = (config.HOTKEY_MINIMIZE or "").strip()
        if min_key:
            toggle_cb = lambda: window.root.after(0, window.toggle_minimize)
            if min_key.lower() in ("num -", "numpad -", "num_minus"):
                # Hook ONLY numpad subtract (scan code 74), ignoring top-row '-'
                # (scan code 12), with press-only debounce so holding won't flicker.
                _num_down = {"v": False}

                def _on_num_minus(ev):
                    if ev.event_type == "down":
                        if not _num_down["v"]:
                            _num_down["v"] = True
                            toggle_cb()
                    elif ev.event_type == "up":
                        _num_down["v"] = False

                keyboard.hook_key(74, _on_num_minus, suppress=False)
            else:
                keyboard.add_hotkey(min_key, toggle_cb)
        log.info(
            "hotkeys ready: %s / %s / %s / min=%s",
            config.HOTKEY_TOGGLE,
            config.HOTKEY_QUIT,
            config.HOTKEY_SHOW,
            min_key or "off",
        )
    except Exception:  # noqa: BLE001
        log.exception("keyboard hotkeys unavailable")

    hooks.KEYS.install()
    if config.MOUSE_CONTROL_DEFAULT:
        if ctrl_mod.CONTROLLER.set_mouse_control(True):
            log.info("mouse control auto-enabled from config")
        else:
            log.warning("mouse_control enabled but 'mouse' package missing")

    window.run()

    log.info("shutting down")
    audio.LIVE.stop()
    hooks.KEYS.cleanup()
    hooks.MOUSE.disable()
    if ctrl_mod.CONTROLLER.recorder is not None:
        try:
            ctrl_mod.CONTROLLER.recorder.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    main()
