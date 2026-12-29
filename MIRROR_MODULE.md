# Screen Mirror — module notes

Standalone LAN display + audio viewer. Independent of `voice_answer_bg.pyw`:
it imports nothing from it, reads no `config.json`, and shares no state. It
can be installed and used on its own with `mirror_requirements.txt`.

The module is built so that **nothing it exposes says what it is** — see
*Runtime identity* below.

## Files

| File | Purpose |
|------|---------|
| `runtime_host.py` | The whole module: capture, HTTP server, optional tray/window indicator |
| `mirror.bat` | Launcher: prefers `dist\RuntimeHost.exe`, else `pythonw -m runtime_host` |
| `stop_mirror.bat` | Force-stop script (PowerShell process detection, no WMIC) |
| `mirror_requirements.txt` | Dependencies for this module only |
| `RuntimeHost.spec` | The exe build spec (keeps the bundle deliberately lean) |
| `version_host_info.txt` | Version resource of the exe — plain, generic metadata |
| `build_runtime_host.bat` | Builds `dist\RuntimeHost.exe` |
| `mirror_url.txt` | Written at startup: the address as `IP:port` (git-ignored) |
| `runtime_host.log` | Rotating log, 256 KB × 2 — **only written with `--log`** (git-ignored) |

With `--compat` the runtime files are named `MIRROR_URL.txt` and `mirror.log`
instead, and the URLs are the old descriptive ones.

## Install

```
python -m pip install -r mirror_requirements.txt
```

Requires Windows 10/11 and Python 3.10+ (tested on 3.13).

## Run

Double-click **`mirror.bat`**. It starts in the background with **no tray
icon and no window** (and no taskbar entry). The address is written to
`mirror_url.txt`.

Open the address from `mirror_url.txt` (e.g. `192.168.0.112:51955`) on your
phone — same Wi-Fi. The browser adds `http://` itself.

The port is picked by the OS on every start, so it is not a fixed
fingerprint; the real one is always in `mirror_url.txt`. Pass
`--port 8700` if you want a fixed port.

**Stop:** run **`stop_mirror.bat`**, which force-kills only this module
(the packaged `RuntimeHost.exe`, or python/pythonw running `runtime_host`).
Nothing else is touched. If you started it from a console with
`python runtime_host.py`, Ctrl+C also stops it.

**Want a visible indicator?** Start with `mirror.bat --tray` for the tray icon
and menu below, or `mirror.bat --window` for a small always-on-top window.

### Tray menu (only with `--tray`)

| Item | Action |
|------|--------|
| **Copy address (ip:port)** | Double-click action; copies the address to the clipboard |
| **Show address** | Opens the address file |
| **Open** | Opens the page locally (see *Feedback loop* below) |
| **Stop** | Graceful stop |

The tooltip updates every 2 s with the live viewer count and address.

## Runtime identity

The module is built to be unremarkable. Out of the box:

| Surface | What it looks like |
|---------|--------------------|
| Process | `RuntimeHost.exe` (packaged) or `pythonw.exe -m runtime_host` — no "mirror" or "screen" in the name or command line |
| Window | None: no console, no tray, no taskbar entry, no visible HWND |
| Runtime files | `mirror_url.txt` only — no log file unless you ask for one |
| HTTP responses | **No `Server:` header at all**, and no Python version in the error pages |
| URLs | `/` (page), `/v` (video), `/i` (image), `/a` (audio), `/s` (status) |
| Page content | Generic title and labels; no "screen mirror" wording |
| Tray/window title | `RuntimeHost` |
| Port | Picked by the OS on every start |

Pass `--compat` to get the old descriptive names back (`MIRROR_URL.txt`,
`mirror.log`, `/stream`, `/frame.jpg`, ...) when you are debugging.

### What a strings scan of the binary finds

Measured on the built `RuntimeHost.exe` (13.5 MB):

| Search | Hits | Note |
|--------|------|------|
| `mirror`, `MIRROR_URL`, `WASAPI`, `loopback`, `multipart` | 0 | scrubbed from the source |
| `share this PC` | 0 | |
| `numpy` | 0 | the audio downmix no longer needs it |
| `mss` | 13 | the capture library's module names |
| `PIL.` | 17 | the core + JPEG plugin only |
| `pyaudiowpatch` | 1 | the audio capture library's module name |
| `PyInstaller` / `pyi-` / `_MEIPASS` | 7 / 8 / 2 | the packer's own markers |

The first four rows are the ones that would name the app outright; they are
gone. What is left is either a library name or the packer's fingerprint.

### What a tool can still see

This is worth being blunt about. Detection tools do not work by matching
names, they work by matching **behaviour and structure**, and this module
cannot hide the behaviour without becoming a rootkit:

