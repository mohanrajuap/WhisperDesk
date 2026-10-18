"""Screen Mirror - a standalone LAN screen + audio viewer.

An independent module: it does not import or modify voice_answer_bg.pyw and
shares nothing with it. Launch with mirror.bat (or `python mirror_server.pyw`
to keep a console).

By default there is no tray icon and no window: the server runs quietly in
the background and writes the address to MIRROR_URL.txt. Stop it with
stop_mirror.bat, or press Ctrl+C if it was started from a console. Pass
--tray for the old tray icon (address, viewer count, Stop menu), or --window
for the always-on-top indicator window.

Even without an indicator this is a plainly named process doing a plainly
named thing: ordinary pythonw.exe, normal log, and no attempt to hide from
monitoring or screen-share software.

What it serves (on your Wi-Fi only):
    /            page with a live view of the chosen monitor + audio button
    /stream      MJPEG stream (multipart/x-mixed-replace)
    /frame.jpg   a single JPEG frame
    /audio.pcm   live PC audio: raw PCM s16 mono at the capture rate
    /status      small JSON status blob

The address is just IP:port - written to MIRROR_URL.txt as e.g.
192.168.0.112:8700 - so you can type it on the phone directly. Anyone on
your Wi-Fi who can reach that address can view the screen while the tray
icon is showing; nothing is exposed outside your local network.
"""

import argparse
import io
import json
import logging
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler

import mss
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "mirror.log")
URL_PATH = os.path.join(HERE, "MIRROR_URL.txt")

log = logging.getLogger("mirror")

# Set in main(); the request handler reads them.
MIRROR = None
AUDIO = None

# mss capture handles are per thread; each streaming client gets its own.
_tls = threading.local()


def _local_sct():
    sct = getattr(_tls, "sct", None)
    if sct is None:
        sct = mss.MSS()
        _tls.sct = sct
    return sct


