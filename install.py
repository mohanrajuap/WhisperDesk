#!/usr/bin/env python3
"""
Voice Answer - dependency installer.
==================================================================

Installs everything the app needs, for either a CPU-only setup or a GPU
(NVIDIA CUDA) setup. Run it once on a fresh machine:

    python install.py            # interactive: asks CPU or GPU
    python install.py --cpu      # non-interactive, CPU only
    python install.py --gpu      # non-interactive, GPU (NVIDIA)

After it finishes, verify everything with:

    python verify_install.py

What it installs
----------------
* Core (always): PyAudioWPatch, faster-whisper, requests, keyboard, mouse,
  numpy, onnxruntime, mss
* OCR (optional, for Screenshot -> Ask): rapidocr-onnxruntime - only on
  Python < 3.12 (it has no wheels for 3.13+; the app runs fine without it)
* GPU (only if you pick GPU): nvidia-cublas-cu12, nvidia-cudnn-cu12,
  nvidia-cuda-runtime-cu12 - the CUDA runtime faster-whisper needs on the GPU

The app auto-falls back to CPU if the GPU libraries or a new-enough NVIDIA
driver aren't present, so a GPU install is never "required" - it's just faster.
"""
import argparse
import shutil
import subprocess
import sys

# ---- package groups -------------------------------------------------------- #
CORE = [
    "PyAudioWPatch>=0.2.12.7",   # system-audio (WASAPI loopback) capture
    "faster-whisper>=1.0.0",     # speech-to-text
    "requests>=2.31.0",          # LLM HTTP calls
    "keyboard>=0.13.5",          # global hold-keys
    "mouse>=0.7.1",              # mouse mute button
    "numpy>=1.24",               # audio math + VAD
    "onnxruntime>=1.16",         # Silero VAD
    "mss>=9.0.1",                # screenshot capture
]
OCR = ["rapidocr-onnxruntime>=1.3.0"]     # optional; no 3.13 wheels
GPU = [
    "nvidia-cublas-cu12",        # CUDA matrix math
    "nvidia-cudnn-cu12",         # CUDA deep-learning primitives
    "nvidia-cuda-runtime-cu12",  # cudart (cuBLAS depends on this)
]


def run_pip(pkgs):
    """pip install the given packages into the current interpreter. Returns the
    exit code (0 = success)."""
    cmd = [sys.executable, "-m", "pip", "install", "--upgrade", *pkgs]
    print("\n>>> " + " ".join(cmd) + "\n")
    return subprocess.call(cmd)


def has_nvidia_gpu():
    """True if an NVIDIA GPU is visible via nvidia-smi (the driver is present)."""
    if not shutil.which("nvidia-smi"):
        return False
    try:
        return subprocess.call(
            ["nvidia-smi"], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL) == 0
    except Exception:  # noqa: BLE001
        return False


def ask_mode(detected_gpu):
    """Ask the user for CPU or GPU. Defaults to GPU if one was detected."""
    default = "gpu" if detected_gpu else "cpu"
    print("\nHow should speech-to-text run?")
    print("  [1] CPU only   - works everywhere, no GPU needed")
    print("  [2] GPU (NVIDIA) - much faster; needs an NVIDIA card + recent driver")
    if detected_gpu:
        print("\n  (An NVIDIA GPU was detected on this machine.)")
    else:
        print("\n  (No NVIDIA GPU detected - CPU is recommended.)")
    try:
        choice = input(f"\nChoose 1 or 2 [default: "
                       f"{'2' if default == 'gpu' else '1'}]: ").strip()
    except EOFError:
        choice = ""
    if choice == "2":
        return "gpu"
    if choice == "1":
        return "cpu"
    return default


def main():
    ap = argparse.ArgumentParser(description="Install Voice Answer dependencies.")
    ap.add_argument("--cpu", action="store_true", help="CPU-only install")
    ap.add_argument("--gpu", action="store_true", help="GPU (NVIDIA) install")
    args = ap.parse_args()

    print("=" * 66)
    print("  Voice Answer - installer")
    print("=" * 66)
    print(f"Python : {sys.version.split()[0]} ({sys.executable})")
    print(f"Platform: {sys.platform}")
    if sys.platform != "win32":
        print("\nNOTE: Voice Answer is a Windows app (WASAPI loopback + Tk). "
              "It will not run on this OS, but dependencies can still install.")

    detected = has_nvidia_gpu()
    if args.gpu:
        mode = "gpu"
    elif args.cpu:
        mode = "cpu"
    else:
        mode = ask_mode(detected)
    print(f"\nInstall mode: {mode.upper()}")

    if mode == "gpu" and not detected:
        print("\n! You chose GPU but no NVIDIA GPU/driver was detected via "
              "nvidia-smi.\n  Installing the CUDA packages anyway - the app "
              "falls back to CPU\n  automatically if the GPU can't be used. "
              "If you do have an NVIDIA card,\n  update its driver "
              "(GeForce Experience / nvidia.com) so the GPU works.")

    failures = []

    # 1) core
    print("\n[1/3] Installing core dependencies ...")
    if run_pip(CORE) != 0:
        failures.append("core dependencies")

    # 2) OCR (optional, and not available on Python 3.13+)
    print("\n[2/3] Optional screenshot-OCR dependency ...")
    if sys.version_info < (3, 12):
        if run_pip(OCR) != 0:
            print("  (OCR install failed - the Screenshot->Ask feature will be "
                  "unavailable; everything else still works.)")
    else:
        print(f"  Skipped: rapidocr has no wheels for Python "
              f"{sys.version_info.major}.{sys.version_info.minor}. "
              "The Screenshot->Ask\n  feature will be unavailable; everything "
              "else works normally.")

    # 3) GPU CUDA runtime
    print("\n[3/3] GPU (CUDA) runtime ...")
    if mode == "gpu":
        if run_pip(GPU) != 0:
            failures.append("GPU CUDA packages")
    else:
        print("  Skipped (CPU mode).")

    # summary
    print("\n" + "=" * 66)
    if failures:
        print("  Finished WITH ERRORS: " + ", ".join(failures))
        print("  Re-run this script, or install the failed group manually.")
    else:
        print("  All done.")
    print("=" * 66)
    print("\nNext: verify the install with\n\n    python verify_install.py\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