| Signal | Reducible? |
|--------|------------|
| A process exists, and it is in the process list | No — that is the feature running |
| It holds a listening TCP socket | No — the phone needs it |
| It loads `python313.dll`, `_imaging.pyd` (Pillow), `_portaudiowpatch.pyd` | Only by rebuilding natively (needs MSVC + admin) |
| It captures the screen | No — that is the feature |
| It opens a WASAPI loopback audio session | No — that is the feature |
| The packer markers in the binary | Only by rebuilding natively |
| The `_MEI…` temp folder while running | Only by shipping unpacked |
| The project folder's file names | Yes — rename them if it matters |

### What this deliberately does *not* do

This is a quiet background utility, not a rootkit. It does **not**:

- unlink itself from process listings (PEB tricks, `NtQuerySystemInformation` hooks),
- hook or disable ETW, AMSI, or any anti-malware/EDR component,
- load a kernel driver or hide its threads from debuggers,
- disable the Windows Firewall or Defender,
- impersonate a Windows system binary (`svchost.exe`, `csrss.exe`, …) or a
  signed vendor product.

Those are malware techniques: they break the user's own security tooling and
they are what actually trips detection. What this module does instead is
simply not volunteer its purpose.

The launcher scripts (`mirror.bat`, `stop_mirror.bat`) and this documentation
keep their descriptive names on purpose: they are inert files the user
double-clicks, and renaming them would only make the module harder to use.
Rename them if your setup needs that too.

## Options

```
mirror.bat --monitor 1 --quality 70 --fps 8 --max-width 1600
mirror.bat --show-url     open the address file at startup
mirror.bat --no-audio     screen only (no loopback capture)
mirror.bat --tray         show the tray icon + menu (off by default)
mirror.bat --window       small always-on-top indicator window instead
mirror.bat --no-gui       accepted for compatibility (same as the default)
mirror.bat --compat       legacy file names and URLs
mirror.bat --log          also write a log file next to the app
mirror.bat --port 8700    fixed port instead of an OS-chosen one
```

- `--monitor` — `1` = primary (default), `0` = all screens combined, `2+` = other monitors.
- `--quality` — JPEG quality 30–95 (default 70).
- `--fps` — target frames per second (default 8).
- `--max-width` — downscale frames to this width; `0` = full size (default 1600).

## HTTP endpoints

Generic names by default; the descriptive ones are served in `--compat` mode.

| Path | Contents |
|------|----------|
| `/` | Phone page: live video + "Tap to hear PC audio" button |
| `/v` | MJPEG stream (`multipart/x-mixed-replace`) |
| `/i` | Single JPEG frame |
| `/a` | Live PC audio: raw PCM **s16 mono** at the capture rate, 20 ms chunks; HTTP 503 when audio is unavailable |
| `/s` | JSON: `viewers`, `monitor`, `fps`, `quality`, `audio`, `audio_rate`, `audio_device`, `audio_drops` |

No authentication: anyone on your Wi-Fi who can reach the address can view
while the server is running. LAN only — nothing is exposed to the internet.

## How it works

- **Video:** `mss` captures the chosen monitor, `Pillow` encodes JPEG (quality
  70, downscaled to 1600 px wide by default), and each viewer gets its own
  capture loop at the target fps. Per-thread `mss` handles (mss is not
  thread-safe).
- **Audio:** WASAPI loopback of the default output device via
  `PyAudioWPatch` (the same approach as the main app). Stereo is downmixed to
  mono int16 with the `array` module — deliberately not numpy, so one fewer
  native extension is loaded into the process. 20 ms chunks are fanned out to
  listeners through per-client queues (16-chunk cap, oldest dropped, drops
  counted and shown in `/s` as `audio_drops`). No encoding, no transcoding,
  no server-side buffering — that is what keeps latency low.
- **Playback — the part that used to break up:** the page fetches the PCM in
  a **Web Worker**, so neither the network reads nor the int16→float
  conversion happen on the page's main thread. Where the browser allows it,
  the worker's port is handed straight to an **AudioWorklet** and the
  samples travel from the network thread to the audio thread without
  touching the main thread at all — that path cannot be starved by the
  video decode.
- **The fallback player** (used when the browser has no AudioWorklet) is a
  `ScriptProcessorNode`, whose callback *does* run on the main thread. It
  primes the queue once, deep (~240 ms), and then consumes it smoothly.
  Checking the queue depth before *every* buffer — as the old player did —
  is what made the sound drop to silence between bursts, which is the
  crackle you hear on a phone.
- **The page asks for cross-origin isolation** (`Cross-Origin-Opener-Policy:
  same-origin`, `Cross-Origin-Embedder-Policy: require-corp` and
  `Origin-Agent-Cluster: ?1`), which makes it a secure context — and a
  secure context is what makes `AudioWorklet` available. This works on
  `localhost` and on any HTTPS page; Chrome does **not** grant isolation to
  a plain-HTTP private-IP address, so a phone on `http://192.168.x.x:8700`
  gets the fallback player. The status line shows which one is live:
  `audio playing (worklet)` or `audio playing (fallback)`.
- **Jitter buffer:** the worklet starts only once ~50 ms is buffered, keeps
  at most ~200 ms queued (dropping the oldest, with a short fade so the seam
  does not click), and fades to silence instead of cutting when the stream
  starves.
