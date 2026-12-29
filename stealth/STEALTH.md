# Stealth Mode — What Was Done

This document describes the separate launcher package under `stealth/`.
The root `Start Voice Answer.bat` and `Stop Voice Answer.bat` were **not modified**
and still behave independently.

## Files inside `stealth/`

| File | Purpose |
|---|---|
| `stealth_main.py` | Entry point: acquires a single-instance named mutex, picks a writable `DATA_DIR`, atomically syncs `config.json` when newer, writes PID files inside `DATA_DIR`, sets stealth env (`VA_STEALTH_MODE=mirror`, `VA_LOG_DISABLE`), logs unhandled main/worker-thread crashes to `DATA_DIR\crash.log`, then calls `main.main()` (or `runtime_host.main()` in mirror mode). |
| `RuntimeBroker.spec` | PyInstaller spec for a windowed one-file build (`silero_vad.onnx` bundled, `config.json` intentionally **not** embedded, unused packages excluded). |
| `build_stealth.bat` | Builds `stealth\dist\RuntimeBroker.exe`; aborts on pyinstaller error and copy error; auto-updates an existing installed copy at `%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe`. |
| `start_stealth.bat` | Launches `%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe` if installed, else `stealth\dist\RuntimeBroker.exe`, else `pythonw stealth_main.py`. Sets private TEMP/TMP and `VA_CONFIG_SOURCE`. |
| `install_stealth.bat` | Copies `stealth\dist\RuntimeBroker.exe` to `%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe` (user profile only; no admin, no System32 changes). |
| `start_mirror_stealth.bat` | Launches Screen Mirror in stealth mode using `VA_STEALTH_MODE=mirror` (no `--mirror` argv flag, so WMI command line stays plain). |
| `start_all_stealth.bat` | Starts both the Voice Answer app and the Screen Mirror in stealth mode. |
| `version_broker_info.txt` | Generic version resource embedded in `RuntimeBroker.exe` (FileDescription/ProductName `RuntimeBroker`, version 10.0.0.0). |
| `stop_stealth.bat` | Stops only verified stealth processes (both app and mirror, installed or dist path), cleans hidden PID files and the dedicated temp folder. |

## Backward-compatible overrides in shared modules

These only take effect when `VA_*` env variables are set; normal `Start Voice Answer.bat` keeps all original defaults:

- `config.py`: `VA_DATA_DIR` (with writability probe & fallback to `BASE_DIR`), `VA_LOG_NAME`, `VA_HISTORY_NAME`, `VA_WINDOW_STATE_NAME`, `VA_PHONE_URL_NAME` (empty strings safely fall back to defaults), `VA_WINDOW_TITLE`, `VA_WINDOW_CLASS`, `VA_RANDOM_PORT`, `VA_LOG_DISABLE`.
- `state.py`: uses `config.HISTORY_FILE`.
- `ui.py`: uses `config.WINDOW_STATE_FILE`, `config.WINDOW_TITLE`, `config.WINDOW_CLASS`.
- `web_server.py`: uses `config.PHONE_URL_FILE` and binds an OS-chosen free port when `VA_RANDOM_PORT=1`.

## Runtime paths (stealth mode)

