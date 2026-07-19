"""
Voice Answer - Windows system-audio -> transcript -> local LLM answer.

One hotkey (or button) starts recording whatever your PC is playing
(Teams, Zoom, browser, any app). Press again to stop; the app transcribes
the audio with a local Whisper model and asks a local LLM (via Ollama) to
answer it. The answer appears in an always-on-top window. 100% offline.

See README.md for setup. Requires: Windows, Ollama running locally,
and the packages in requirements.txt.
"""

import os
import sys
import time
import queue
import wave
import tempfile
import threading

import requests

try:
    import pyaudiowpatch as pyaudio
except ImportError:
    print("ERROR: pyaudiowpatch is not installed. Run: pip install PyAudioWPatch")
    sys.exit(1)

try:
    from faster_whisper import WhisperModel
except ImportError:
    print("ERROR: faster-whisper is not installed. Run: pip install faster-whisper")
    sys.exit(1)

import tkinter as tk
from tkinter import scrolledtext

# ----------------------------- Configuration ------------------------------- #

# Whisper model size: "tiny", "base", "small". "base" is a good CPU default;
# use "tiny" for speed on a weak laptop, "small" for better accuracy if you can
# tolerate a slower transcription.
WHISPER_MODEL_SIZE = os.environ.get("VA_WHISPER_MODEL", "base")

# Ollama settings (local, offline). Pull the model first: `ollama pull llama3.2:3b`
OLLAMA_URL = os.environ.get("VA_OLLAMA_URL", "http://localhost:11434/api/chat")
OLLAMA_MODEL = os.environ.get("VA_OLLAMA_MODEL", "llama3.2:3b")

# System prompt controlling how the LLM treats the transcript.
SYSTEM_PROMPT = (
    "You are a concise, helpful assistant. The user's message is a transcript "
    "of audio captured from their computer (e.g. a meeting or video). Answer "
    "the question or respond to what was said as clearly and directly as "
    "possible. If the transcript is unclear or empty, say so briefly."
)

# Global hotkey to toggle recording from any app. Requires the `keyboard`
# package (optional). If unavailable, use the on-screen button.
HOTKEY = os.environ.get("VA_HOTKEY", "ctrl+alt+r")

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
        """Find the loopback device for the current default output speaker."""
        try:
            wasapi = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        except OSError:
            raise RuntimeError("WASAPI is not available on this system.")

        default_out = self._pa.get_device_info_by_index(
            wasapi["defaultOutputDevice"]
        )

        # Look for the loopback device whose name matches the default speaker.
        for info in self._pa.get_loopback_device_info_generator():
            if default_out["name"] in info["name"]:
                return info

        # Fall back to the first loopback device found.
        for info in self._pa.get_loopback_device_info_generator():
            return info

        raise RuntimeError(
            "No WASAPI loopback device found. Make sure an output device is "
            "active and Windows is up to date."
        )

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
        """Stop recording and write a WAV file. Returns the path (or None)."""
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
    """Wraps faster-whisper for CPU int8 transcription."""

    def __init__(self, model_size=WHISPER_MODEL_SIZE):
        # int8 on CPU keeps memory and speed reasonable on a modest laptop.
        self.model = WhisperModel(model_size, device="cpu", compute_type="int8")

    def transcribe(self, wav_path):
        segments, _ = self.model.transcribe(wav_path, vad_filter=True)
        return " ".join(seg.text.strip() for seg in segments).strip()


def ask_llm(transcript):
    """Send the transcript to the local Ollama LLM and return the answer."""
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
    data = resp.json()
    return data.get("message", {}).get("content", "").strip()


