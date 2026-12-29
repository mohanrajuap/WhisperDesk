"""Stealth entry point for Voice Answer.

Runs the existing app with a disguised process/identity:
  * launched from a windowed build named RuntimeBroker.exe (no pythonw.exe,
    no main.py on the command line)
  * blank window title; Tk's className changes winfo_class() only (the real
    Win32 class remains TkTopLevel on Windows - see STEALTH.md)
  * logs, config, history, window state and PHONE_URL live under
    %APPDATA%\\Microsoft\\Windows\\Caches instead of the app folder
    (fallback: %LOCALAPPDATA%\\Microsoft\\Windows\\RuntimeBroker\\data,
    then %TEMP%\\rbdata)
  * phone web server uses a random free port
  * `VA_STEALTH_MODE=mirror` (or legacy `--mirror`) runs the Screen Mirror
    module (runtime_host.py) under the same RuntimeBroker.exe identity, with
    its address file in the hidden data dir and its own PID/mutex
  * writes rbroker.pid / rbroker_mirror.pid inside DATA_DIR (not %TEMP%)
  * `VA_LOG_DISABLE=1` disables the log file; `VA_LOG_DISABLE=0` (set by
    `start_stealth.bat --log`) enables it
  * unhandled main-thread and worker-thread exceptions append to
    DATA_DIR\\crash.log
"""

import atexit
import os
import shutil
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

def _is_writable_dir(path):
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, f".rb_probe_{os.getpid()}")
        with open(probe, "w", encoding="ascii") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


APPDATA = os.environ.get("APPDATA") or os.path.expanduser("~")
_PREFERRED_DIR = os.path.join(APPDATA, "Microsoft", "Windows", "Caches")
_LOCALAPPDATA = os.environ.get("LOCALAPPDATA") or os.path.join(
    os.path.expanduser("~"), "AppData", "Local"
)
_FALLBACK_DIR = os.path.join(
    _LOCALAPPDATA, "Microsoft", "Windows", "RuntimeBroker", "data"
)


def _pick_data_dir():
    for path in (_PREFERRED_DIR, _FALLBACK_DIR):
        if _is_writable_dir(path):
            return path
    tmp_fallback = os.path.join(tempfile.gettempdir(), "rbdata")
    if _is_writable_dir(tmp_fallback):
        return tmp_fallback
    return _PREFERRED_DIR


DATA_DIR = _pick_data_dir()

PID_FILE = os.path.join(DATA_DIR, "rbroker.pid")


def _read_pointer(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.readline().strip()
    except OSError:
        return ""


def _find_source_config():
    """Prefer the explicit VA_CONFIG_SOURCE, then the pointer written by the
    install/start scripts, then repo next to exe/project, then bundle."""
    candidates = []
    env_src = os.environ.get("VA_CONFIG_SOURCE", "").strip()
    if env_src:
        candidates.append(env_src)
    for pointer_file in (
        os.path.join(DATA_DIR, "config_source.txt"),
        os.path.join(_PREFERRED_DIR, "config_source.txt"),
    ):
        pointer = _read_pointer(pointer_file)
        if pointer:
            candidates.append(pointer)
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, "config.json"))
        candidates.append(
            os.path.join(os.path.dirname(os.path.dirname(exe_dir)), "config.json")
        )
    else:
        candidates.append(os.path.join(ROOT, "config.json"))
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        candidates.append(os.path.join(meipass, "config.json"))
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def _sync_config():
    """Atomically sync source config into DATA_DIR when missing or source is newer."""
    dst = os.path.join(DATA_DIR, "config.json")
    src = _find_source_config()
    if not src:
        return
    tmp_dst = None
    try:
        if os.path.exists(dst):
            src_mtime = os.path.getmtime(src)
            dst_mtime = os.path.getmtime(dst)
            if src_mtime <= dst_mtime:
                return
            with open(src, "rb") as f1, open(dst, "rb") as f2:
                if f1.read() == f2.read():
                    return
        tmp_dst = dst + f".tmp.{os.getpid()}"
        shutil.copy2(src, tmp_dst)
        os.replace(tmp_dst, dst)
    except OSError:
        if tmp_dst:
            try:
                if os.path.exists(tmp_dst):
                    os.remove(tmp_dst)
            except OSError:
                pass


