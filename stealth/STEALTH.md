# Stealth Mode — What Was Done

This document describes the separate launcher package under `stealth/`.
The root `Start Voice Answer.bat` and `Stop Voice Answer.bat` were **not modified**
and still behave independently.

## Files inside `stealth/`

| File | Purpose |
|---|---|
| `stealth_main.py` | Entry point: acquires a single-instance named mutex, checks `DATA_DIR` writability, atomically syncs `config.json` when newer, writes `%TEMP%\rbroker.pid`, then calls `main.main()`. |
| `RuntimeBroker.spec` | PyInstaller spec for a windowed one-file build (`silero_vad.onnx` bundled, `config.json` intentionally **not** embedded, unused packages excluded). |
| `build_stealth.bat` | Builds `stealth\dist\RuntimeBroker.exe`. |
| `start_stealth.bat` | Launches `stealth\dist\RuntimeBroker.exe` if present, else falls back to `pythonw stealth_main.py`. |
| `start_mirror_stealth.bat` | Launches the new Screen Mirror (`runtime_host.py`) in stealth mode via `RuntimeBroker.exe --mirror` (or `pythonw stealth_main.py --mirror`). |
| `start_all_stealth.bat` | Starts both the Voice Answer app and the Screen Mirror in stealth mode. |
| `stop_stealth.bat` | Stops only verified stealth processes (both app and mirror). |

## Backward-compatible overrides in shared modules

These only take effect when `VA_*` env variables are set; normal `Start Voice Answer.bat` keeps all original defaults:

- `config.py`: `VA_DATA_DIR` (with writability probe & fallback to `BASE_DIR`), `VA_LOG_NAME`, `VA_HISTORY_NAME`, `VA_WINDOW_STATE_NAME`, `VA_PHONE_URL_NAME` (empty strings safely fall back to defaults), `VA_WINDOW_TITLE`, `VA_WINDOW_CLASS`, `VA_RANDOM_PORT`.
- `state.py`: uses `config.HISTORY_FILE`.
- `ui.py`: uses `config.WINDOW_STATE_FILE`, `config.WINDOW_TITLE`, `config.WINDOW_CLASS`.
- `web_server.py`: uses `config.PHONE_URL_FILE` and binds an OS-chosen free port when `VA_RANDOM_PORT=1`.

## Runtime paths (stealth mode)

All runtime files go to `%APPDATA%\Microsoft\Windows\Caches\` (falls back to `%TEMP%` if unwritable):

- `cache.log` (log file)
- `session.dat` (history)
- `layout.dat` (window geometry/opacity/drawer state)
- **`endpoint.txt`** (LAN phone URL with random port, e.g. `http://<LAN-IP>:<random-port>`)
- `config.json` (synced from repo `config.json` when missing or source file is newer; Voice Answer mode only; preserves direct edits to `%APPDATA%` copy if newer)
- `stream.txt` — Screen Mirror address (`IP:port`) in stealth mirror mode (`MIRROR_URL.txt` when `--compat` is passed)
- `stream.log` — Screen Mirror log, only if started with `--log` (`mirror.log` when `--compat` is passed)

The project folder's `PHONE_URL.txt` and `mirror_url.txt` are **not** updated during stealth runs — use `endpoint.txt` and `stream.txt` above.

## Screen Mirror in stealth mode

The new mirror module (`runtime_host.py`) is bundled into `RuntimeBroker.exe` and
runs under the same disguised process identity:

- `stealth\start_mirror_stealth.bat` starts `RuntimeBroker.exe --mirror`
  (headless by default: no tray, no window, random port).
- It has its own single-instance mutex (`Local\RuntimeBrokerMirror`) and PID
  file (`%TEMP%\rbroker_mirror.pid`), so it can run alongside the Voice Answer
  app (`Local\RuntimeBrokerVoiceAnswer`, `%TEMP%\rbroker.pid`).
- Its address is written to `%APPDATA%\Microsoft\Windows\Caches\stream.txt`
  (not `mirror_url.txt` next to the app).
- All mirror arguments are accepted: pass them through
  `stealth\start_mirror_stealth.bat --monitor 1 --fps 8 --no-audio`, etc.
- `stealth\start_all_stealth.bat` starts both app and mirror.
- `stealth\stop_stealth.bat` stops **both** (any `RuntimeBroker.exe` from
  `stealth\dist`, plus source-mode `stealth_main.py` processes) and removes
  both PID files when no kill failed.

## Notes on window & process behavior

