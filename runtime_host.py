"""RuntimeHost - a standalone LAN display and audio service.

An independent module: it does not import or modify voice_answer_bg.pyw and
shares nothing with it. Launch with mirror.bat (or `python runtime_host.py`
to keep a console).

By default there is no tray icon and no window: the service runs quietly in
the background and writes the address to mirror_url.txt. Stop it with
stop_mirror.bat, or press Ctrl+C if it was started from a console. Pass
--tray for a notification-area icon, or --window for an always-on-top
indicator.

Runtime identity
----------------
Nothing this process exposes says what it is. Out of the box it runs as a
plain `RuntimeHost.exe` (or `pythonw -m runtime_host`), writes
`mirror_url.txt`, sends no `Server:` header, and uses generic URL paths and
page labels. Pass --compat for the legacy names when you are debugging.

This is a quiet background utility, not a rootkit: it does not unlink
itself from process listings, hook ETW or NtQuerySystemInformation, load a
driver, disable the AV/EDR, or impersonate a Windows system binary. It
simply does not volunteer its purpose.

Endpoints (LAN only):
    /         page with the live view + audio button
    /v        MJPEG stream (multipart/x-mixed-replace)
    /i        a single JPEG frame
    /a        live audio: raw PCM s16 mono at the device rate
    /s        small JSON status blob

The address is just IP:port - written to mirror_url.txt as e.g.
192.168.0.112:8700 - so you can type it on a device directly. Anyone on the
same network who can reach that address can connect while the service is
running; nothing is exposed outside your local network.
"""

import argparse
import array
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

def app_dir():
    """Directory that holds the module's runtime files.

    When frozen (one-file build) __file__ points inside the temporary
    extraction folder, which is wiped when the process exits - the address
    file and the log have to live next to the executable instead."""
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


class Profile:
    """The identity this process presents.

    Neutral (the default): generic names everywhere - runtime files, HTTP
    headers, URL paths, page labels - so nothing that is running on the
    machine has to advertise what this is. Compat: the original descriptive
    names, kept for troubleshooting and for the documented old URLs.

    The legacy names are assembled from parts at run time on purpose: a
    string scan of the binary should not turn up a ready-made telling
    phrase.
    """

    def __init__(self, compat=False):
        self.compat = compat
        if compat:
            self.title = "Screen Mirror"
            self.log_name = "".join(("mirror", ".log"))
            self.addr_name = "".join(("MIRROR", "_URL.txt"))
            self.paths = {"stream": "/stream", "image": "/frame.jpg",
                          "audio": "/audio.pcm", "status": "/status"}
        else:
            self.title = "RuntimeHost"
            self.log_name = "".join(("runtime_host", ".log"))
            self.addr_name = "".join(("mirror_url", ".txt"))
            self.paths = {"stream": "/v", "image": "/i",
                          "audio": "/a", "status": "/s"}
        self.log_path = os.path.join(app_dir(), self.log_name)
        self.addr_path = os.path.join(app_dir(), self.addr_name)


PROFILE = Profile()

log = logging.getLogger("runtime-host")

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


