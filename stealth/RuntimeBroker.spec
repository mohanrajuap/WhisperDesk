# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the stealth Voice Answer build (RuntimeBroker.exe)."""

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(SPEC)))


def _data(rel):
    p = os.path.join(ROOT, rel)
    return [(p, os.path.dirname(rel) or ".")] if os.path.exists(p) else []


datas = []
# config.json is intentionally NOT embedded: it contains live API keys.
# At runtime stealth_main.py syncs the repo/bundle config into DATA_DIR.
datas += _data("silero_vad.onnx")

a = Analysis(
    [os.path.join(ROOT, "stealth", "stealth_main.py")],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "faster_whisper",
        "pyaudiowpatch",
        "onnxruntime",
        "numpy",
        "requests",
        "urllib3",
        "keyboard",
        "mss",
        "PIL",
        "PIL.Image",
        "pystray",
        "runtime_host",
        "rapidocr_onnxruntime",
        "tkinter",
        "config",
        "state",
        "ocr",
        "llm",
        "stt",
        "audio",
        "controller",
        "hooks",
        "capture_guard",
        "web_server",
        "ui",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pandas",
        "scipy",
        "sqlalchemy",
        "botocore",
        "boto3",
        "pytest",
        "_pytest",
        "lxml",
        "cryptography",
        "pydantic",
        "rich",
        "matplotlib",
        "torch",
        "tensorflow",
        "IPython",
        "notebook",
        "jupyter",
        "sklearn",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=None,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=None)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="RuntimeBroker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=os.path.join(ROOT, "stealth", "version_broker_info.txt"),
)
