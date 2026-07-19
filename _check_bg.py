"""
Voice Answer (background edition) - Windows.

Runs with NO desktop window. A global hotkey starts/stops recording of your
system audio; the app transcribes it locally (Whisper) and asks a local LLM
(Ollama) to answer. The answer is shown on your PHONE: open the URL printed in
PHONE_URL.txt (created next to this file on startup) from any phone on the same
Wi-Fi. Everything runs offline on your machine.

This process is a normal, visible process (it appears in Task Manager as
python/pythonw). It is NOT hidden from the OS - it simply has no visible
window. Quit it with the hotkey Ctrl+Alt+Q, or end the pythonw task in
Task Manager.

Hotkeys (work from any app):
  Ctrl+Alt+R  - start / stop recording
  Ctrl+Alt+Q  - quit

Run it by double-clicking the .pyw file, or:  pythonw voice_answer_bg.pyw
See README.md for full setup.
"""

import os
import sys
import json
import time
import wave
import socket
import logging
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

# --------------------------- paths & logging ------------------------------- #

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

logging.basicConfig(
    filename=os.path.join(BASE_DIR, "voice_answer.log"),
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
)
log = logging.getLogger("voice_answer")

try:
    import pyaudiowpatch as pyaudio
except ImportError:
    log.error("pyaudiowpatch not installed. Run: pip install PyAudioWPatch")
    sys.exit(1)

try:
    from faster_whisper import WhisperModel
except ImportError:
    log.error("faster-whisper not installed. Run: pip install faster-whisper")
    sys.exit(1)

# ----------------------------- Configuration ------------------------------- #

WHISPER_MODEL_SIZE = os.environ.get("VA_WHISPER_MODEL", "base")

OLLAMA_URL = os.environ.get("VA_OLLAMA_URL", "http://localhost:11434/api/chat")
OLLAMA_MODEL = os.environ.get("VA_OLLAMA_MODEL", "llama3.2:3b")

SYSTEM_PROMPT = (
    "You are a concise, helpful assistant. The user's message is a transcript "
    "of audio captured from their computer (e.g. a meeting or video). Answer "
    "the question or respond to what was said as clearly and directly as "
    "possible. If the transcript is unclear or empty, say so briefly."
)

HOTKEY_TOGGLE = os.environ.get("VA_HOTKEY", "ctrl+alt+r")
HOTKEY_QUIT = os.environ.get("VA_HOTKEY_QUIT", "ctrl+alt+q")

WEB_PORT = int(os.environ.get("VA_WEB_PORT", "8600"))

# --------------------------------------------------------------------------- #


class AudioRecorder:
    """Records Windows system audio via the default WASAPI loopback device."""

    def __init__(self):
        self._pa = pyaudio.PyAudio()
        self._frames = []
        self._stream = None
        self._recording = False
        self._device = self._get_loopback_device()

    def _get_loopback_device(self):
        try:
            wasapi = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        except OSError:
            raise RuntimeError("WASAPI is not available on this system.")
        default_out = self._pa.get_device_info_by_index(
            wasapi["defaultOutputDevice"]
        )
        for info in self._pa.get_loopback_device_info_generator():
            if default_out["name"] in info["name"]:
                return info
        for info in self._pa.get_loopback_device_info_generator():
            return info
        raise RuntimeError("No WASAPI loopback device found.")

    @property
    def device_name(self):
        return self._device["name"]

    def start(self):
        if self._recording:
            return
        self._frames = []
        self._recording = True
        self._channels = int(self._device["maxInputChannels"])
        self._rate = int(self._device["defaultSampleRate"])
        self._stream = self._pa.open(
            format=pyaudio.paInt16,
            channels=self._channels,
            rate=self._rate,
            frames_per_buffer=1024,
            input=True,
            input_device_index=self._device["index"],
            stream_callback=self._callback,
        )
        self._stream.start_stream()

    def _callback(self, in_data, frame_count, time_info, status):
        if self._recording:
            self._frames.append(in_data)
        return (in_data, pyaudio.paContinue)

    def stop(self):
        if not self._recording:
            return None
        self._recording = False
        if self._stream is not None:
            self._stream.stop_stream()
            self._stream.close()
            self._stream = None
        if not self._frames:
            return None
        path = os.path.join(
            tempfile.gettempdir(), f"voice_answer_{int(time.time())}.wav"
        )
        with wave.open(path, "wb") as wf:
            wf.setnchannels(self._channels)
            wf.setsampwidth(self._pa.get_sample_size(pyaudio.paInt16))
            wf.setframerate(self._rate)
            wf.writeframes(b"".join(self._frames))
        return path

    def close(self):
        if self._stream is not None:
            self._stream.close()
        self._pa.terminate()