class App:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Voice Answer")
        self.root.geometry("460x420")
        self.root.attributes("-topmost", True)

        self.ui_queue = queue.Queue()
        self.recording = False
        self.busy = False

        self._build_ui()
        self.root.after(100, self._drain_queue)

        # Heavy objects are created lazily / in the background so the window
        # appears instantly.
        self.recorder = None
        self.transcriber = None
        threading.Thread(target=self._warm_up, daemon=True).start()

        self._install_hotkey()

    # --------------------------- UI construction --------------------------- #

    def _build_ui(self):
        top = tk.Frame(self.root, pady=8)
        top.pack(fill="x")

        self.button = tk.Button(
            top,
            text="Loading models...",
            width=24,
            height=2,
            state="disabled",
            command=self.toggle_recording,
        )
        self.button.pack()

        self.status = tk.Label(self.root, text="Starting up...", fg="gray")
        self.status.pack(pady=(0, 4))

        tk.Label(self.root, text="Transcript:", anchor="w").pack(
            fill="x", padx=8
        )
        self.transcript_box = scrolledtext.ScrolledText(
            self.root, height=4, wrap="word"
        )
        self.transcript_box.pack(fill="x", padx=8, pady=(0, 6))

        tk.Label(self.root, text="Answer:", anchor="w").pack(fill="x", padx=8)
        self.answer_box = scrolledtext.ScrolledText(
            self.root, height=10, wrap="word"
        )
        self.answer_box.pack(fill="both", expand=True, padx=8, pady=(0, 8))

    # ----------------------------- Background ------------------------------ #

    def _warm_up(self):
        try:
            self.recorder = AudioRecorder()
            self._post(("status", f"Audio: {self.recorder.device_name}"))
        except Exception as e:  # noqa: BLE001
            self._post(("status", f"Audio error: {e}"))
        try:
            self._post(("status", "Loading Whisper model..."))
            self.transcriber = Transcriber()
        except Exception as e:  # noqa: BLE001
            self._post(("status", f"Whisper error: {e}"))
            return
        self._post(("ready", None))

    def _install_hotkey(self):
        try:
            import keyboard  # optional dependency
        except ImportError:
            self._post(
                ("status", "Ready. (Install 'keyboard' for a global hotkey.)")
            )
            return
        try:
            keyboard.add_hotkey(HOTKEY, self._hotkey_pressed)
        except Exception:  # noqa: BLE001
            pass

    def _hotkey_pressed(self):
        # Called from the keyboard library's thread; marshal to the UI thread.
        self.root.after(0, self.toggle_recording)

    # ------------------------------ Actions -------------------------------- #

    def toggle_recording(self):
        if self.busy or self.recorder is None or self.transcriber is None:
            return
        if not self.recording:
            self.start_recording()
        else:
            self.stop_recording()

    def start_recording(self):
        try:
            self.recorder.start()
        except Exception as e:  # noqa: BLE001
            self._set_status(f"Could not start recording: {e}", "red")
            return
        self.recording = True
        self.button.config(text="  Stop Recording  ", bg="#e74c3c", fg="white")
        self._set_status("Recording system audio...", "#e74c3c")

    def stop_recording(self):
        self.recording = False
        self.busy = True
        self.button.config(
            text="Processing...", state="disabled", bg="SystemButtonFace",
            fg="black",
        )
        self._set_status("Transcribing & thinking...", "gray")
        threading.Thread(target=self._process, daemon=True).start()

    def _process(self):
        try:
            wav = self.recorder.stop()
            if not wav:
                self._post(("done", ("", "No audio captured. Was anything "
                                     "playing?")))
                return
            transcript = self.transcriber.transcribe(wav)
            try:
                os.remove(wav)
            except OSError:
                pass
            if not transcript:
                self._post(("done", ("", "Couldn't transcribe any speech.")))
                return
            self._post(("transcript", transcript))
            answer = ask_llm(transcript)
            self._post(("done", (transcript, answer)))
        except requests.exceptions.ConnectionError:
            self._post(("done", ("", "Could not reach Ollama. Is it running? "
                                 "Start it and pull the model.")))
        except Exception as e:  # noqa: BLE001
            self._post(("done", ("", f"Error: {e}")))

    # --------------------------- UI-thread helpers ------------------------- #

    def _post(self, msg):
        self.ui_queue.put(msg)

    def _drain_queue(self):
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                self._handle(kind, payload)
        except queue.Empty:
            pass
        self.root.after(100, self._drain_queue)

    def _handle(self, kind, payload):
        if kind == "status":
            self._set_status(payload, "gray")
        elif kind == "ready":
            self.button.config(
                text="  Start Recording  ", state="normal", bg="#2ecc71",
                fg="white",
            )
            self._set_status(f"Ready. Hotkey: {HOTKEY}", "#2ecc71")
        elif kind == "transcript":
            self._set_text(self.transcript_box, payload)
        elif kind == "done":
            transcript, answer = payload
            if transcript:
                self._set_text(self.transcript_box, transcript)
            self._set_text(self.answer_box, answer)
            self.busy = False
            self.button.config(
                text="  Start Recording  ", state="normal", bg="#2ecc71",
                fg="white",
            )
            self._set_status(f"Ready. Hotkey: {HOTKEY}", "#2ecc71")

    def _set_text(self, widget, text):
        widget.delete("1.0", "end")
        widget.insert("1.0", text)

    def _set_status(self, text, color="gray"):
        self.status.config(text=text, fg=color)

    def run(self):
        self.root.mainloop()
        if self.recorder is not None:
            self.recorder.close()


if __name__ == "__main__":
    App().run()
