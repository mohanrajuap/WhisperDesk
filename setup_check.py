"""Dependency checker, auto-installer, and verification runner for Voice Answer.

Called by Setup.bat. Safe to run on any fresh Windows machine with Python 3.10+.
Never prints API keys or secrets.
"""

import importlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# (import_name, pip_spec, description)
REQUIRED_PACKAGES = [
    ("pyaudiowpatch", "PyAudioWPatch>=0.2.12.7", "WASAPI loopback audio capture"),
    ("faster_whisper", "faster-whisper>=1.0.0", "Local Whisper speech-to-text"),
    ("requests", "requests>=2.31.0", "HTTP / streaming LLM & cloud STT"),
    ("urllib3", "urllib3>=1.26", "HTTP streaming error handling"),
    ("keyboard", "keyboard>=0.13.5", "Global hotkeys & hold-to-talk/type"),
    ("numpy", "numpy>=1.24", "Audio downmixing & VAD arrays"),
    ("onnxruntime", "onnxruntime>=1.16", "Silero VAD neural voice detection"),
    ("mss", "mss>=9.0.1", "Screenshot capture"),
]

OPTIONAL_PACKAGES = [
    ("rapidocr_onnxruntime", "rapidocr-onnxruntime>=1.3.0", "Offline Screenshot OCR (Python < 3.12)"),
    ("PIL", "Pillow>=10.0", "Tesseract OCR fallback helper"),
    ("PyInstaller", "pyinstaller>=6.0", "Build standalone exe via build.bat"),
]

APP_MODULES = [
    "config",
    "capture_guard",
    "state",
    "ocr",
    "llm",
    "stt",
    "audio",
    "controller",
    "hooks",
    "web_server",
    "ui",
    "main",
]


def can_import(module_name):
    try:
        importlib.import_module(module_name)
        return True
    except Exception:  # noqa: BLE001
        return False


def check_python():
    ver = sys.version_info
    ok = ver >= (3, 10)
    tag = "PASS" if ok else "FAIL"
    print(f"[{tag}] Python {ver.major}.{ver.minor}.{ver.micro} (requires 3.10+)")
    if not ok:
        print("       Please install Python 3.10+ from https://www.python.org/downloads/")
    return ok


def check_tkinter():
    if can_import("tkinter"):
        print("[PASS] tkinter GUI toolkit available")
        return True
    print("[FAIL] tkinter is missing (reinstall Python with 'tcl/tk and IDLE' enabled)")
    return False


def check_and_install_packages(do_install=False):
    print("\n--- Checking Required Packages ---")
    missing = []
    for mod, spec, desc in REQUIRED_PACKAGES:
        if can_import(mod):
            print(f"  [OK]      {spec:<26} ({desc})")
        else:
            print(f"  [MISSING] {spec:<26} ({desc})")
            missing.append((mod, spec))

    if missing and do_install:
        print("\n--- Installing Missing Required Packages ---")
        specs = [spec for _mod, spec in missing]
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", *specs]
        print("Running:", " ".join(cmd))
        rc = subprocess.call(cmd)
        if rc != 0:
            print(f"[FAIL] pip install exited with code {rc}")
            return False

        # Re-check after installation.
        importlib.invalidate_caches()
        still_missing = [spec for mod, spec in missing if not can_import(mod)]
        if still_missing:
            print("[FAIL] Still missing after install:", ", ".join(still_missing))
            return False
        print("[PASS] All missing required packages installed and verified.")
    elif missing:
        print(f"\n[FAIL] Missing {len(missing)} required package(s). Re-run with --install.")
        return False
    else:
        print("[PASS] All required packages are already installed.")

    print("\n--- Optional Packages ---")
    for mod, spec, desc in OPTIONAL_PACKAGES:
        if mod == "rapidocr_onnxruntime" and sys.version_info >= (3, 12):
            print(f"  [SKIP]    {spec:<26} (not available on Python 3.12+)")
            continue
        status = "OK" if can_import(mod) else "INFO"
        note = "installed" if status == "OK" else "not installed (optional)"
        print(f"  [{status:<4}]    {spec:<26} {note} - {desc}")

    return True