class Transcriber:
    def __init__(self, model_size=WHISPER_MODEL_SIZE):
        self.model = WhisperModel(model_size, device="cpu", compute_type="int8")

    def transcribe(self, wav_path):
        segments, _ = self.model.transcribe(wav_path, vad_filter=True)
        return " ".join(seg.text.strip() for seg in segments).strip()


def ask_llm(transcript):
    payload = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": transcript},
        ],
    }
    resp = requests.post(OLLAMA_URL, json=payload, timeout=300)
    resp.raise_for_status()
    return resp.json().get("message", {}).get("content", "").strip()


# ------------------------------ shared state ------------------------------- #

class State:
    """Thread-safe holder of what the phone should show."""

    def __init__(self):
        self._lock = threading.Lock()
        self.version = 0
        self.status = "idle"          # idle | recording | processing
        self.transcript = ""
        self.answer = ""

    def update(self, **kwargs):
        with self._lock:
            for k, v in kwargs.items():
                setattr(self, k, v)
            self.version += 1

    def snapshot(self):
        with self._lock:
            return {
                "version": self.version,
                "status": self.status,
                "transcript": self.transcript,
                "answer": self.answer,
            }


STATE = State()


# ------------------------------- controller -------------------------------- #

class Controller:
    def __init__(self, recorder, transcriber):
        self.recorder = recorder
        self.transcriber = transcriber
        self._lock = threading.Lock()
        self.recording = False
        self.busy = False

    def toggle(self):
        with self._lock:
            if self.busy:
                return
            if not self.recording:
                self._start()
            else:
                self._stop()

    def _start(self):
        try:
            self.recorder.start()
        except Exception as e:  # noqa: BLE001
            log.exception("start failed")
            STATE.update(status="idle", answer=f"Could not record: {e}")
            return
        self.recording = True
        STATE.update(status="recording")
        log.info("recording started")

    def _stop(self):
        self.recording = False
        self.busy = True
        STATE.update(status="processing")
        log.info("recording stopped; processing")
        threading.Thread(target=self._process, daemon=True).start()

    def _process(self):
        try:
            wav = self.recorder.stop()
            if not wav:
                STATE.update(status="idle", transcript="",
                             answer="No audio captured. Was anything playing?")
                return
            transcript = self.transcriber.transcribe(wav)
            try:
                os.remove(wav)
            except OSError:
                pass
            if not transcript:
                STATE.update(status="idle", transcript="",
                             answer="Couldn't transcribe any speech.")
                return
            STATE.update(transcript=transcript, answer="Thinking...")
            answer = ask_llm(transcript)
            STATE.update(status="idle", transcript=transcript, answer=answer)
            log.info("answered ok")
        except requests.exceptions.ConnectionError:
            STATE.update(status="idle",
                         answer="Could not reach Ollama. Is it running?")
        except Exception as e:  # noqa: BLE001
            log.exception("process failed")
            STATE.update(status="idle", answer=f"Error: {e}")
        finally:
            self.busy = False


CONTROLLER = None  # set in main()


# ------------------------------ web (phone) -------------------------------- #