All runtime files go to `%APPDATA%\Microsoft\Windows\Caches\` (fallback: `%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\data`, then `%TEMP%\rbdata`):

- **No log file by default** in stealth mode (`VA_LOG_DISABLE=1`; `cache.log` is no longer created). Run `start_stealth.bat --log` to set `VA_LOG_DISABLE=0` and enable `cache.log`; crash tracebacks from main and worker threads go to `crash.log` (created only on a crash).
- `session.dat` (history)
- `layout.dat` (window geometry/opacity/drawer state)
- **`endpoint.txt`** (LAN phone URL with random port, e.g. `http://<LAN-IP>:<random-port>`)
- **`rbroker.pid`** / **`rbroker_mirror.pid`** (hidden PID files; legacy `%TEMP%` copies are also checked/cleaned)
- `config.json` (synced from `VA_CONFIG_SOURCE` / repo `config.json` when source is newer; Voice Answer mode only; preserves direct edits to the `%APPDATA%` copy if newer)
- `stream.txt` — Screen Mirror address (`IP:port`) in stealth mirror mode (`MIRROR_URL.txt` when `--compat` is passed)
- `stream.log` — Screen Mirror log, only if started with `--log` (`mirror.log` when `--compat` is passed)
- `tmp\` — private TEMP/TMP for the stealth process, so PyInstaller `_MEI*` extraction stays out of the shared `%TEMP%`; `stop_stealth.bat` removes only `_MEI*` folders inside this dedicated dir (and the dir if empty), including stale ones after a crash; never the system TEMP or other files.

The project folder's `PHONE_URL.txt` and `mirror_url.txt` are **not** updated during stealth runs — use `endpoint.txt` and `stream.txt` above.

## Screen Mirror in stealth mode

The new mirror module (`runtime_host.py`) is bundled into `RuntimeBroker.exe` and
runs under the same disguised process identity:

- `stealth\install_stealth.bat` copies the built exe to
  `%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe` (user
  profile only; no admin rights, no files in System32).
- `stealth\start_mirror_stealth.bat` sets `VA_STEALTH_MODE=mirror` and starts
  the installed/dist exe with a plain command line (no `--mirror` argument);
  `stealth_main.py` still accepts `--mirror` for backward compatibility.
- It has its own single-instance mutex (`Local\RuntimeBrokerMirror`) and PID
  file (`%APPDATA%\Microsoft\Windows\Caches\rbroker_mirror.pid`), so it can
  run alongside the Voice Answer app (`Local\RuntimeBrokerVoiceAnswer`,
  `%APPDATA%\Microsoft\Windows\Caches\rbroker.pid`).
- Its address is written to `%APPDATA%\Microsoft\Windows\Caches\stream.txt`
  (not `mirror_url.txt` next to the app).
- All mirror arguments are accepted: pass them through
  `stealth\start_mirror_stealth.bat --monitor 1 --fps 8 --no-audio`, etc.
- `stealth\start_all_stealth.bat` starts both app and mirror.
- `stealth\stop_stealth.bat` stops **both** (any `RuntimeBroker.exe` from the
  installed path or `stealth\dist`, plus source-mode `stealth_main.py`
  processes) and removes hidden/legacy PID files and the dedicated `tmp\`
  folder when no kill failed.

## Notes on window & process behavior

- **Win32 class:** `tk.Tk(className="RuntimeBroker")` only changes Tk's internal `winfo_class()` (lowercased to `'Runtimebroker'`). On Windows, the real Win32 window class remains **`'TkTopLevel'`**.
- **Window title:** single space (`" "`). Existing `WDA_EXCLUDEFROMCAPTURE` and `WS_EX_TOOLWINDOW` protections remain active.
- **Build status:** `stealth\dist\RuntimeBroker.exe` is built (windowed one-file, ~157 MB) with generic version metadata and the latest stealth hardening. Install/update the user-profile copy with `install_stealth.bat` (or `build_stealth.bat`, which updates an existing installed copy automatically). Rebuild after any Python source change.
- **Safe shutdown (`stop_stealth.bat`):**
  - Uses PowerShell `Get-CimInstance -ErrorAction Stop`; only considers `RuntimeBroker.exe`, `python.exe`, or `pythonw.exe` images, matching exact `ExecutablePath` (installed path or `stealth\dist`) or `stealth_main.py` / `stealth\dist\RuntimeBroker.exe` command line (never bare image name `RuntimeBroker.exe`).
  - Checks hidden PID files under `%APPDATA%\Microsoft\Windows\Caches` plus legacy `%TEMP%` copies.
  - Captures paths **before** `EnableDelayedExpansion` so folders containing `!` stay intact.
  - Refuses to kill by bare PID if PowerShell/CIM is unavailable or errors (avoids falsely reporting "not running" or hitting a reused PID / `System32\RuntimeBroker.exe`).
  - Keeps PID files and exits with code `1` if `taskkill` fails so the user can retry.
  - Does not count an already-killed child PID as a failure when `taskkill /T` removes the tree.
  - On success removes PID files and its own dedicated `Caches\tmp` folder only (never the system TEMP or System32 processes).
  - Supports optional `--nopause` for scripted runs.

## Bugs fixed in this revision

1. `config.py`: empty `VA_LOG_NAME` / `VA_HISTORY_NAME` / `VA_WINDOW_STATE_NAME` / `VA_PHONE_URL_NAME` now fall back cleanly to defaults instead of producing a directory path and disabling logging.
2. `stealth_main.py`: `_acquire_single_instance()` now uses `WinDLL("kernel32", use_last_error=True)` + `ctypes.get_last_error()`, sets `argtypes`, and calls `CloseHandle()` on duplicate launch.
3. `stealth_main.py`: added `_is_writable_dir()` probe aligned with `config.py`, plus atomic temp-file + `os.replace()` sync in `_sync_config()` (only overwrites when source is newer, cleans up `tmp_dst` on `os.replace()` failure).
4. `stealth_main.py`: `_prepare_runtime()` (including `_sync_config()`) is now skipped in `--mirror` mode so starting the mirror alone does not copy `config.json`.
5. `stop_stealth.bat`: removed unsafe bare image-name kill in `:ps_fallback`, removed bare `RuntimeBroker.exe` match on PID check, moved `EnableDelayedExpansion` below `%~dp0` capture, added `-ErrorAction Stop` + `errorlevel` check for `Get-CimInstance`, added `PIDFILE2` (`rbroker_mirror.pid`) lookup, and returned exit code `1` when stopping fails.
6. `STEALTH.md`: updated root script names (`Start Voice Answer.bat` / `Stop Voice Answer.bat`), added `--compat` file names and `rbroker_mirror.pid` shutdown note.

## Exposure hardening (latest revision)

1. **Mirror mode no longer appears on the command line:** `start_mirror_stealth.bat` sets `VA_STEALTH_MODE=mirror` instead of passing `--mirror`; both processes show a plain `"...\RuntimeBroker.exe"` command line (`--mirror` still accepted for compatibility).
2. **Innocuous executable path:** `install_stealth.bat` copies the exe to `%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe` (user profile only; no admin/System32 changes). Start scripts prefer this installed path.
3. **Private temp folder + cleanup:** start scripts set `TEMP`/`TMP` to `%APPDATA%\Microsoft\Windows\Caches\tmp`, so PyInstaller's `_MEI*` extraction no longer lands in the shared `%TEMP%`. `stop_stealth.bat` removes only that dedicated folder after a successful stop.
4. **No stealth log file:** `VA_LOG_DISABLE=1` makes `config.py` use a `NullHandler`; `cache.log` is not created or updated in stealth mode. (An old `cache.log` from previous versions is left untouched unless you delete it.)
5. **Generic version metadata:** `RuntimeBroker.exe` now embeds `RuntimeBroker` as FileDescription/CompanyName/ProductName, version `10.0.0.0`, OriginalFilename `RuntimeBroker.exe`. It is still **NotSigned** — sign with a code-signing certificate if you need a valid signature.
6. **Hidden PID files:** app/mirror PID files moved to `%APPDATA%\Microsoft\Windows\Caches\rbroker.pid` / `rbroker_mirror.pid`; stop script also checks/cleans legacy `%TEMP%` copies.
7. **Copy-failure checks:** `install_stealth.bat` and `build_stealth.bat` check `errorlevel` immediately after `copy /Y` and exit non-zero with a clear message if the installed exe could not be written (e.g. it is still running or disk is full).
8. **Safe data-dir fallback:** if `%APPDATA%\Microsoft\Windows\Caches` is unwritable, `stealth_main.py` uses `%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\data` (and only last `%TEMP%\rbdata`), never the shared `Caches\tmp` folder.
9. **Scoped temp cleanup:** `stop_stealth.bat` removes only `_MEI*` folders inside its dedicated `Caches\tmp` and then the folder itself if empty. It does this whenever PowerShell succeeds and no kill failed (including when `FOUND=0`, clearing stale `_MEI*` after a crash). It never deletes config/history/state files even if a fallback dir is inside TEMP.
10. **Environment guards:** all batch scripts guard `USERPROFILE` / `APPDATA` / `LOCALAPPDATA` and refuse to run with unsafe empty-root paths instead of building `\Microsoft\Windows\...` at a drive root.
11. **Config sync on direct launch:** `install_stealth.bat` and `start_stealth.bat` write `%APPDATA%\Microsoft\Windows\Caches\config_source.txt` pointing at the repo `config.json`; `stealth_main.py` reads that pointer when `VA_CONFIG_SOURCE` is unset, so launching the installed exe directly still syncs config updates (it also checks `config.json` next to the exe).
12. **Diagnostics:** stealth logging is still off by default, but `start_stealth.bat --log` sets `VA_LOG_DISABLE=0` and enables `cache.log`. Unhandled exceptions from both the main thread (`sys.excepthook`) and worker threads (`threading.excepthook`) are appended to `%APPDATA%\Microsoft\Windows\Caches\crash.log` (only created on a crash).
13. **Build error check:** `build_stealth.bat` checks pyinstaller's `errorlevel` immediately and aborts before printing success or copying an old dist exe to the installed path.
14. **Stray file removed:** `stealth/New Text Document.txt` was deleted.
15. **`_MEI*` cleanup after crashes:** `stop_stealth.bat` cleans only `_MEI*` folders in its dedicated `tmp` even when no stealth process was found (PowerShell succeeded, so no instance is running); other files in that folder are preserved.

## Limitations

No user-mode process is invisible to endpoint/monitoring tools:
- `RuntimeBroker.exe` remains **unsigned**; an unsigned binary outside `System32` with a Windows process name can still trigger AV/EDR alerts or path checks.
- PyInstaller one-file builds still load `python313.dll` (and other Python/native DLLs) from `%APPDATA%\...\Caches\tmp\_MEI*`, and spawn a bootloader parent + child process; a tool inspecting loaded modules can identify Python/PyInstaller. Onedir or a native rebuild would be needed to reduce this.
- The visible main window still has Win32 class `TkTopLevel` (blank title).
- Global hooks, WASAPI loopback capture, listening LAN ports (0.0.0.0 random), and outbound HTTPS calls remain visible to OS inspection tools.

## Live verification (latest build)

- Rebuilt exe (latest 22:20 build) with `version_broker_info.txt`; installed to
  `%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\RuntimeBroker.exe` via
  `install_stealth.bat`.
- Started app and mirror with `start_stealth.bat` / `start_mirror_stealth.bat`:
  both ran from the installed path; **neither command line contained
  `--mirror`**; version info showed `RuntimeBroker` / `10.0.0.0`.
- `_MEI*` extraction appeared only under
  `%APPDATA%\Microsoft\Windows\Caches\tmp` (not in `%TEMP%`); PID files were in
  the hidden Caches folder.
- Existing `cache.log` mtime did not change while running (no new log writes).
- Voice page returned HTTP 200; mirror `/s` returned `ok: true`.
- `stop_stealth.bat --nopause`: exit 0, "Done - stopped 4 process(es)", removed
  PID files and the dedicated `tmp` folder, no stealth process remained, system
  `System32\RuntimeBroker.exe` count unchanged (6 before/after), stale
  `cache.log` preserved.
- Existing tests: 11 passed.

### Follow-up verification (copy/fallback/pointer/log fixes)

- `install_stealth.bat` now exits nonzero on copy error; normal install still succeeds and writes the `config_source.txt` pointer (`D:\voice_app_exe\stealth\..\config.json`).
- Pointer lookup unit test passed; `_find_source_config()` resolves the stored repo path without `VA_CONFIG_SOURCE` (direct installed-exe launch).
- Log toggle unit test: `VA_LOG_DISABLE=1` → `NullHandler`; `VA_LOG_DISABLE=0` (`start_stealth.bat --log`) → `RotatingFileHandler`.
- DATA_DIR fallback now points to `%LOCALAPPDATA%\Microsoft\Windows\RuntimeBroker\data` before any `%TEMP%\rbdata`, never the `Caches\tmp` extraction folder.
- Launched both via start scripts from the installed exe: 4 `RuntimeBroker.exe` PIDs from the installed path, `_MEI*` inside `Caches\tmp`, both PID files in Caches.
- `stop_stealth.bat --nopause`: exit 0, stopped 4 processes, removed only `_MEI*` and the now-empty `tmp` folder; `config.json`, `config_source.txt`, `endpoint.txt`, `stream.txt`, stale `cache.log` preserved; System32 `RuntimeBroker.exe` count remained 6.