def _prepare_runtime():
    os.environ["VA_DATA_DIR"] = DATA_DIR
    os.environ["VA_LOG_NAME"] = "cache.log"
    os.environ["VA_HISTORY_NAME"] = "session.dat"
    os.environ["VA_WINDOW_STATE_NAME"] = "layout.dat"
    os.environ["VA_PHONE_URL_NAME"] = "endpoint.txt"
    os.environ["VA_WINDOW_TITLE"] = " "
    os.environ["VA_WINDOW_CLASS"] = "RuntimeBroker"
    os.environ["VA_RANDOM_PORT"] = "1"
    if not os.environ.get("VA_LOG_DISABLE"):
        os.environ["VA_LOG_DISABLE"] = "1"
    _sync_config()


_MUTEX_HANDLE = None


def _acquire_single_instance(mutex_name="Local\\RuntimeBrokerVoiceAnswer"):
    """Windows named mutex so a second launch cannot overwrite the PID file."""
    global _MUTEX_HANDLE
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        )
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.CreateMutexW(None, False, mutex_name)
        err = ctypes.get_last_error()
        if not handle:
            return True
        if err == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _MUTEX_HANDLE = handle
    except Exception:
        pass
    return True


def _write_pid(path):
    try:
        with open(path, "w", encoding="ascii") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass


def _remove_pid(path):
    try:
        with open(path, "r", encoding="ascii") as f:
            if f.read().strip() == str(os.getpid()):
                os.remove(path)
    except OSError:
        pass


def _run_mirror(args):
    """Run the Screen Mirror module under the stealth identity."""
    import runtime_host

    compat = "--compat" in args
    args = [a for a in args if a != "--compat"]
    prof = runtime_host.Profile(compat=compat)
    if compat:
        prof.addr_path = os.path.join(DATA_DIR, prof.addr_name)
        prof.log_path = os.path.join(DATA_DIR, prof.log_name)
    else:
        prof.addr_path = os.path.join(DATA_DIR, "stream.txt")
        prof.log_path = os.path.join(DATA_DIR, "stream.log")
    runtime_host.PROFILE = prof
    return runtime_host.main(args)


def _append_crash(where, exc_type, exc, tb):
    try:
        import time
        import traceback

        path = os.path.join(DATA_DIR, "crash.log")
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n[%s] unhandled exception (%s)\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), where))
            traceback.print_exception(exc_type, exc, tb, file=f)
    except Exception:
        pass


def _write_crash(exc_type, exc, tb):
    """Write unhandled main-thread tracebacks to DATA_DIR\\crash.log."""
    _append_crash("main", exc_type, exc, tb)
    sys.__excepthook__(exc_type, exc, tb)


_ORIG_THREAD_HOOK = None


def _write_thread_crash(args):
    """Write unhandled worker-thread tracebacks to DATA_DIR\\crash.log."""
    _append_crash(
        "thread %s" % getattr(args, "thread", None),
        args.exc_type,
        args.exc_value,
        args.exc_traceback,
    )
    if _ORIG_THREAD_HOOK is not None:
        _ORIG_THREAD_HOOK(args)


def main():
    global _ORIG_THREAD_HOOK
    sys.excepthook = _write_crash
    if hasattr(threading, "excepthook"):
        _ORIG_THREAD_HOOK = threading.excepthook
        threading.excepthook = _write_thread_crash
    args = sys.argv[1:]
    env_mode = os.environ.get("VA_STEALTH_MODE", "").strip().lower()
    mirror_mode = env_mode == "mirror" or "--mirror" in args
    if mirror_mode:
        args = [a for a in args if a != "--mirror"]
        mutex_name = "Local\\RuntimeBrokerMirror"
        pid_file = os.path.join(DATA_DIR, "rbroker_mirror.pid")
    else:
        mutex_name = "Local\\RuntimeBrokerVoiceAnswer"
        pid_file = PID_FILE
    if not _acquire_single_instance(mutex_name):
        return
    if not mirror_mode:
        _prepare_runtime()
    _write_pid(pid_file)
    atexit.register(_remove_pid, pid_file)

    if mirror_mode:
        rc = _run_mirror(args)
        if rc:
            sys.exit(rc)
        return

    import main as app_main

    app_main.main()


if __name__ == "__main__":
    main()