def check_assets_and_config():
    print("\n--- Checking Config & Assets ---")
    ok = True
    vad = BASE_DIR / "silero_vad.onnx"
    if vad.exists() and vad.stat().st_size > 100_000:
        print(f"  [PASS] silero_vad.onnx found ({vad.stat().st_size // 1024} KB)")
    else:
        print("  [WARN] silero_vad.onnx missing (Auto/Live will fall back to loudness gate)")

    cfg_path = BASE_DIR / "config.json"
    if not cfg_path.exists():
        print("  [WARN] config.json not found in this folder.")
        print("         App will use built-in defaults (or D:\\voiceapp\\config.json if present).")
        return ok
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        online_ok = sum(
            1 for v in (data.get("online_providers") or {}).values()
            if isinstance(v, dict) and str(v.get("api_key", "")).strip()
        )
        stt_ok = sum(
            1 for v in (data.get("stt_providers") or {}).values()
            if isinstance(v, dict) and str(v.get("api_key", "")).strip()
        )
        print(f"  [PASS] config.json valid (engine={data.get('engine', 'offline')}, "
              f"online keys={online_ok}, cloud STT keys={stt_ok})")
        if data.get("engine") == "online" and online_ok == 0:
            print("  [WARN] engine='online' but no online API keys set — add keys or switch to offline (Ollama).")
    except Exception as exc:  # noqa: BLE001
        print(f"  [FAIL] config.json could not be parsed: {exc}")
        ok = False
    return ok


def check_app_imports():
    print("\n--- Checking App Module Imports ---")
    sys.path.insert(0, str(BASE_DIR))
    ok = True
    for name in APP_MODULES:
        try:
            importlib.import_module(name)
            print(f"  [PASS] import {name}")
        except Exception as exc:  # noqa: BLE001
            print(f"  [FAIL] import {name}: {exc}")
            ok = False
    return ok


def check_audio_devices():
    print("\n--- Checking Windows WASAPI Audio Devices ---")
    try:
        import pyaudiowpatch as pyaudio
        import audio

        pa = pyaudio.PyAudio()
        try:
            wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            def_out = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
            print(f"  [PASS] Default output: {def_out['name']} "
                  f"({int(def_out['defaultSampleRate'])}Hz)")
            chosen = audio.find_loopback_device(pa)
            print(f"  [PASS] Loopback ready: {chosen['name']}")
            return True
        finally:
            pa.terminate()
    except Exception as exc:  # noqa: BLE001
        print(f"  [WARN] Audio loopback check failed: {exc}")
        print("         Make sure speakers or headphones are plugged in and set as default output.")
        return True  # warning only — don't block setup on headless/muted PCs


def run_unit_tests():
    print("\n--- Running Automated Test Suite (test_app.py) ---", flush=True)
    test_file = BASE_DIR / "test_app.py"
    if not test_file.exists():
        print("  [WARN] test_app.py not found; skipping.")
        return True
    sys.path.insert(0, str(BASE_DIR))
    loader = unittest.TestLoader()
    suite = loader.discover(str(BASE_DIR), pattern="test_app.py")
    runner = unittest.TextTestRunner(stream=sys.stdout, verbosity=2)
    result = runner.run(suite)
    return result.wasSuccessful()


def main():
    args = set(sys.argv[1:])
    do_install = "--install" in args
    do_test = "--test" in args
    if not args:
        do_install = True
        do_test = True

    print("=" * 60)
    print("  Voice Answer - Dependency Check, Setup & Test")
    print("=" * 60)

    ok = True
    if not check_python():
        return 1
    if not check_tkinter():
        ok = False
    if not check_and_install_packages(do_install=do_install):
        return 1

    if do_test:
        if not check_assets_and_config():
            ok = False
        if not check_app_imports():
            ok = False
        check_audio_devices()
        if not run_unit_tests():
            ok = False

    print("\n" + "=" * 60)
    if ok:
        print("  RESULT: ALL CHECKS PASSED - READY TO RUN Start Voice Answer.bat")
    else:
        print("  RESULT: SOME CHECKS FAILED - SEE [FAIL] ITEMS ABOVE")
    print("=" * 60)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
