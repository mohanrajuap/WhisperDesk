# Screen Mirror — module notes

Standalone LAN screen + audio viewer. Independent of `voice_answer_bg.pyw`:
it imports nothing from it, reads no `config.json`, and shares no state. It
can be installed and used on its own with `mirror_requirements.txt`.

## Files

| File | Purpose |
|------|---------|
| `mirror_server.pyw` | The whole module: capture, HTTP server, optional tray/window indicator |
| `mirror.bat` | Launcher (`pythonw mirror_server.pyw`, passes arguments) |
| `stop_mirror.bat` | Force-stop script (PowerShell process detection, no WMIC) |
| `mirror_requirements.txt` | Dependencies for this module only |
| `MIRROR_URL.txt` | Written at startup: the address as `IP:port` (git-ignored) |
| `mirror.log` | Rotating log, 256 KB × 2 (git-ignored) |

## Install

```
python -m pip install -r mirror_requirements.txt
```

Requires Windows 10/11 and Python 3.10+ (tested on 3.13).

## Run

Double-click **`mirror.bat`**. It starts in the background with **no tray
icon and no window** (and no taskbar entry). The address is written to
`MIRROR_URL.txt`.

Open the address from `MIRROR_URL.txt` (e.g. `192.168.0.112:8700`) on your
phone — same Wi-Fi. The browser adds `http://` itself.

**Stop:** run **`stop_mirror.bat`**, which force-kills only this module
(matches python/pythonw running `mirror_server.pyw`; nothing else is touched).
If you started it from a console with `python mirror_server.pyw`, Ctrl+C also
stops it.

**Want a visible indicator?** Start with `mirror.bat --tray` for the tray icon
and menu below, or `mirror.bat --window` for a small always-on-top window.

### Tray menu (only with `--tray`)

| Item | Action |
|------|--------|
| **Copy address (ip:port)** | Double-click action; copies the address to the clipboard |
| **Show URL in Notepad** | Opens `MIRROR_URL.txt` |
| **Open in this PC's browser** | Opens the page locally (see *Feedback loop* below) |
| **Stop sharing** | Graceful stop |

The tooltip updates every 2 s with the live viewer count and address.

## Options

```
mirror.bat --port 8700 --monitor 1 --quality 70 --fps 8 --max-width 1600
mirror.bat --show-url     open MIRROR_URL.txt in Notepad at startup
mirror.bat --no-audio     screen only (no loopback capture)
mirror.bat --tray         show the tray icon + menu (off by default)
mirror.bat --window       small always-on-top indicator window instead
mirror.bat --no-gui       accepted for compatibility (same as the default)
```

- `--monitor` — `1` = primary (default), `0` = all screens combined, `2+` = other monitors.
- `--quality` — JPEG quality 30–95 (default 70).
- `--fps` — target frames per second (default 8).
- `--max-width` — downscale frames to this width; `0` = full size (default 1600).

## HTTP endpoints

| Path | Contents |
|------|----------|
| `/` | Phone page: live video + "Tap to hear PC audio" button |
| `/stream` | MJPEG stream (`multipart/x-mixed-replace`) |
| `/frame.jpg` | Single JPEG frame |
| `/audio.pcm` | Live PC audio: raw PCM **s16 mono** at the capture rate, 20 ms chunks; HTTP 503 when audio is unavailable |
| `/status` | JSON: `viewers`, `monitor`, `fps`, `quality`, `audio`, `audio_rate`, `audio_device` |

No authentication: anyone on your Wi-Fi who can reach the address can view
while the server is running. LAN only — nothing is exposed to the internet.

## How it works

- **Video:** `mss` captures the chosen monitor, `Pillow` encodes JPEG (quality
  70, downscaled to 1600 px wide by default), and each viewer gets its own
  capture loop at the target fps. Per-thread `mss` handles (mss is not
  thread-safe).
- **Audio:** WASAPI loopback of the default output device via
  `PyAudioWPatch` (the same approach as the main app). Stereo is downmixed to
  mono int16 with numpy. 20 ms chunks are fanned out to listeners through
  per-client queues (60-chunk safety cap, oldest dropped). No encoding, no
  transcoding, no server-side buffering — that is what keeps latency low.
- **Playback:** the page uses an `AudioWorklet` (`PCMPlayer`) fed by
  `fetch()` on `/audio.pcm`. The worklet keeps a 2–5 chunk jitter buffer
  (~40–100 ms) and drops the oldest audio if the queue grows, so latency
  stays bounded instead of drifting.