PHONE_HTML = """<!doctype html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Voice Answer</title>
<style>
  :root { color-scheme: dark; }
  body { margin:0; font-family:-apple-system,Segoe UI,Roboto,sans-serif;
         background:#0f1115; color:#e8eaed; }
  header { padding:14px 16px; background:#171a21; position:sticky; top:0;
           display:flex; align-items:center; gap:12px; }
  .badge { font-size:13px; padding:4px 10px; border-radius:999px;
           background:#333; }
  .badge.recording { background:#e74c3c; }
  .badge.processing { background:#b8860b; }
  .badge.idle { background:#2ecc71; color:#062; }
  button { margin-left:auto; border:0; border-radius:10px; padding:10px 16px;
           font-size:15px; font-weight:600; color:#fff; background:#3b82f6; }
  button:active { opacity:.7; }
  main { padding:16px; }
  h2 { font-size:13px; text-transform:uppercase; letter-spacing:.06em;
       color:#8a8f98; margin:18px 0 6px; }
  .card { background:#171a21; border:1px solid #262b36; border-radius:12px;
          padding:14px; font-size:17px; line-height:1.5; white-space:pre-wrap;
          word-wrap:break-word; }
  #answer { font-size:19px; }
</style></head>
<body>
<header>
  <span id="badge" class="badge idle">idle</span>
  <button id="rec" onclick="toggle()">Record</button>
</header>
<main>
  <h2>Transcript</h2>
  <div id="transcript" class="card">-</div>
  <h2>Answer</h2>
  <div id="answer" class="card">Waiting for you to record...</div>
</main>
<script>
let last = -1;
async function poll() {
  try {
    const r = await fetch('/state', {cache:'no-store'});
    const s = await r.json();
    const b = document.getElementById('badge');
    b.textContent = s.status;
    b.className = 'badge ' + s.status;
    document.getElementById('rec').textContent =
      s.status === 'recording' ? 'Stop' : 'Record';
    if (s.version !== last) {
      last = s.version;
      document.getElementById('transcript').textContent = s.transcript || '-';
      document.getElementById('answer').textContent =
        s.answer || 'Waiting...';
    }
  } catch (e) {}
}
async function toggle() {
  try { await fetch('/toggle', {method:'POST'}); } catch (e) {}
  poll();
}
setInterval(poll, 1200);
poll();
</script>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence default stderr logging
        pass

    def _send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/state"):
            self._send(200, json.dumps(STATE.snapshot()), "application/json")
        elif self.path == "/" or self.path.startswith("/index"):
            self._send(200, PHONE_HTML, "text/html; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        if self.path.startswith("/toggle"):
            if CONTROLLER is not None:
                CONTROLLER.toggle()
            self._send(200, json.dumps({"ok": True}), "application/json")
        else:
            self._send(404, "not found", "text/plain")


def get_lan_ip():
    """Best-effort local IP for the phone to reach (no packets sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def start_web_server():
    server = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://{get_lan_ip()}:{WEB_PORT}"
    with open(os.path.join(BASE_DIR, "PHONE_URL.txt"), "w") as f:
        f.write(
            "Open this address in your phone's browser (same Wi-Fi as the PC):\n"
            f"\n    {url}\n\n"
            "Keep this app running on the PC. Use Ctrl+Alt+R to record,\n"
            "Ctrl+Alt+Q to quit.\n"
        )
    log.info("phone URL: %s", url)
    return url


# ---------------------------------- main ----------------------------------- #

def main():
    global CONTROLLER
    log.info("starting up")
    try:
        recorder = AudioRecorder()
        log.info("audio device: %s", recorder.device_name)
    except Exception as e:  # noqa: BLE001
        log.exception("audio init failed")
        STATE.update(answer=f"Audio error: {e}")
        return
    try:
        transcriber = Transcriber()
        log.info("whisper loaded: %s", WHISPER_MODEL_SIZE)
    except Exception:  # noqa: BLE001
        log.exception("whisper init failed")
        return

    CONTROLLER = Controller(recorder, transcriber)
    start_web_server()

    quit_event = threading.Event()
    try:
        import keyboard
        keyboard.add_hotkey(HOTKEY_TOGGLE, CONTROLLER.toggle)
        keyboard.add_hotkey(HOTKEY_QUIT, quit_event.set)
        log.info("hotkeys ready: %s / %s", HOTKEY_TOGGLE, HOTKEY_QUIT)
    except Exception:  # noqa: BLE001
        log.exception("keyboard hotkeys unavailable; use phone Record button")

    quit_event.wait()  # block until Ctrl+Alt+Q
    log.info("shutting down")
    try:
        recorder.close()
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    main()