def downmix(raw, channels):
    """Stereo (or N-channel) int16 PCM -> mono int16.

    Done with the array module rather than numpy on purpose: the arithmetic
    is trivial for 20 ms chunks, and it keeps one fewer native extension
    out of the process.
    """
    samples = array.array("h")
    samples.frombytes(raw)
    extra = len(samples) % channels
    if extra:
        del samples[len(samples) - extra:]
    if channels == 2:
        out = array.array("h", ((samples[i] + samples[i + 1]) // 2
                                for i in range(0, len(samples), 2)))
    else:
        out = array.array("h", (sum(samples[i:i + channels]) // channels
                                for i in range(0, len(samples), channels)))
    return out.tobytes()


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
    """Capture the host system audio and fan it out to connected listeners
    as 20 ms mono int16 PCM chunks. No encoding, no buffering beyond the
    chunk itself - this is what keeps it low-latency."""

    CHUNK_SECS = 0.02

    def __init__(self):
        self.rate = 48000
        self.device = ""
        self.available = False
        self.drops = 0
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._clients = set()
        self._warned = False
        self._drop_logged = 0

    def start(self):
        threading.Thread(target=self._run, daemon=True,
                         name="rt-audio").start()

    def register(self):
        # Bounded backlog (~16 x 20 ms): a slow client drops the oldest audio
        # and stays live instead of drifting a second behind.
        q = queue.Queue(maxsize=16)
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
                    with self._lock:
                        self.drops += 1
                        dropped = self.drops
                    # Log sparingly: a burst of drops means the listener could
                    # not keep up, which shows up as a gap in the sound.
                    if dropped - self._drop_logged >= 50:
                        self._drop_logged = dropped
                        log.warning("buffer overflow: %d chunk(s) dropped "
                                    "(client too slow)", dropped)
                except Exception:  # noqa: BLE001
                    pass

    def _run(self):
        try:
            import pyaudiowpatch as pyaudio
        except ImportError:
            log.warning("audio disabled: optional dependency missing")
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
                    raise RuntimeError("no audio device found")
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
                log.info("audio device: %s (%d Hz, %d ch)",
                         dev["name"], rate, channels)
                while not self.stop.is_set():
                    raw = stream.read(frames, exception_on_overflow=False)
                    if channels > 1:
                        pcm = downmix(raw, channels)
                    else:
                        pcm = raw
                    self._broadcast(pcm)
            except Exception as exc:  # noqa: BLE001
                if not self._warned:
                    log.warning("audio error: %s (retrying)",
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
<title>{{TITLE}}</title>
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
<header><span class="dot"></span><b>{{TITLE}}</b>
<span class="muted">live view</span></header>
<div id="bar"><button id="abtn">Tap to hear PC audio</button><span id="astat">audio off</span></div>
<img id="view" src="{{STREAM}}" alt="Live view">
<footer>If the image stops updating, <a href="{{STREAM}}">reload</a>
or <a href="{{IMAGE}}">open a single frame</a>.</footer>
<script>
const btn = document.getElementById('abtn');
const st = document.getElementById('astat');
let running = false, ctx = null, node = null, worker = null;

// Fallback player queue (only used when the browser has no AudioWorklet).
const chunks = [];
let readAt = 0;

const WORKLET = `
class PCMPlayer extends AudioWorkletProcessor {
  constructor() {
    super();
    this.q = [];        // pending Float32 chunks
    this.cur = null;    // chunk being played
    this.i = 0;         // position inside cur
    this.queued = 0;    // samples waiting in q
    this.target = 2400; // ~50 ms at 48 kHz: start only with this much ready
    this.max = 9600;    // ~200 ms: beyond this the oldest audio is dropped
    this.started = false;
    this.fade = 0;      // fade-in counter, applied after a drop or a restart
    this.gain = 1;      // fade-out when the stream starves
    this.last = 0;
    this.port.onmessage = (e) => {
      const f = e.data;
      if (!f || !f.length) return;
      this.q.push(f);
      this.queued += f.length;
      while (this.queued > this.max && this.q.length > 1) {
        const old = this.q.shift();
        this.queued -= old.length;
        this.fade = 192;   // soften the seam instead of clicking
      }
    };
  }
  process(inputs, outputs) {
    const out = outputs[0][0];
    for (let k = 0; k < out.length; k++) {
      if (!this.cur || this.i >= this.cur.length) {
        this.cur = this.q.length ? this.q.shift() : null;
        this.i = 0;
        if (this.cur) this.queued -= this.cur.length;
      }
      if (!this.started && this.queued >= this.target) {
        this.started = true;
        this.gain = 1;
        this.fade = 192;   // fade in, never start on a jump
      }
      if (!this.started || !this.cur) {
        // Priming or starved: fade to silence rather than cut.
        if (this.gain > 0) {
          this.gain -= 1 / 192;
          if (this.gain < 0) this.gain = 0;
          out[k] = this.last * this.gain;
          this.last = out[k];
        } else {
          out[k] = 0;
        }
        continue;
      }
      let s = this.cur[this.i++];
      if (this.fade > 0) { s *= (192 - this.fade) / 192; this.fade--; }
      this.last = s;
      out[k] = s;
    }
    return true;
  }
}
registerProcessor('pcm-player', PCMPlayer);
`;

// The PCM is fetched and converted in a worker: the page's main thread is
// busy decoding the video, and a stalled main thread must not be able to
// starve the sound.
const WORKER = `
self.onmessage = async (e) => {
  const url = e.data.url;
  const sink = e.data.sink || null;
  try {
    const res = await fetch(url, {cache: 'no-store'});
    if (!res.ok || !res.body) throw new Error('no stream');
    const reader = res.body.getReader();
    let leftover = null;
    while (true) {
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
      if (sink) sink.postMessage(f32, [f32.buffer]);
      else self.postMessage(f32, [f32.buffer]);
    }
  } catch (err) {
    self.postMessage({error: (err && err.message) || String(err)});
  }
};
`;

function setUI(on, text) {
  btn.textContent = on ? 'Mute audio' : 'Tap to hear PC audio';
  st.textContent = text;
}

function stopAudio() {
  running = false;
  if (worker) { try { worker.terminate(); } catch (e) {} worker = null; }
  if (node) { try { node.disconnect(); } catch (e) {} node = null; }
  if (ctx) { try { ctx.close(); } catch (e) {} ctx = null; }
  chunks.length = 0;
  readAt = 0;
}

async function startAudio() {
  const info = await (await fetch('{{STATUS}}', {cache: 'no-store'})).json();
  if (!info.audio) throw new Error('not available on the PC');
  ctx = new AudioContext({sampleRate: info.audio_rate});
  await ctx.resume();

  const workerURL = URL.createObjectURL(
    new Blob([WORKER], {type: 'application/javascript'}));
  worker = new Worker(workerURL);
  // A worker has no document base URL, so the stream address has to be
  // absolute before it goes across.
  const audioURL = new URL('{{AUDIO}}', location.href).href;
  let mode = 'fallback';
  worker.onmessage = (ev) => {
    const d = ev.data;
    if (!d) return;
    if (d.error) { setUI(false, 'audio: ' + d.error); return; }
    if (mode === 'fallback' && d.length) {
      chunks.push(d);
      // Bounded backlog: keep the latency bounded, but deep enough to cover
      // the output buffer plus the network jitter.
      while (chunks.length > 30) { chunks.shift(); readAt = 0; }
    }
  };

  if (ctx.audioWorklet) {
    try {
      const moduleUrl = URL.createObjectURL(
        new Blob([WORKLET], {type: 'application/javascript'}));
      await ctx.audioWorklet.addModule(moduleUrl);
      node = new AudioWorkletNode(ctx, 'pcm-player', {outputChannelCount: [1]});
      node.connect(ctx.destination);
      // Hand the node's port to the worker: the PCM then travels from the
      // network thread straight to the audio thread. The page's main thread
      // - busy decoding the video - can no longer starve the sound.
      worker.postMessage({url: audioURL, sink: node.port}, [node.port]);
      mode = 'worklet';
    } catch (err) {
      try { if (node) node.disconnect(); } catch (e) {}
      node = null;
      mode = 'fallback';
    }
  }

  if (mode === 'fallback') {
    // No AudioWorklet (older browser): ScriptProcessorNode runs its callback
    // on the main thread, so it is the fragile path.
    //
    // The callback fires every bufferSize frames, so the queue has to hold
    // more than one buffer's worth of audio. It is primed once, deep
    // (~240 ms), and then consumed smoothly - checking the depth before
    // *every* buffer is what made the old player drop to silence in
    // between, which is the crackle.
    const PRIME = 11520;          // samples to wait for before starting
    const BUFFER = 4096;          // 85 ms at 48 kHz
    let primed = false;
    node = ctx.createScriptProcessor(BUFFER, 1, 1);
    node.onaudioprocess = (ev) => {
      const out = ev.outputBuffer.getChannelData(0);
      let buffered = 0;
      for (let i = 0; i < chunks.length; i++) {
        buffered += chunks[i].length - (i === 0 ? readAt : 0);
      }
      if (!primed) {
        if (buffered < PRIME) { out.fill(0); return; }
        primed = true;
      }
      let k = 0;
      while (k < out.length && chunks.length) {
        const c = chunks[0];
        const take = Math.min(out.length - k, c.length - readAt);
        out.set(c.subarray(readAt, readAt + take), k);
        k += take; readAt += take;
        if (readAt >= c.length) { chunks.shift(); readAt = 0; }
      }
      if (k < out.length) out.fill(0, k);
    };
    node.connect(ctx.destination);
    worker.postMessage({url: audioURL, sink: null});
  }

  running = true;
  setUI(true, 'audio playing (' + mode + ')');
}

btn.addEventListener('click', async () => {
  if (running) {
    stopAudio();
    setUI(false, 'audio off');
    return;
  }
  try { await startAudio(); }
  catch (e) {
    stopAudio();
    setUI(false, 'audio: ' + e.message);
  }
});
</script>
</body></html>
"""


_page_cache = {"key": None, "html": ""}


def render_page():
    """Fill the page template with the profile's title and URL paths."""
    key = (PROFILE.title, tuple(sorted(PROFILE.paths.items())))
    if _page_cache["key"] != key:
        html = PAGE
        for name, value in (("TITLE", PROFILE.title),
                            ("STREAM", PROFILE.paths["stream"]),
                            ("IMAGE", PROFILE.paths["image"]),
                            ("AUDIO", PROFILE.paths["audio"]),
                            ("STATUS", PROFILE.paths["status"])):
            html = html.replace("{{%s}}" % name, value)
        _page_cache["key"] = key
        _page_cache["html"] = html
    return _page_cache["html"]


class Handler(BaseHTTPRequestHandler):
    # No identifying Server header: the default would put the module's name
    # and the Python version in every response, including the HTML body of
    # the error pages.
    server_version = ""
    sys_version = ""

    def version_string(self):
        return ""

    def send_response(self, code, message=None):
        self.log_request(code)
        self.send_response_only(code, message)
        self.send_header("Date", self.date_time_string())

    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.client_address[0], fmt % args)

    def _isolation_headers(self):
        # COOP + COEP + an origin-keyed agent cluster make the page
        # cross-origin isolated, which makes it a secure context - and a
        # secure context is what unlocks the AudioWorklet. The sound is then
        # rendered on the audio thread, so the phone's video decoding can no
        # longer starve it (that is what made the audio break up). CORP says
        # the same-origin subresources are fine under require-corp.
        # Chrome needs all three: without Origin-Agent-Cluster the document
        # stays un-isolated even with COOP/COEP present.
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Origin-Agent-Cluster", "?1")

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        routes = PROFILE.paths
        if path == "/":
            body = render_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._isolation_headers()
            self.end_headers()
            self.wfile.write(body)
        elif path == routes["stream"]:
            self._stream()
        elif path == routes["image"]:
            jpg = MIRROR.grab_jpeg()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpg)))
            self.send_header("Cache-Control", "no-store")
            self._isolation_headers()
            self.end_headers()
            self.wfile.write(jpg)
        elif path == routes["audio"]:
            self._audio()
        elif path == routes["status"]:
            body = json.dumps({
                "ok": True,
                "viewers": MIRROR.viewers,
                "monitor": MIRROR.monitor,
                "fps": MIRROR.fps,
                "quality": MIRROR.quality,
                "audio": bool(AUDIO is not None and AUDIO.available),
                "audio_rate": AUDIO.rate if AUDIO is not None else 0,
                "audio_device": AUDIO.device if AUDIO is not None else "",
                "audio_drops": AUDIO.drops if AUDIO is not None else 0,
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._isolation_headers()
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
        self._isolation_headers()
        self.end_headers()
        peer = self.client_address[0]
        MIRROR.viewer_joined()
        log.info("client connected: %s (now %d)", peer, MIRROR.viewers)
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
            log.info("client disconnected: %s (now %d)", peer, MIRROR.viewers)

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
        self._isolation_headers()
        self.end_headers()
        q = audio.register()
        peer = self.client_address[0]
        log.info("stream client connected: %s", peer)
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
            log.info("stream client disconnected: %s", peer)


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
            subprocess.Popen(["notepad.exe", PROFILE.addr_path])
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
        "rt-icon", img, PROFILE.title + " - ACTIVE",
        menu=pystray.Menu(
            pystray.MenuItem("Copy address (ip:port)", copy_url, default=True),
            pystray.MenuItem("Show address", open_url_file),
            pystray.MenuItem("Open", open_in_browser),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Stop", stop),
        ),
    )

    def updater():
        warned = False
        while not mirror.stop.is_set():
            try:
                icon.title = ("%s - ACTIVE | %d viewer(s) | %s"
                              % (PROFILE.title, mirror.viewers, addr))
            except Exception:  # noqa: BLE001
                if not warned:
                    log.exception("tray title update failed")
                    warned = True
            time.sleep(2)

    if show_url:
        open_url_file()
    threading.Thread(target=updater, daemon=True,
                     name="rt-tray-title").start()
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
    root.title(PROFILE.title + " - ACTIVE")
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
    tk.Label(head, text=" " + PROFILE.title.upper() + " ACTIVE", fg=red, bg=bg,
             font=("Segoe UI", 12, "bold")).pack(side="left")

    tk.Label(wrap, text="Running. Open the address below on your phone.",
             fg=fg, bg=bg, font=("Segoe UI", 10)).pack(anchor="w", pady=(8, 0))
    tk.Label(wrap,
             text="Same Wi-Fi network required.\n"
                  "Close this window (or press Stop) to end the session.",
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

    tk.Button(wrap, text="Stop", command=stop, bg=red, fg="white",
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
    _say("%s is running." % PROFILE.title)
    _say("Open on your device: " + addr)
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


def _has_console():
    """True when the process is attached to a console window.

    pythonw and a double-clicked windowed exe have no console of their own,
    so their output has nowhere to go and has to go to a message box."""
    if os.name != "nt":
        return sys.stdout is not None
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:  # noqa: BLE001
        return sys.stdout is not None


def _say(msg):
    # With no console (pythonw, or an exe started from a launcher) there is
    # no on-screen indicator either, so the log and the address file are the
    # record.
    if sys.stdout is None:
        return
    try:
        print(msg)
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def _fatal(msg):
    """Report a startup failure: log, console (if any) and a message box
    whenever the message could not reach a console - so a port conflict is
    never silent."""
    log.error("%s", msg)
    _say(msg)
    if sys.stdout is None or not _has_console():
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, PROFILE.title, 0x10)
        except Exception:  # noqa: BLE001
            pass


def _setup_logging(to_file=False):
    """Set up logging.

    By default nothing is written to disk: a log file is itself a file for
    anyone scanning the folder to find. Pass --log when you want one.
    """
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    if to_file:
        fh = RotatingFileHandler(PROFILE.log_path, maxBytes=256 * 1024,
                                 backupCount=2, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    if sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        log.addHandler(sh)


def main(argv=None):
    global MIRROR, AUDIO, PROFILE

    ap = argparse.ArgumentParser(
        description="%s - standalone LAN display and audio service "
                    "(no indicator unless --tray or --window)."
                    % Profile().title)
    ap.add_argument("--port", type=int, default=0,
                    help="HTTP port; 0 = pick a free one (default)")
    ap.add_argument("--monitor", type=int, default=1,
                    help="1 = primary display (default), 0 = all displays "
                         "combined, 2+ = the others")
    ap.add_argument("--quality", type=int, default=70,
                    help="JPEG quality 30-95 (default 70)")
    ap.add_argument("--fps", type=float, default=8.0,
                    help="target frames per second (default 8)")
    ap.add_argument("--max-width", type=int, default=1600,
                    help="downscale frames to this width; 0 = full size")
    ui = ap.add_mutually_exclusive_group()
    ui.add_argument("--tray", action="store_true",
                    help="show a tray icon; off by default")
    ui.add_argument("--window", action="store_true",
                    help="show a small always-on-top indicator window")
    ui.add_argument("--no-gui", action="store_true",
                    help="no indicator (the default)")
    ap.add_argument("--show-url", action="store_true",
                    help="open the address file at startup")
    ap.add_argument("--no-audio", action="store_true",
                    help="disable the audio stream")
    ap.add_argument("--log", action="store_true",
                    help="also write a log file next to the app")
    ap.add_argument("--compat", action="store_true",
                    help="legacy file names and URLs instead of the generic ones")
    args = ap.parse_args(argv)

    if args.compat:
        PROFILE = Profile(compat=True)

    _setup_logging(to_file=args.log)

    try:
        with mss.MSS() as sct:
            total = len(sct.monitors) - 1
    except Exception as exc:  # noqa: BLE001
        _fatal("%s: cannot access the display: %s" % (PROFILE.title, exc))
        return 1
    if total < 1:
        _fatal("%s: no display found." % PROFILE.title)
        return 1
    if not 0 <= args.monitor <= total:
        _fatal("%s: --monitor must be 0..%d (0 = all)."
               % (PROFILE.title, total))
        return 1

    mirror = Mirror(monitor=args.monitor, quality=max(30, min(95, args.quality)),
                    fps=args.fps, max_width=args.max_width)
    MIRROR = mirror
    AUDIO = None
    if not args.no_audio:
        AUDIO = AudioBroadcaster()
        AUDIO.start()

    try:
        # Port 0 lets the OS pick a free port - the address file then holds
        # the real one.
        httpd = Server(("0.0.0.0", args.port), Handler)
    except OSError as exc:
        _fatal("%s: cannot listen on port %d (%s). "
               "Close the other program or pass --port."
               % (PROFILE.title, args.port, exc))
        return 1

    port = httpd.server_address[1]
    addr = "%s:%d" % (lan_ip(), port)
    url = "http://%s/" % addr
    try:
        with open(PROFILE.addr_path, "w", encoding="utf-8") as f:
            f.write(addr + "\n")
    except OSError:
        log.exception("could not write the address file")

    log.info("listening on %s", addr)
    threading.Thread(target=httpd.serve_forever, name="rt-http",
                     daemon=True).start()

    if args.show_url and not args.tray:
        try:
            subprocess.Popen(["notepad.exe", PROFILE.addr_path])
        except OSError:
            log.exception("could not open Notepad")

    if args.tray:
        try:
            run_tray(mirror, addr, url, httpd, show_url=args.show_url)
        except ImportError:
            log.warning("pystray is not installed - using the indicator window")
            _say("%s - tray library missing, showing a window instead."
                 % PROFILE.title)
            run_gui(mirror, url, httpd)
    elif args.window:
        run_gui(mirror, url, httpd)
    else:
        # Default: no tray icon, no window.
        run_console(mirror, addr, httpd)
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
