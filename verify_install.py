#!/usr/bin/env python3
"""
Voice Answer - post-install verification.
==================================================================

Checks that everything the app needs is actually installed and working -
imports, the Whisper speech-to-text model (CPU, and GPU if available), the
system-audio capture device, and the Silero VAD model. Run after install.py:

    python verify_install.py

Each check prints PASS / WARN / FAIL. WARN means an optional feature is
unavailable (the app still runs); FAIL means core functionality is missing.
Exit code is 0 when there are no FAILs.
"""
import glob
import os
import site
import sys

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
_results = []


def check(name, status, detail=""):
    """Record and print one check result."""
    icon = {PASS: "[ OK ]", WARN: "[WARN]", FAIL: "[FAIL]"}[status]
    line = f"{icon}  {name}"
    if detail:
        line += f"  -  {detail}"
    print(line)
    _results.append(status)


# --------------------------------------------------------------------------- #
# 1. Core imports
# --------------------------------------------------------------------------- #
def check_imports():
    print("\n-- Dependencies --")
    core = {
        "pyaudiowpatch": "system-audio capture",
        "faster_whisper": "speech-to-text",
        "requests": "LLM API calls",
        "keyboard": "hold-keys",
        "mouse": "mouse mute button",
        "numpy": "audio math / VAD",
        "onnxruntime": "Silero VAD",
        "mss": "screenshot capture",
    }
    for mod, what in core.items():
        try:
            __import__(mod)
            check(f"import {mod} ({what})", PASS)
        except Exception as e:  # noqa: BLE001
            check(f"import {mod} ({what})", FAIL, str(e)[:60])
    # optional OCR
    try:
        __import__("rapidocr_onnxruntime")
        check("import rapidocr_onnxruntime (Screenshot->Ask OCR)", PASS)
    except Exception:  # noqa: BLE001
        check("import rapidocr_onnxruntime (Screenshot->Ask OCR)", WARN,
              "optional; Screenshot->Ask disabled (normal on Python 3.13)")


# --------------------------------------------------------------------------- #
# 2. Whisper model - CPU and (if possible) GPU
# --------------------------------------------------------------------------- #
def _register_cuda_dlls():
    """Add pip's CUDA DLL dirs (site-packages/nvidia/*/bin) to the search path,
    same as the app does, so a GPU load can find cuBLAS/cuDNN on Windows."""
    try:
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
        return bool(bindirs)
    except Exception:  # noqa: BLE001
        return False


def _decode_test(model):
    """Force a tiny real decode on 0.5s of silence to exercise the backend."""
    import numpy as np
    segs, _ = model.transcribe(np.zeros(8000, dtype=np.float32),
                               beam_size=1, language="en")
    for _ in segs:
        pass


def check_whisper():
    print("\n-- Speech-to-text (Whisper) --")
    try:
        from faster_whisper import WhisperModel
    except Exception as e:  # noqa: BLE001
        check("faster-whisper importable", FAIL, str(e)[:60])
        return
    # CPU (must work)
    try:
        m = WhisperModel("base", device="cpu", compute_type="int8")
        _decode_test(m)
        check("Whisper 'base' on CPU", PASS, "loaded + decoded")
    except Exception as e:  # noqa: BLE001
        check("Whisper 'base' on CPU", FAIL, str(e)[:80])
        return
    # GPU (optional)
    cuda_libs = _register_cuda_dlls()
    if not cuda_libs:
        check("Whisper on GPU (CUDA)", WARN,
              "CUDA packages not installed - running on CPU (install.py --gpu)")
        return
    try:
        m = WhisperModel("base", device="cuda", compute_type="float16")
        _decode_test(m)      # cuBLAS/cuDNN only load here
        check("Whisper 'base' on GPU (CUDA)", PASS, "GPU acceleration works")
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        hint = ""
        if "driver" in msg.lower():
            hint = " - NVIDIA driver too old; update it (nvidia.com)"
        elif "cublas" in msg.lower() or "cudnn" in msg.lower():
            hint = " - missing CUDA lib; re-run install.py --gpu"
        check("Whisper 'base' on GPU (CUDA)", WARN,
              "falls back to CPU" + hint)


# --------------------------------------------------------------------------- #
# 3. System-audio capture device (WASAPI loopback)
# --------------------------------------------------------------------------- #
def check_audio():
    print("\n-- System-audio capture --")
    try:
        import pyaudiowpatch as pyaudio
    except Exception as e:  # noqa: BLE001
        check("WASAPI loopback device", FAIL, str(e)[:60])
        return
    pa = None
    try:
        pa = pyaudio.PyAudio()
        wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        default_out = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
        found = None
        for info in pa.get_loopback_device_info_generator():
            found = info
            if default_out["name"] in info["name"]:
                found = info
                break
        if found:
            check("WASAPI loopback device", PASS, found["name"])
        else:
            check("WASAPI loopback device", FAIL, "no loopback device found")
    except Exception as e:  # noqa: BLE001
        check("WASAPI loopback device", FAIL, str(e)[:80])
    finally:
        if pa is not None:
            try:
                pa.terminate()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------- #
# 4. Silero VAD model
# --------------------------------------------------------------------------- #
def check_vad():
    print("\n-- Live-mode voice activity (Silero VAD) --")
    model_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "silero_vad.onnx")
    if not os.path.exists(model_path):
        check("silero_vad.onnx present", WARN,
              "file missing - live mode falls back to a loudness threshold")
        return
    try:
        import onnxruntime as ort
        ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
        check("Silero VAD loads (onnxruntime)", PASS)
    except Exception as e:  # noqa: BLE001
        check("Silero VAD loads (onnxruntime)", WARN,
              "falls back to loudness gate - " + str(e)[:50])


# --------------------------------------------------------------------------- #
def main():
    print("=" * 66)
    print("  Voice Answer - install verification")
    print("=" * 66)
    print(f"Python: {sys.version.split()[0]}  |  Platform: {sys.platform}")

    check_imports()
    check_whisper()
    check_audio()
    check_vad()

    fails = _results.count(FAIL)
    warns = _results.count(WARN)
    passes = _results.count(PASS)
    print("\n" + "=" * 66)
    print(f"  {passes} passed, {warns} warnings, {fails} failed")
    if fails:
        print("  -> Something core is missing. Re-run: python install.py")
    elif warns:
        print("  -> Ready to run. (Warnings are optional features only.)")
    else:
        print("  -> All good. Ready to run: pythonw voice_answer_bg.pyw")
    print("=" * 66)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