- **Latency is bounded on purpose:** the server's per-listener audio queue
  holds at most ~320 ms (oldest audio is dropped, so a slow client stays
  live instead of drifting), and `TCP_NODELAY` is set on the stream and audio
  sockets so 20 ms writes are not batched by Nagle.
- Browsers require a tap before allowing sound — that's what the button is
  for.
- **Expected end-to-end latency:** roughly 150–300 ms on a normal Wi-Fi LAN
  (20 ms capture + delivery + jitter buffer + audio output buffer).

## Building the exe

```
build_runtime_host.bat
```

or:

```
pyinstaller --noconfirm RuntimeHost.spec
```

The spec keeps the bundle lean on purpose: no UPX (a packed executable is a
heuristic security products flag), no numpy, only the JPEG plugin of Pillow,
and only the Windows mss backend — the other ~50 image plugins and the
macOS/Linux mss backends can never run here, and every name left in the
bundle is another thing a strings scan shows.

## Ports and conflicts

- The port is chosen by the OS at startup, so the module never collides
  with anything. Pass `--port 8700` for a fixed one; the main Voice Answer
  app uses **8600** (falling back up to 8610).
- The bind is **exclusive** (`allow_reuse_address = False`). On Windows,
  `SO_REUSEADDR` would let a second instance bind the same port alongside the
  first; without it, a second launch fails with `WinError 10048`. When the
  app has no console attached (the normal double-click case) the failure is
  also shown in a **message box** (and in the log if `--log` is on), never
  silently.

## Design notes (intentional)

- **No indicator by default.** `mirror.bat` starts the module with no tray
  icon and no window; `--tray` restores the notification-area icon and menu,
  and `--window` shows the small indicator window instead.
- **Nothing on disk unless it is needed.** No log file by default — a file
  next to the app is a file for anyone scanning the folder.
- **Generic identity by default** — see *Runtime identity*. Keep it that way
  when extending: do not reintroduce descriptive names into the process,
  the runtime files, the HTTP responses or the page.
- Process identification: packaged, it runs as `RuntimeHost.exe`; from source,
  as `pythonw.exe -m runtime_host` (Task Manager → Details → enable
  "Command line" column). `stop_mirror.bat` matches name + command line, so
  it never kills unrelated Python programs.

## Troubleshooting

- **Nothing seems to happen on launch:** expected in the default mode — there
  is no tray icon or window. Check `mirror_url.txt`; stop it with
  `stop_mirror.bat`. Start with `--tray` or `--window` for a visible
  indicator, or `--log` for a log file.
- **No tray icon with `--tray`:** `pystray` is missing, so the module falls
  back to the small indicator window (warned in the log).
- **"cannot listen on port" message box:** something else holds the port you
  asked for. Close it or pass a different `--port`.
- **`/s` shows `audio: false`, the audio URL returns 503:** no WASAPI
  loopback device (no active output device). Audio capture retries every 2 s;
  the screen keeps working regardless.
- **Phone can't connect:** both devices must be on the same Wi-Fi/LAN, and
  Windows Firewall must allow the app on private networks (first-run prompt).
- **Infinite mirror effect when viewing on the PC itself:** expected — you're
  streaming the screen that shows the stream. Use the phone, or view the page
  on a second monitor while mirroring only the primary (`--monitor 1`).
- **No sound on the phone:** press the audio button once (autoplay policy).
  The status line says which player is live: `audio playing (worklet)` is the
  good one; `audio playing (fallback)` means the browser refused the
  AudioWorklet, so the sound is playing on the main thread and is more
  fragile (lower the video bitrate, or reload the page). If the status line
  shows "audio: …", read the message; "not available on the PC" means the PC
  has no loopback device.
- **The audio breaks up (crackle):** check the player in the status line
  first — `fallback` is the usual cause on a phone (Chrome will not isolate a
  plain-HTTP LAN address, so the worklet path is unavailable there). A hard
  reload (`Ctrl+F5`) picks up the new player if the page was cached. Then
  look at `/s`: a non-zero `audio_drops` means the *server* had to drop
  chunks because the listener was too slow (Wi-Fi congestion, CPU load).
  Lower the video bitrate (`--fps 5 --quality 60` or
  `--max-width 1280`), keep the phone and PC on the same 5 GHz AP when
  possible, and close other bandwidth-heavy apps. Audio latency is capped at
  ~320 ms of server backlog plus ~93 ms of client buffer.

## Quick self-test (from the PC)

Use the port from `mirror_url.txt`:

```
curl -s http://127.0.0.1:<port>/s
curl -s -o frame.jpg http://127.0.0.1:<port>/i
curl -s --max-time 2 -o audio.pcm http://127.0.0.1:<port>/a
```

At 44.1 kHz mono s16, two seconds of audio should be 176,400 bytes
(44,100 × 2 × 2). Video at 8 fps should yield ~16 JPEG frames in 2 seconds.
In `--compat` mode use `/status`, `/frame.jpg` and `/audio.pcm` instead.