- **Plain-HTTP LAN pages are not secure contexts**, and `AudioWorklet` is
  only available in secure contexts (localhost/HTTPS). On the phone, which
  opens `http://<ip>:8700`, playback automatically falls back to a
  `ScriptProcessorNode` (deprecated but works everywhere; 4096-frame buffer,
  ~93 ms, primed with a few chunks so video decoding on the phone's main
  thread can't starve the audio). No configuration needed — the page picks
  the right player.
- **Latency is bounded on purpose:** the server's per-listener audio queue
  holds at most ~240 ms (oldest audio is dropped, so a slow client stays
  live instead of drifting), and `TCP_NODELAY` is set on the stream and audio
  sockets so 20 ms writes are not batched by Nagle.
- Browsers require a tap before allowing sound — that's what the button is
  for.
- **Expected end-to-end latency:** roughly 100–250 ms on a normal Wi-Fi LAN
  (20 ms capture + delivery + jitter buffer + audio output buffer).

## Ports and conflicts

- Mirror: **8700** by default; Voice Answer (main app) uses **8600**
  (falling back up to 8610), so the two never collide.
- The bind is **exclusive** (`allow_reuse_address = False`). On Windows,
  `SO_REUSEADDR` would let a second instance bind the same port alongside the
  first; without it, a second launch fails with `WinError 10048`. Under
  pythonw the failure is also shown in a **message box** (and in
  `mirror.log`), never silently.

## Design notes (intentional)

- **No indicator by default.** `mirror.bat` starts the module with no tray
  icon and no window; `--tray` restores the notification-area icon and menu,
  and `--window` shows the small indicator window instead. In every mode the
  module stays a plainly named process (`pythonw.exe`, normal log, no
  screen-capture exclusion, no hiding from monitoring or screen-share tools).
  Keep it that way when extending.
- Process identification: it runs as `pythonw.exe` with command line
  `pythonw  mirror_server.pyw` (Task Manager → Details → enable "Command
  line" column). `stop_mirror.bat` matches name + command line, so it never
  kills unrelated Python programs.

## Troubleshooting

- **Nothing seems to happen on launch:** expected in the default mode — there
  is no tray icon or window. Check `mirror.log` and `MIRROR_URL.txt`; stop it
  with `stop_mirror.bat`. Start with `--tray` or `--window` for a visible
  indicator.
- **No tray icon with `--tray`:** `pystray` is missing, so the module falls
  back to the small indicator window (warned in the log).
- **"cannot listen on port 8700" message box:** something else holds the
  port. Close it or pass `--port 8701` (remember the new address goes to
  `MIRROR_URL.txt`).
- **`/status` shows `audio: false`, `/audio.pcm` returns 503:** no WASAPI
  loopback device (no active output device). Audio capture retries every 2 s;
  the screen keeps working regardless.
- **Phone can't connect:** both devices must be on the same Wi-Fi/LAN, and
  Windows Firewall must allow Python on private networks (first-run prompt).
- **Infinite mirror effect when viewing on the PC itself:** expected — you're
  streaming the screen that shows the stream. Use the phone, or view the page
  on a second monitor while mirroring only the primary (`--monitor 1`).
- **No sound on the phone:** press the audio button once (autoplay policy).
  The page chooses the player automatically — AudioWorklet on
  localhost/HTTPS, ScriptProcessorNode on plain-HTTP LAN addresses (a phone
  always gets the latter). If the status line shows "audio: …", read the
  message; "not available on the PC" means the PC has no loopback device.
- **Crackle / lagging audio:** the common causes are Wi-Fi congestion and
  CPU load. Lower the video bitrate (`--fps 5 --quality 60` or
  `--max-width 1280`), keep the phone and PC on the same 5 GHz AP when
  possible, and close other bandwidth-heavy apps. Audio latency is capped at
  ~240 ms of server backlog plus ~93 ms of client buffer.

## Quick self-test (from the PC)

```
curl -s http://127.0.0.1:8700/status
curl -s -o frame.jpg http://127.0.0.1:8700/frame.jpg
curl -s --max-time 2 -o audio.pcm http://127.0.0.1:8700/audio.pcm
```

At 44.1 kHz mono s16, two seconds of audio should be 176,400 bytes
(44,100 × 2 × 2). Video at 8 fps should yield ~16 JPEG frames in 2 seconds.
