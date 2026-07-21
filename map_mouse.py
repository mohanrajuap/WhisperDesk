"""
map_mouse.py - assign mouse buttons for Voice Answer's mute / unmute.

Run in a terminal:   python map_mouse.py

Press the button you want for MUTE, then the button for UNMUTE. It updates
config.json (mouse_mute_button / mouse_unmute_button) and turns mouse_control
on, without touching your other settings (your API key is preserved).
Restart Voice Answer afterwards. Press Ctrl+C to cancel.
"""

import os
import sys
import json
import time
import threading

try:
    import mouse
except ImportError:
    print("The 'mouse' package is required. Install it first:\n"
          "    pip install mouse")
    sys.exit(1)

BASE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(BASE, "config.json")


def read_button(prompt):
    """Block until one mouse button is pressed; return its name."""
    print(prompt, flush=True)
    got = {}
    done = threading.Event()

    def on_evt(e):
        if isinstance(e, mouse.ButtonEvent) and e.event_type == mouse.DOWN:
            got["btn"] = e.button
            done.set()

    mouse.hook(on_evt)
    try:
        done.wait()
    finally:
        mouse.unhook(on_evt)
    time.sleep(0.5)  # swallow the release so it isn't re-captured next step
    print("   captured:", got["btn"], "\n", flush=True)
    return got["btn"]


def main():
    print("=== Map mouse buttons for Voice Answer ===")
    print("Button names you may see: left, right, middle, x (side-back), "
          "x2 (side-forward).")
    print("Tip: pick the two SIDE buttons so normal left/right clicks keep "
          "working.\n")

    mute = read_button(">> Press the button you want for MUTE ...")
    unmute = read_button(">> Now press the button for UNMUTE ...")

    if mute == unmute:
        print(f"Both presses were the same button ('{mute}'). Run again and "
              f"choose two different buttons.")
        return

    cfg = {}
    if os.path.exists(CFG):
        with open(CFG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    cfg["mouse_mute_button"] = mute
    cfg["mouse_unmute_button"] = unmute
    cfg["mouse_control"] = True
    with open(CFG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)

    print("Saved to config.json:")
    print(f"   mouse_mute_button   = {mute}")
    print(f"   mouse_unmute_button = {unmute}")
    print("   mouse_control       = true")
    print("\nDone. Restart Voice Answer (or click Restart in the app) to use "
          "it.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled - no changes made.")
