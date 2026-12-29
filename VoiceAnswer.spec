# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the clean Voice Answer rewrite (single windowed exe)."""

import os

block_cipher = None
vad_src = r"D:\voice_app_exe\silero_vad.onnx"
datas = [(vad_src, ".")] if os.path.exists(vad_src) else []

a = Analysis(
    ["main.py"],
    pathex=[r"D:\voice_app_exe"],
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
        "mouse",
        "mss",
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
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="VoiceAnswer",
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
)