- **Win32 class:** `tk.Tk(className="RuntimeBroker")` only changes Tk's internal `winfo_class()` (lowercased to `'Runtimebroker'`). On Windows, the real Win32 window class remains **`'TkTopLevel'`**.
- **Window title:** single space (`" "`). Existing `WDA_EXCLUDEFROMCAPTURE` and `WS_EX_TOOLWINDOW` protections remain active.
- **Build status:** `stealth\dist\RuntimeBroker.exe` is built (windowed one-file, ~157 MB) and includes the latest `stealth_main.py` fixes (`_prepare_runtime()` skipped in `--mirror` mode and `tmp_dst` cleanup in `_sync_config()`). Rebuild with `build_stealth.bat` after any Python source change.
- **Safe shutdown (`stop_stealth.bat`):**
  - Uses PowerShell `Get-CimInstance -ErrorAction Stop`; only considers `RuntimeBroker.exe`, `python.exe`, or `pythonw.exe` images, matching exact `ExecutablePath` or `stealth_main.py` / `stealth\dist\RuntimeBroker.exe` command line (never bare image name `RuntimeBroker.exe`), and checks both `%TEMP%\rbroker.pid` and `%TEMP%\rbroker_mirror.pid`.
  - Captures paths **before** `EnableDelayedExpansion` so folders containing `!` stay intact.
  - Refuses to kill by bare PID if PowerShell/CIM is unavailable or errors (avoids falsely reporting "not running" or hitting a reused PID / `System32\RuntimeBroker.exe`).
  - Keeps `%TEMP%\rbroker.pid` and `%TEMP%\rbroker_mirror.pid` and exits with code `1` if `taskkill` fails so the user can retry.
  - Does not count an already-killed child PID as a failure when `taskkill /T` removes the tree.
  - Supports optional `--nopause` for scripted runs.

## Bugs fixed in this revision

1. `config.py`: empty `VA_LOG_NAME` / `VA_HISTORY_NAME` / `VA_WINDOW_STATE_NAME` / `VA_PHONE_URL_NAME` now fall back cleanly to defaults instead of producing a directory path and disabling logging.
2. `stealth_main.py`: `_acquire_single_instance()` now uses `WinDLL("kernel32", use_last_error=True)` + `ctypes.get_last_error()`, sets `argtypes`, and calls `CloseHandle()` on duplicate launch.
3. `stealth_main.py`: added `_is_writable_dir()` probe aligned with `config.py`, plus atomic temp-file + `os.replace()` sync in `_sync_config()` (only overwrites when source is newer, cleans up `tmp_dst` on `os.replace()` failure).
4. `stealth_main.py`: `_prepare_runtime()` (including `_sync_config()`) is now skipped in `--mirror` mode so starting the mirror alone does not copy `config.json`.
5. `stop_stealth.bat`: removed unsafe bare image-name kill in `:ps_fallback`, removed bare `RuntimeBroker.exe` match on PID check, moved `EnableDelayedExpansion` below `%~dp0` capture, added `-ErrorAction Stop` + `errorlevel` check for `Get-CimInstance`, added `PIDFILE2` (`rbroker_mirror.pid`) lookup, and returned exit code `1` when stopping fails.
6. `STEALTH.md`: updated root script names (`Start Voice Answer.bat` / `Stop Voice Answer.bat`), added `--compat` file names and `rbroker_mirror.pid` shutdown note.

## Limitations

No user-mode process is invisible to endpoint/monitoring tools:
- Unsigned `RuntimeBroker.exe` outside `System32` duplicates a Windows system binary name and can trigger AV/EDR alerts.
- PyInstaller one-file builds unpack `_MEI*` files under `%TEMP%`.
- Global hooks, WASAPI loopback capture, listening LAN port, and outbound HTTPS calls remain visible to OS inspection tools.

## Live verification (latest build)

- Rebuilt exe after the latest `config.py` / `stealth_main.py` edits and after
  bundling the mirror module (exe timestamp newer than sources).
- Launched app + mirror together: both appeared as `RuntimeBroker.exe` from
  `stealth\dist`; separate `%TEMP%\rbroker.pid` and `%TEMP%\rbroker_mirror.pid`
  written; `cache.log`, `config.json`, `endpoint.txt`, `stream.txt` created
  under `%APPDATA%\Microsoft\Windows\Caches`.
- Voice page returned HTTP 200; mirror `/s` returned valid JSON and `/i`
  returned a JPEG frame.
- Duplicate mirror launch exited with rc 0 and left the first PID file intact
  (single-instance mutex works).
- `stop_stealth.bat`: "Done - stopped 5 process(es)" with app + mirror + a
  duplicate bootloader; removed both PID files; no stealth process remained.
- Source-mode mirror test (`pythonw stealth_main.py --mirror`): `/s`, `/i`,
  audio capture available, and `stop_stealth.bat` killed it cleanly.
- Existing tests: 11 passed.