def lan_ip():
    """Best-effort local IP (no traffic is sent - UDP connect just picks a route)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class Mirror:
    def __init__(self, monitor=1, quality=70, fps=8.0, max_width=1600):
        self.monitor = monitor
        self.quality = quality
        self.fps = max(0.5, fps)
        self.max_width = max_width
        self.stop = threading.Event()
        self._viewers = 0
        self._lock = threading.Lock()

    def viewer_joined(self):
        with self._lock:
            self._viewers += 1

    def viewer_left(self):
        with self._lock:
            self._viewers = max(0, self._viewers - 1)

    @property
    def viewers(self):
        with self._lock:
            return self._viewers

    def grab_jpeg(self):
        sct = _local_sct()
        shot = sct.grab(sct.monitors[self.monitor])
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        if self.max_width and img.width > self.max_width:
            h = max(1, round(img.height * self.max_width / img.width))
            img = img.resize((self.max_width, h), Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=self.quality)
        return buf.getvalue()


class AudioBroadcaster:
    """Capture the PC's system audio (WASAPI loopback) and fan it out to
    connected listeners as 20 ms mono int16 PCM chunks. No encoding, no
    buffering beyond the capture chunk - this is what keeps it low-latency."""

    CHUNK_SECS = 0.02

    def __init__(self):
        self.rate = 48000
        self.device = ""
        self.available = False
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._clients = set()
        self._warned = False

    def start(self):
        threading.Thread(target=self._run, daemon=True,
                         name="mirror-audio").start()

    def register(self):
        # Bounded backlog (~12 x 20 ms): a slow client drops the oldest audio
        # and stays live instead of drifting a second behind.
        q = queue.Queue(maxsize=12)
        with self._lock:
            self._clients.add(q)
        return q

    def unregister(self, q):
        with self._lock:
            self._clients.discard(q)

    def _broadcast(self, pcm):
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(pcm)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(pcm)
                except Exception:  # noqa: BLE001
                    pass

    def _run(self):
        try:
            import pyaudiowpatch as pyaudio
            import numpy as np
        except ImportError:
            log.warning("audio disabled: PyAudioWPatch / numpy not installed")
            return
        while not self.stop.is_set():
            pa = None
            stream = None
            try:
                pa = pyaudio.PyAudio()
                wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
                default_out = pa.get_device_info_by_index(
                    wasapi["defaultOutputDevice"])
                dev = None
                for info in pa.get_loopback_device_info_generator():
                    if default_out["name"] in info["name"]:
                        dev = info
                        break
                if dev is None:
                    for info in pa.get_loopback_device_info_generator():
                        dev = info
                        break
                if dev is None:
                    raise RuntimeError("no WASAPI loopback device found")
                rate = int(dev["defaultSampleRate"])
                channels = int(dev["maxInputChannels"]) or 2
                # Prefer 48 kHz (what phone audio hardware runs at) so the
                # stream plays at its native rate; WASAPI shared mode
                # resamples. Fall back to the device's own rate.
                try:
                    want = 48000
                    frames = max(64, int(want * self.CHUNK_SECS))
                    stream = pa.open(format=pyaudio.paInt16, channels=channels,
                                     rate=want, input=True,
                                     input_device_index=dev["index"],
                                     frames_per_buffer=frames)
                    rate = want
                except Exception:  # noqa: BLE001
                    frames = max(64, int(rate * self.CHUNK_SECS))
                    stream = pa.open(format=pyaudio.paInt16, channels=channels,
                                     rate=rate, input=True,
                                     input_device_index=dev["index"],
                                     frames_per_buffer=frames)
                with self._lock:
                    self.rate = rate
                    self.device = dev["name"]
                    self.available = True
                self._warned = False
                log.info("audio capture: %s (%d Hz, %d ch -> mono)",
                         dev["name"], rate, channels)
                while not self.stop.is_set():
                    raw = stream.read(frames, exception_on_overflow=False)
                    if channels > 1:
                        a = np.frombuffer(raw, dtype=np.int16)
                        n = (a.size // channels) * channels
                        a = (a[:n].reshape(-1, channels).astype(np.int32)
                             .sum(axis=1) // channels)
                        pcm = a.astype(np.int16).tobytes()
                    else:
                        pcm = raw
                    self._broadcast(pcm)
            except Exception as exc:  # noqa: BLE001
                if not self._warned:
                    log.warning("audio capture error: %s (will keep retrying)",
                                exc)
                    self._warned = True
                with self._lock:
                    self.available = False
                self.stop.wait(2.0)
            finally:
                try:
                    if stream is not None:
                        stream.stop_stream()
                        stream.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    if pa is not None:
                        pa.terminate()
                except Exception:  # noqa: BLE001
                    pass


PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Screen Mirror</title>
<style>
:root { color-scheme: dark; }
body { margin:0; background:#0b0e14; color:#dfe6f2; font:14px/1.4 system-ui, "Segoe UI", sans-serif; }
header { display:flex; gap:10px; align-items:center; padding:10px 14px; background:#121826; position:sticky; top:0; z-index:1; }
.dot { width:10px; height:10px; border-radius:50%; background:#e5484d; box-shadow:0 0 8px #e5484d; }
.muted { color:#8b99b0; font-size:12px; margin-left:auto; }
#bar { display:flex; gap:10px; align-items:center; padding:8px 14px; background:#0e1420; }
#abtn { background:#1d283c; color:#dfe6f2; border:1px solid #2b3a55; border-radius:8px; padding:8px 14px; font:inherit; }
#abtn:active { background:#26344c; }
#astat { color:#8b99b0; font-size:12px; }
img { display:block; width:100%; height:auto; background:#000; }
footer { padding:8px 14px; color:#8b99b0; font-size:12px; }
a { color:#7fb8ff; }
</style></head>
<body>
<header><span class="dot"></span><b>Screen Mirror</b>
<span class="muted">live view + PC audio</span></header>
<div id="bar"><button id="abtn">Tap to hear PC audio</button><span id="astat">audio off</span></div>
<img id="view" src="/stream" alt="Shared screen">
<footer>If the image stops updating, <a href="/stream">reload the stream</a>
or <a href="/frame.jpg">open a single frame</a>.</footer>
<script>
const btn = document.getElementById('abtn');
const st = document.getElementById('astat');
let running = false, ctx = null, reader = null, node = null;

const WORKLET = `
class PCMPlayer extends AudioWorkletProcessor {
  constructor() {
    super(); this.q = []; this.cur = null; this.i = 0; this.primed = false;
    this.port.onmessage = (e) => {
      this.q.push(e.data);
      while (this.q.length > 5) this.q.shift();
    };
  }
  process(inputs, outputs) {
    const out = outputs[0][0];
    for (let k = 0; k < out.length; k++) {
      if (!this.primed) {
        if (this.q.length < 2) { out[k] = 0; continue; }
        this.primed = true;
      }
      if (!this.cur || this.i >= this.cur.length) {
        this.cur = this.q.shift() || null; this.i = 0;
        if (!this.cur) { out[k] = 0; this.primed = false; continue; }
      }
      out[k] = this.cur[this.i++];
    }
    return true;
  }
}
registerProcessor('pcm-player', PCMPlayer);
`;

function setUI(on, text) {
  btn.textContent = on ? 'Mute audio' : 'Tap to hear PC audio';
  st.textContent = text;
}

async function startAudio() {
  const info = await (await fetch('/status', {cache: 'no-store'})).json();
  if (!info.audio) throw new Error('not available on the PC');
  ctx = new AudioContext({sampleRate: info.audio_rate});
  await ctx.resume();
  let feed;
  if (ctx.audioWorklet) {
    const moduleUrl = URL.createObjectURL(new Blob([WORKLET], {type: 'application/javascript'}));
    await ctx.audioWorklet.addModule(moduleUrl);
    node = new AudioWorkletNode(ctx, 'pcm-player', {outputChannelCount: [1]});
    node.connect(ctx.destination);
    feed = (f32) => node.port.postMessage(f32, [f32.buffer]);
  } else {
    // AudioWorklet is unavailable on non-secure origins (plain http:// on the
    // LAN). ScriptProcessorNode works everywhere - deprecated, but fine here.
    node = ctx.createScriptProcessor(4096, 1, 1);
    const chunks = [];
    let readAt = 0;
    node.onaudioprocess = (e) => {
      const out = e.outputBuffer.getChannelData(0);
      // Wait for a few chunks before starting: the phone main thread also
      // decodes the video, so a little slack prevents underrun crackle.
      if (chunks.length < 3) { out.fill(0); return; }
      let k = 0;
      while (k < out.length && chunks.length) {
        const c = chunks[0];
        const take = Math.min(out.length - k, c.length - readAt);
        out.set(c.subarray(readAt, readAt + take), k);
        k += take; readAt += take;
        if (readAt >= c.length) { chunks.shift(); readAt = 0; }
      }
      if (k < out.length) out.fill(0, k);
      while (chunks.length > 8) { chunks.shift(); readAt = 0; }
    };
    node.connect(ctx.destination);
    feed = (f32) => chunks.push(f32);
  }
  const res = await fetch('/audio.pcm', {cache: 'no-store'});
  if (!res.ok || !res.body) throw new Error('not available on the PC');
  reader = res.body.getReader();
  running = true;
  setUI(true, 'audio playing');
  let leftover = null;
  while (running) {
    const {value, done} = await reader.read();
    if (done) break;
    let buf = value;
    if (leftover && leftover.length) {
      const m = new Uint8Array(leftover.length + buf.length);
      m.set(leftover); m.set(buf, leftover.length);
      buf = m;
    }
    const n = buf.length - (buf.length % 2);
    leftover = buf.length !== n ? buf.slice(n) : null;
    if (!n) continue;
    let aligned = buf;
    if (buf.byteOffset % 2 !== 0) aligned = new Uint8Array(buf);
    const pcm = new Int16Array(aligned.buffer, aligned.byteOffset, n >> 1);
    const f32 = new Float32Array(pcm.length);
    for (let i = 0; i < pcm.length; i++) f32[i] = pcm[i] / 32768;
    feed(f32);
  }
}

btn.addEventListener('click', async () => {
  if (running) {
    running = false;
    try { if (reader) reader.cancel(); } catch (e) {}
    try { if (ctx) await ctx.close(); } catch (e) {}
    reader = null; ctx = null; node = null;
    setUI(false, 'audio off');
    return;
  }
  try { await startAudio(); }
  catch (e) {
    running = false;
    setUI(false, 'audio: ' + e.message);
  }
});
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "ScreenMirror/1.0"

    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.client_address[0], fmt % args)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/stream":
            self._stream()
        elif path == "/frame.jpg":
            jpg = MIRROR.grab_jpeg()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpg)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(jpg)
        elif path == "/audio.pcm":
            self._audio()
        elif path == "/status":
            body = json.dumps({
                "ok": True,
                "viewers": MIRROR.viewers,
                "monitor": MIRROR.monitor,
                "fps": MIRROR.fps,
                "quality": MIRROR.quality,
                "audio": bool(AUDIO is not None and AUDIO.available),
                "audio_rate": AUDIO.rate if AUDIO is not None else 0,
                "audio_device": AUDIO.device if AUDIO is not None else "",
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404, "Not found")

    def _stream(self):
        # Nagle would batch small writes (adds latency and bursty frames).
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()
        peer = self.client_address[0]
        MIRROR.viewer_joined()
        log.info("viewer connected: %s (now %d)", peer, MIRROR.viewers)
        try:
            while not MIRROR.stop.is_set():
                t0 = time.time()
                try:
                    jpg = MIRROR.grab_jpeg()
                except Exception:  # noqa: BLE001 - a bad frame must not kill the stream
                    log.exception("frame grab failed")
                    time.sleep(0.2)
                    continue
                frame = (b"--frame\r\nContent-Type: image/jpeg\r\n"
                         b"Content-Length: " + str(len(jpg)).encode("ascii")
                         + b"\r\n\r\n" + jpg + b"\r\n")
                try:
                    self.wfile.write(frame)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break
                delay = 1.0 / MIRROR.fps - (time.time() - t0)
                if delay > 0:
                    time.sleep(delay)
        finally:
            MIRROR.viewer_left()
            log.info("viewer disconnected: %s (now %d)", peer, MIRROR.viewers)

    def _audio(self):
        # Small 20 ms writes must go out immediately - no Nagle batching.
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        audio = AUDIO
        if audio is None or not audio.available:
            msg = b"audio is not available (capture not started)"
            self.send_response(503)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        q = audio.register()
        peer = self.client_address[0]
        log.info("audio listener connected: %s", peer)
        try:
            while not MIRROR.stop.is_set():
                try:
                    pcm = q.get(timeout=0.5)
                except queue.Empty:
                    continue
                try:
                    self.wfile.write(pcm)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break
        finally:
            audio.unregister(q)
            log.info("audio listener disconnected: %s", peer)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second server bind the same port
    # alongside the first, so keep the bind exclusive: a second launch then
    # fails with "port in use" instead of silently coexisting.
    allow_reuse_address = False


def run_tray(mirror, addr, url, httpd, show_url=False):
    """Tray-icon indicator: nothing on the screen, but plainly visible as a
    running app (icon + menu with the address, viewer count and Stop)."""
    import pystray
    from PIL import ImageDraw

    def open_url_file(icon=None, item=None):
        try:
            subprocess.Popen(["notepad.exe", URL_PATH])
        except OSError:
            log.exception("could not open Notepad")

    def copy_url(icon=None, item=None):
        try:
            subprocess.run(["cmd", "/c", "clip"], input=addr.encode("ascii"),
                           creationflags=0x08000000, timeout=10)
            log.info("address copied to clipboard: %s", addr)
        except Exception:  # noqa: BLE001
            log.exception("clipboard copy failed")

    def open_in_browser(icon=None, item=None):
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            log.exception("could not open the browser")

    def stop(icon=None, item=None):
        mirror.stop.set()
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        if icon is not None:
            icon.stop()

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=(16, 20, 28, 255),
              outline=(229, 72, 77, 255), width=5)
    d.ellipse((22, 22, 42, 42), fill=(229, 72, 77, 255))

    icon = pystray.Icon(
        "screen_mirror", img, "Screen Mirror - ACTIVE",
        menu=pystray.Menu(
            pystray.MenuItem("Copy address (ip:port)", copy_url, default=True),
            pystray.MenuItem("Show URL in Notepad", open_url_file),
            pystray.MenuItem("Open in this PC's browser", open_in_browser),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Stop sharing", stop),
        ),
    )

    def updater():
        warned = False
        while not mirror.stop.is_set():
            try:
                icon.title = ("Screen Mirror - ACTIVE | %d viewer(s) | %s"
                              % (mirror.viewers, addr))
            except Exception:  # noqa: BLE001
                if not warned:
                    log.exception("tray title update failed")
                    warned = True
            time.sleep(2)

    if show_url:
        open_url_file()
    threading.Thread(target=updater, daemon=True,
                     name="mirror-tray-title").start()
    try:
        icon.run()
    finally:
        mirror.stop.set()
        httpd.shutdown()
        httpd.server_close()


def run_gui(mirror, url, httpd):
    import tkinter as tk

    bg, fg, muted, red = "#10141c", "#e6ebf5", "#9aa7bd", "#e5484d"

    root = tk.Tk()
    root.title("Screen Mirror - ACTIVE")
    root.configure(bg=bg)
    root.attributes("-topmost", True)
    # Keeps the window out of the taskbar and Alt-Tab (WS_EX_TOOLWINDOW).
    # The window itself stays visible on screen - it is the sharing indicator.
    root.attributes("-toolwindow", True)
    root.resizable(False, False)

    wrap = tk.Frame(root, bg=bg, padx=16, pady=14)
    wrap.pack(fill="both", expand=True)

    head = tk.Frame(wrap, bg=bg)
    head.pack(fill="x")
    tk.Label(head, text="\u25CF", fg=red, bg=bg,
             font=("Segoe UI", 16, "bold")).pack(side="left")
    tk.Label(head, text=" SCREEN MIRROR ACTIVE", fg=red, bg=bg,
             font=("Segoe UI", 12, "bold")).pack(side="left")

    tk.Label(wrap, text="This PC's screen is being shared on your Wi-Fi.",
             fg=fg, bg=bg, font=("Segoe UI", 10)).pack(anchor="w", pady=(8, 0))
    tk.Label(wrap,
             text="Anyone on your network with the link below can view it.\n"
                  "Close this window (or press Stop sharing) to end the stream.",
             fg=muted, bg=bg, font=("Segoe UI", 9), justify="left"
             ).pack(anchor="w")

    url_var = tk.StringVar(value=url)
    ent = tk.Entry(wrap, textvariable=url_var, width=54, relief="flat",
                   readonlybackground="#1a2130", fg="#9ad1ff",
                   font=("Consolas", 9))
    ent.pack(fill="x", pady=(10, 6), ipady=4)
    ent.config(state="readonly")
    ent.select_range(0, "end")

    viewers = tk.StringVar(value="Viewers: 0")
    tk.Label(wrap, textvariable=viewers, fg=fg, bg=bg,
             font=("Segoe UI", 10)).pack(anchor="w", pady=(4, 10))

    def stop():
        root.destroy()

    tk.Button(wrap, text="Stop sharing", command=stop, bg=red, fg="white",
              activebackground="#c93c41", activeforeground="white",
              relief="flat", font=("Segoe UI", 10, "bold"),
              padx=14, pady=4).pack(anchor="w")

    def tick():
        try:
            viewers.set("Viewers: %d" % mirror.viewers)
            root.after(500, tick)
        except tk.TclError:
            pass

    tick()
    root.protocol("WM_DELETE_WINDOW", root.destroy)
    try:
        root.mainloop()
    finally:
        mirror.stop.set()
        httpd.shutdown()
        httpd.server_close()


def run_console(mirror, addr, httpd):
    # Also serves as the default headless mode: under pythonw _say() is a
    # no-op, so nothing appears on screen and stop_mirror.bat is the stop path.
    _say("Screen Mirror is sharing this PC's screen on your Wi-Fi.")
    _say("Open on your phone: " + addr)
    _say("Stop with stop_mirror.bat (or Ctrl+C here).")
    try:
        while not mirror.stop.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        mirror.stop.set()
        httpd.shutdown()
        httpd.server_close()


def _say(msg):
    # pythonw has no stdout. In the default headless mode there is no
    # on-screen indicator either; the log and MIRROR_URL.txt are the record.
    if sys.stdout is not None:
        try:
            print(msg)
            sys.stdout.flush()
        except OSError:
            pass


def _fatal(msg):
    """Report a startup failure: log, console (if any) and, under pythonw,
    a message box - so a port conflict is never silent."""
    log.error("%s", msg)
    _say(msg)
    if sys.stdout is None:
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, "Screen Mirror", 0x10)
        except Exception:  # noqa: BLE001
            pass


def _setup_logging():
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(LOG_PATH, maxBytes=256 * 1024, backupCount=2,
                             encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        log.addHandler(sh)


def main(argv=None):
    global MIRROR, AUDIO

    ap = argparse.ArgumentParser(
        description="Screen Mirror - share this PC's screen on your Wi-Fi "
                    "(standalone; no indicator unless --tray or --window).")
    ap.add_argument("--port", type=int, default=8700,
                    help="HTTP port (default 8700)")
    ap.add_argument("--monitor", type=int, default=1,
                    help="1 = primary screen (default), 0 = all screens "
                         "combined, 2+ = other monitors")
    ap.add_argument("--quality", type=int, default=70,
                    help="JPEG quality 30-95 (default 70)")
    ap.add_argument("--fps", type=float, default=8.0,
                    help="target frames per second (default 8)")
    ap.add_argument("--max-width", type=int, default=1600,
                    help="downscale frames to this width; 0 = full size "
                         "(default 1600)")
    ui = ap.add_mutually_exclusive_group()
    ui.add_argument("--tray", action="store_true",
                    help="show a tray icon (Copy address / Open / Stop); "
                         "off by default")
    ui.add_argument("--window", action="store_true",
                    help="show a small always-on-top indicator window "
                         "instead of a tray icon")
    ui.add_argument("--no-gui", action="store_true",
                    help="no indicator (the default); use with python.exe to "
                         "keep console messages")
    ap.add_argument("--show-url", action="store_true",
                    help="open MIRROR_URL.txt in Notepad when the mirror starts")
    ap.add_argument("--no-audio", action="store_true",
                    help="do not capture/stream PC audio")
    args = ap.parse_args(argv)

    _setup_logging()

    try:
        with mss.MSS() as sct:
            total = len(sct.monitors) - 1
    except Exception as exc:  # noqa: BLE001
        _fatal("Screen Mirror: cannot access the screen: %s" % exc)
        return 1
    if total < 1:
        _fatal("Screen Mirror: no monitor found.")
        return 1
    if not 0 <= args.monitor <= total:
        _fatal("Screen Mirror: --monitor must be 0..%d (0 = all screens)."
               % total)
        return 1

    mirror = Mirror(monitor=args.monitor, quality=max(30, min(95, args.quality)),
                    fps=args.fps, max_width=args.max_width)
    MIRROR = mirror
    AUDIO = None
    if not args.no_audio:
        AUDIO = AudioBroadcaster()
        AUDIO.start()

    try:
        httpd = Server(("0.0.0.0", args.port), Handler)
    except OSError as exc:
        _fatal("Screen Mirror: cannot listen on port %d (%s). "
               "Close the other program or pass --port. "
               "(Voice Answer uses 8600, Screen Mirror uses 8700.)"
               % (args.port, exc))
        return 1

    addr = "%s:%d" % (lan_ip(), args.port)
    url = "http://%s/" % addr
    try:
        with open(URL_PATH, "w", encoding="utf-8") as f:
            f.write(addr + "\n")
    except OSError:
        log.exception("could not write MIRROR_URL.txt")

    log.info("serving monitor %d on %s", args.monitor, addr)
    threading.Thread(target=httpd.serve_forever, name="mirror-http",
                     daemon=True).start()

    if args.show_url and not args.tray:
        try:
            subprocess.Popen(["notepad.exe", URL_PATH])
        except OSError:
            log.exception("could not open Notepad")

    if args.tray:
        try:
            run_tray(mirror, addr, url, httpd, show_url=args.show_url)
        except ImportError:
            log.warning("pystray is not installed - using the indicator window")
            _say("Screen Mirror - tray library missing, showing a window instead.")
            run_gui(mirror, url, httpd)
    elif args.window:
        run_gui(mirror, url, httpd)
    else:
        # Default: no tray icon, no window.
        run_console(mirror, addr, httpd)
    log.info("mirror stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
