"""WASAPI loopback capture, Silero ONNX voice-activity detection, and
continuous LiveEngine."""

import ctypes
import os
import queue
import tempfile
import threading
import time
import wave
from collections import deque

try:
    import numpy as np
except ImportError:
    np = None

import pyaudiowpatch as pyaudio

import requests

import config
from config import log
from llm import HTTP, ask_llm, to_english_letters
from state import STATE, level_word, timing_phrase
import stt as _stt
from stt import (
    STTError,
    clean_transcript,
    is_filler_only,
    normalize_pcm,
    reject_hallucination,
    strip_fillers,
)

# Set at runtime by main/controller wiring.
CONTROLLER = None

def find_loopback_device(pa):
    """Return the loopback device for the current default output."""
    wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    default_out = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
    for info in pa.get_loopback_device_info_generator():
        if default_out["name"] in info["name"]:
            return info
    for info in pa.get_loopback_device_info_generator():
        return info
    raise RuntimeError("No WASAPI loopback device found.")


def downmix_for_whisper(raw, channels, rate):
    """Convert interleaved int16 audio to mono 16 kHz.

    Whisper works on mono 16 kHz internally; doing the conversion here (cheap
    numpy ops) is much faster than handing it stereo 48 kHz to resample.
    """
    if np is None:
        return raw, channels, rate
    arr = np.frombuffer(raw, dtype=np.int16)
    if not arr.size:
        return raw, channels, rate
    if channels > 1:
        n = (arr.size // channels) * channels
        arr = arr[:n].reshape(-1, channels).mean(axis=1)
    arr = arr.astype(np.float32)
    if rate != 16000:
        dur = arr.size / max(rate, 1)
        n_out = max(int(dur * 16000), 1)
        x_old = np.linspace(0.0, dur, num=arr.size, endpoint=False)
        x_new = np.linspace(0.0, dur, num=n_out, endpoint=False)
        arr = np.interp(x_new, x_old, arr)
    arr = np.clip(arr, -32768, 32767).astype(np.int16)
    return arr.tobytes(), 1, 16000


class AudioRecorder:
    """Records Windows system audio via the default WASAPI loopback device."""

    def __init__(self):
        """Create the PyAudio host and pick the loopback device up front (so
        errors surface at startup). Recording state + the last clip's peak
        loudness and duration are tracked for the capture display."""
        self._pa = pyaudio.PyAudio()
        self._frames = []            # captured PCM chunks for the current clip
        self._stream = None
        self._recording = False
        self.last_peak = None        # loudest sample of the last clip (0-32767)
        self.last_secs = 0           # duration of the last clip, seconds
        self._device = self._get_loopback_device()

    def _get_loopback_device(self):
        """Find the WASAPI loopback device that matches the current default
        speaker (so we record whatever the PC is playing), else the first one."""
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
        """Human-readable name of the loopback device being captured."""
        return self._device["name"]

    def start(self, attempts=3):
        """Open the loopback stream and begin buffering frames. Retries the
        intermittent WASAPI -9999 error (recreating PyAudio between tries)."""
        if self._recording:
            return
        # WASAPI needs COM on the opening thread; harmless if already set (this
        # may be called from a keyboard/timer thread that has none).
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0)
        except Exception:  # noqa: BLE001
            pass
        # Re-select current default output so switching devices needs no restart.
        try:
            self._device = self._get_loopback_device()
            log.info("capturing from: %s", self._device["name"])
        except Exception:  # noqa: BLE001
            log.exception("could not re-select loopback device")
        self._frames = []
        # Retry on the intermittent WASAPI -9999 'Unanticipated host error';
        # recreating PyAudio usually clears it.
        last_err = None
        for i in range(attempts):
            try:
                # Read channels/rate from the *current* device each attempt, in
                # case the default output changed between retries.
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
                self._recording = True
                return
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.warning("audio open attempt %d/%d failed: %s",
                            i + 1, attempts, e)
                try:
                    self._pa.terminate()
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.4)
                self._pa = pyaudio.PyAudio()
                try:
                    self._device = self._get_loopback_device()
                except Exception:  # noqa: BLE001
                    pass
        raise last_err if last_err else RuntimeError("audio open failed")

    def _callback(self, in_data, frame_count, time_info, status):
        """PortAudio callback (audio thread): buffer each incoming PCM chunk
        while recording. Returns paContinue to keep the stream running."""
        if self._recording:
            self._frames.append(in_data)
        return (in_data, pyaudio.paContinue)

    def stop(self):
        """Stop recording; measure the peak/duration, downmix to mono 16 kHz,
        normalize, and write a WAV. Returns the path (or None if no audio)."""
        if not self._recording:
            return None
        self._recording = False
        if self._stream is not None:
            self._stream.stop_stream()
            self._stream.close()
            self._stream = None
        if not self._frames:
            log.info("stop: 0 frames captured")
            return None
        raw = b"".join(self._frames)
        ch, rate = self._channels, self._rate
        try:
            arr = np.frombuffer(raw, dtype=np.int16)
            self.last_peak = int(np.abs(arr).max()) if arr.size else 0
            self.last_secs = (arr.size / max(ch, 1)) / max(rate, 1)
            log.info("captured %.1fs, peak %d/32767", self.last_secs,
                     self.last_peak)
        except Exception:  # noqa: BLE001
            self.last_peak = None
        raw, ch, rate = downmix_for_whisper(raw, ch, rate)
        raw = normalize_pcm(raw)
        path = os.path.join(
            tempfile.gettempdir(), f"voice_answer_{int(time.time())}.wav"
        )
        with wave.open(path, "wb") as wf:
            wf.setnchannels(ch)
            wf.setsampwidth(self._pa.get_sample_size(pyaudio.paInt16))
            wf.setframerate(rate)
            wf.writeframes(raw)
        return path

    def close(self):
        """Release the audio stream and the PyAudio host (called on shutdown)."""
        if self._stream is not None:
            self._stream.close()
        self._pa.terminate()


# Phrases Whisper commonly hallucinates on silence/noise/music. If the whole
# transcript is just one of these, treat it as empty rather than asking the
# LLM about it.
_JUNK_TRANSCRIPTS = {
    "you", "bye", "so", "the", "thank you", "thanks for watching",
    "thank you for watching", "thanks for listening", "please subscribe",
    "subscribe", "like and subscribe", "see you next time",
    "see you in the next video",
}



class VadGate:
    """Silero VAD (ONNX, no torch) used to decide 'is this frame speech?' in
    live mode, replacing the crude loudness threshold. It resamples incoming
    audio to 16 kHz mono, feeds Silero its required 512-sample chunks, threads
    the model's recurrent state across calls, and returns a speech probability.

    Robust by design: if onnxruntime or the model file is missing/broken it
    stays disabled (ok=False) and the caller falls back to the loudness gate,
    so live mode never breaks because of VAD."""

    CHUNK = 512          # new samples per step at 16 kHz (Silero VAD v5)
    CONTEXT = 64         # samples of the previous chunk prepended each step -
    #                      Silero v5 REQUIRES this (input is 64+512=576); without
    #                      it the model returns ~0 for everything, incl. speech.
    _SR = None           # lazily-built int64 sample-rate tensor

    def __init__(self, model_path=config.VAD_MODEL_PATH, threshold=config.LIVE_VAD_THRESHOLD):
        """Try to load the Silero ONNX session. On any failure (no numpy, no
        onnxruntime, missing/bad model) leave `ok` False so callers fall back to
        the loudness gate. Never raises."""
        self.ok = False
        self.threshold = threshold
        self._sess = None
        self._state = None
        self._buf = np.zeros(0, dtype=np.float32) if np is not None else None
        self._last_prob = 0.0
        if np is None:
            return
        try:
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = 1     # tiny model; keep it off the pool
            so.inter_op_num_threads = 1
            self._sess = ort.InferenceSession(
                model_path, sess_options=so,
                providers=["CPUExecutionProvider"])
            VadGate._SR = np.array(16000, dtype=np.int64)
            self.reset()
            self.ok = True
            log.info("Silero VAD loaded (%s)", os.path.basename(model_path))
        except Exception:  # noqa: BLE001 - any failure -> loudness fallback
            log.exception("Silero VAD unavailable; using loudness gate")

    def reset(self):
        """Clear the recurrent state + resample buffer (call between
        utterances so each one is judged fresh)."""
        if not (np is not None and self._sess is not None) and not self.ok:
            # allow reset() before ok is set during __init__
            pass
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._buf = np.zeros(0, dtype=np.float32)
        self._context = np.zeros(self.CONTEXT, dtype=np.float32)
        self._last_prob = 0.0

    def _to_mono16k(self, pcm_bytes, channels, rate):
        """Device-format int16 PCM -> 16 kHz mono float32 in [-1, 1]."""
        a = np.frombuffer(pcm_bytes, dtype=np.int16)
        if a.size == 0:
            return np.zeros(0, dtype=np.float32)
        if channels > 1:
            a = a.reshape(-1, channels).mean(axis=1)
        a = a.astype(np.float32) / 32768.0
        if rate != 16000 and a.size:
            n = int(round(a.size * 16000 / rate))
            if n <= 0:
                return np.zeros(0, dtype=np.float32)
            a = np.interp(np.linspace(0, a.size - 1, n),
                          np.arange(a.size), a).astype(np.float32)
        return a

    def speech_prob(self, pcm_bytes, channels, rate):
        """Speech probability (0..1) for this frame, or None if VAD is off.
        Buffers across calls so short frames still get judged on 512-chunks;
        between chunks it carries the last probability (stable, no flapping)."""
        if not self.ok:
            return None
        try:
            self._buf = np.concatenate(
                [self._buf, self._to_mono16k(pcm_bytes, channels, rate)])
            ran = False
            best = 0.0
            while self._buf.size >= self.CHUNK:
                chunk = self._buf[:self.CHUNK]
                self._buf = self._buf[self.CHUNK:]
                # Prepend the 64-sample context from the previous step, as
                # Silero v5 requires (input = 64 context + 512 new = 576).
                inp = np.concatenate([self._context, chunk]).reshape(1, -1)
                self._context = chunk[-self.CONTEXT:]
                out, self._state = self._sess.run(
                    None, {"input": inp, "state": self._state,
                           "sr": self._SR})
                best = max(best, float(out[0][0]))
                ran = True
            if ran:
                self._last_prob = best
            return self._last_prob
        except Exception:  # noqa: BLE001 - never let VAD crash the audio thread
            return None


# ------------------------- live (continuous) mode -------------------------- #

class LiveEngine:
    """Continuously listens; on each silence gap, transcribes + auto-answers."""

    def __init__(self):
        """Set up empty live-mode state. The audio stream, VAD gate, and worker
        thread are created later in start(); the utterance buffer + silence/
        duration counters are what _cb accumulates between flushes."""
        self._pa = None
        self._stream = None
        self.active = False
        self.smart_auto = False    # True = Smart Auto-Detect mode (hysteresis + pre-roll + filler guard)
        self._speech = []          # PCM chunks of the current utterance
        self._preroll = deque()    # recent (pcm, frame_ms) chunks before start triggers
        self._preroll_ms = 0.0
        self._pending = []         # candidate voiced frames before start_ms confirmed
        self._pending_voiced_ms = 0.0
        self._pending_gap_ms = 0.0
        self._voiced_ms = 0.0      # total voiced ms inside the active utterance
        self._silence_ms = 0.0     # trailing silence so far (ms)
        self._utt_ms = 0.0         # length of the current utterance (ms)
        self._have_speech = False  # has speech started in this utterance?
        self._last_hearing = False
        self._channels = 2
        self._rate = 48000
        self._dev_name = ""
        self._last_dev_check = 0.0
        self._q = queue.Queue()
        self._open_done = None    # set when the worker finishes the open
        self._open_result = None  # True on success, else the exception
        self._vad = None          # Silero VAD gate (lazily built on start)
        self._start_lock = threading.Lock()  # serializes start() entry
        self._starting = False    # True while a start() is still in flight

    def _open(self, attempts=3):
        """(Re)open the loopback stream on the current default output.

        Retries a few times because WASAPI intermittently fails to open with
        -9999 'Unanticipated host error'; a fresh PyAudio instance usually
        clears it.
        """
        last_err = None
        for i in range(attempts):
            try:
                self._pa = pyaudio.PyAudio()
                dev = find_loopback_device(self._pa)
                self._dev_name = dev["name"]
                self._channels = int(dev["maxInputChannels"])
                self._rate = int(dev["defaultSampleRate"])
                self._stream = self._pa.open(
                    format=pyaudio.paInt16, channels=self._channels,
                    rate=self._rate, frames_per_buffer=1024, input=True,
                    input_device_index=dev["index"], stream_callback=self._cb)
                self._stream.start_stream()
                log.info("live capturing from: %s (%dch %dHz)", self._dev_name,
                         self._channels, self._rate)
                return
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.warning("live open attempt %d/%d failed: %s",
                            i + 1, attempts, e)
                self._close_stream()
                time.sleep(0.4)
        raise last_err if last_err else RuntimeError("live open failed")

    def _close_stream(self):
        """Tear down the audio stream + PyAudio host. Runs on the worker thread
        that owns them (their COM apartment); errors are ignored on teardown."""
        try:
            if self._stream:
                self._stream.stop_stream()
                self._stream.close()
        except Exception:  # noqa: BLE001
            pass
        self._stream = None
        try:
            if self._pa:
                self._pa.terminate()
        except Exception:  # noqa: BLE001
            pass
        self._pa = None

    def _reset_buffers(self):
        """Reset all utterance, pending-start, and pre-roll buffers."""
        self._speech = []
        self._preroll.clear()
        self._preroll_ms = 0.0
        self._pending = []
        self._pending_voiced_ms = 0.0
        self._pending_gap_ms = 0.0
        self._voiced_ms = 0.0
        self._silence_ms = 0.0
        self._utt_ms = 0.0
        self._have_speech = False
        if self._last_hearing:
            self._last_hearing = False
            STATE.update(auto_hearing=False)

    def start(self, smart_auto=False):
        """Begin continuous live mode or Smart Auto-Detect mode.

        When `smart_auto=True`: uses hysteresis Silero VAD, a ~400 ms pre-roll
        ring buffer, sustained start confirmation (ignores blips/coughs),
        filler-pause grace for short 'hmm...'/'aah...' starts, trailing silence
        trimming, and transcript filler stripping/filtering."""
        with self._start_lock:
            if self.active or self._starting or np is None:
                if np is None:
                    STATE.update(
                        answer="Live mode needs numpy (pip install numpy).")
                return
            if not (CONTROLLER.ready and CONTROLLER.transcriber):
                return
            self._starting = True
        try:
            self.smart_auto = bool(smart_auto)
            self._reset_buffers()
            self._last_dev_check = time.time()
            # Build the Silero VAD gate once (kept for the process). If it can't
            # load, _vad.ok stays False and _cb falls back to the loudness gate.
            if (config.LIVE_VAD or self.smart_auto) and self._vad is None:
                self._vad = VadGate()
            if self._vad is not None:
                self._vad.reset()
            self._open_result = None
            self._open_done = threading.Event()
            self.active = True
            threading.Thread(target=self._run, daemon=True).start()
            self._open_done.wait(6.0)
            if self._open_result is not True:
                self.active = False
                self.smart_auto = False
                e = self._open_result
                log.error("live/auto start failed: %s", e)
                label = "Auto Detect" if smart_auto else "Live mode"
                STATE.update(mode="idle", status="idle",
                             auto_detect=False, auto_hearing=False,
                             answer=f"{label} could not start - the audio "
                             "device is busy or was just changed. Make sure "
                             "sound is playing on your default output device, "
                             f"then try again. ({e})")
                return
            if self.smart_auto:
                CONTROLLER.mode = "auto"
                STATE.update(mode="auto", status="idle", transcript="",
                             auto_detect=True, auto_hearing=False,
                             capture="auto-detect (smart VAD)",
                             answer="Auto Detect ON - listening for questions (ignores hmm/aah fillers)...")
                log.info("smart auto-detect started (%dch %dHz, vad=%s)",
                         self._channels, self._rate,
                         bool(self._vad and self._vad.ok))
            else:
                CONTROLLER.mode = "live"
                STATE.update(mode="live", status="idle", transcript="",
                             auto_detect=False, auto_hearing=False,
                             capture="live",
                             answer="Live mode ON - listening continuously...")
                log.info("live started (%dch %dHz)", self._channels, self._rate)
        finally:
            with self._start_lock:
                self._starting = False

    def _trim_trailing_silence(self, chunks, keep_ms=250.0):
        """Trim excess trailing silence from a flushed Smart Auto utterance so
        STT runs faster and cleaner while keeping a short natural tail."""
        if not chunks or self._silence_ms <= keep_ms:
            return chunks
        excess_ms = self._silence_ms - keep_ms
        trimmed = 0.0
        out = list(chunks)
        while len(out) > 1 and trimmed < excess_ms:
            item = out[-1]
            # chunks in smart_auto store (pcm, frame_ms) tuples
            if isinstance(item, tuple):
                _pcm, fms = item
                if trimmed + fms > excess_ms:
                    break
                out.pop()
                trimmed += fms
            else:
                break
        return out

    def _flush(self):
        """Hand the current buffer to the worker if it's long enough."""
        if self.smart_auto:
            raw_chunks = self._trim_trailing_silence(self._speech, keep_ms=250.0)
            utter = b"".join(c[0] if isinstance(c, tuple) else c for c in raw_chunks)
            voiced_ms = self._voiced_ms
            dur_ms = self._utt_ms
            ok = voiced_ms >= config.AUTO_MIN_VOICED_MS and bool(utter)
            self._reset_buffers()
            if self._vad is not None:
                self._vad.reset()
            if ok:
                log.info("auto flush: %.0fms total, %.0fms voiced", dur_ms, voiced_ms)
                if self._q.qsize() >= 1:
                    try:
                        self._q.get_nowait()
                    except queue.Empty:
                        pass
                self._q.put((utter, self._channels, self._rate, True))
            return

        utter = b"".join(c[0] if isinstance(c, tuple) else c for c in self._speech)
        dur_ms = self._utt_ms
        self._reset_buffers()
        if self._vad is not None:
            self._vad.reset()   # next utterance judged from a clean state
        if dur_ms >= config.LIVE_MIN_MS and utter:
            if self._q.qsize() >= 1:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    pass
            self._q.put((utter, self._channels, self._rate, False))

    def _cb_smart_auto(self, in_data, peak, prob, frame_ms):
        """Smart Auto-Detect state machine (runs on audio thread):
          LISTENING -> hysteresis start confirmation (auto_start_ms voiced)
                    -> prepends ~400ms pre-roll so first syllable is intact
          SPEAKING  -> keeps lower end threshold (hysteresis)
                    -> short starts (<1600ms voiced, e.g. 'hmm...') wait an
                       extra grace pause (auto_short_grace_ms) so a following
                       question merges seamlessly into ONE utterance!
                    -> normal questions end on auto_end_silence_ms pause.
        """
        # Dual-threshold hysteresis (Silero VAD or loudness fallback).
        if prob is not None:
            start_hit = prob >= config.AUTO_VAD_START
            cont_hit = prob >= config.AUTO_VAD_END
        else:
            start_hit = peak >= config.LIVE_THRESHOLD
            cont_hit = peak >= int(config.LIVE_THRESHOLD * 0.65)

        if not self._have_speech:
            if not self._pending:
                # Maintain rolling pre-roll ring buffer before speech starts.
                self._preroll.append((in_data, frame_ms))
                self._preroll_ms += frame_ms
                while self._preroll and self._preroll_ms > config.AUTO_PREROLL_MS:
                    _old, old_ms = self._preroll.popleft()
                    self._preroll_ms -= old_ms
            if start_hit:
                self._pending.append((in_data, frame_ms))
                self._pending_voiced_ms += frame_ms
                self._pending_gap_ms = 0.0
                if self._pending_voiced_ms >= config.AUTO_START_MS:
                    # Confirmed speech start! Prepend pre-roll + pending frames.
                    self._have_speech = True
                    self._speech = list(self._preroll) + self._pending
                    self._utt_ms = self._preroll_ms + sum(x[1] for x in self._pending)
                    self._voiced_ms = self._pending_voiced_ms
                    self._silence_ms = 0.0
                    self._pending = []
                    self._pending_voiced_ms = 0.0
                    self._pending_gap_ms = 0.0
                    self._preroll.clear()
                    self._preroll_ms = 0.0
                    if not self._last_hearing:
                        self._last_hearing = True
                        STATE.update(auto_hearing=True)
            elif self._pending:
                # Allow tiny brief dips (<=120ms) inside a syllable onset.
                self._pending.append((in_data, frame_ms))
                self._pending_gap_ms += frame_ms
                if self._pending_gap_ms > 120.0:
                    # False alarm (click/cough/blip): fold back into pre-roll & discard.
                    for item in self._pending:
                        self._preroll.append(item)
                        self._preroll_ms += item[1]
                    while self._preroll and self._preroll_ms > config.AUTO_PREROLL_MS:
                        _old, old_ms = self._preroll.popleft()
                        self._preroll_ms -= old_ms
                    self._pending = []
                    self._pending_voiced_ms = 0.0
                    self._pending_gap_ms = 0.0
            return

        # Currently in SPEAKING state.
        self._speech.append((in_data, frame_ms))
        self._utt_ms += frame_ms
        if cont_hit:
            self._voiced_ms += frame_ms
            self._silence_ms = 0.0
        else:
            self._silence_ms += frame_ms

        # Adaptive end-of-question pause:
        # Short utterances (<1.6s voiced, e.g. 'hmm...' / 'aah, um...') get an
        # extended grace pause so the real question that follows stays merged!
        pause_needed = (
            config.AUTO_SHORT_GRACE_MS
            if self._voiced_ms < 1600.0
            else config.AUTO_END_SILENCE_MS
        )
        # Smart Auto-Detect ALWAYS auto-endpoints on silence (never blocked by
        # live_mute_to_send, which belongs to manual Live mode only).
        if self._silence_ms >= pause_needed or self._utt_ms >= config.AUTO_MAX_MS:
            self._flush()

    def _cb(self, in_data, n, t, s):
        """PortAudio callback (runs on the audio thread, must be fast)."""
        if not self.active:
            return (in_data, pyaudio.paComplete)
        if CONTROLLER.muted:
            if self._have_speech and self._speech:
                self._flush()
            elif self._speech or self._pending:
                self._reset_buffers()
            return (in_data, pyaudio.paContinue)
        arr = np.frombuffer(in_data, dtype=np.int16)
        peak = int(np.abs(arr).max()) if arr.size else 0
        frame_ms = (arr.size / max(self._channels, 1)) / \
            max(self._rate, 1) * 1000
        prob = (self._vad.speech_prob(in_data, self._channels, self._rate)
                if self._vad is not None else None)
        if self.smart_auto:
            self._cb_smart_auto(in_data, peak, prob, frame_ms)
            return (in_data, pyaudio.paContinue)
        is_speech = (prob >= config.LIVE_VAD_THRESHOLD if prob is not None
                     else peak >= config.LIVE_THRESHOLD)
        if is_speech:
            self._speech.append(in_data)
            self._silence_ms = 0.0
            self._have_speech = True
            self._utt_ms += frame_ms
        elif self._have_speech:
            self._speech.append(in_data)
            self._silence_ms += frame_ms
            self._utt_ms += frame_ms
        if self._have_speech:
            if config.LIVE_MUTE_TO_SEND:
                if self._utt_ms >= config.LIVE_MUTE_MAX_MS:
                    self._flush()
            elif (self._silence_ms >= config.LIVE_SILENCE_MS
                  or self._utt_ms >= config.LIVE_MAX_MS):
                self._flush()
        return (in_data, pyaudio.paContinue)

    def _run(self):
        """The live worker thread: initialize COM, open + own the audio stream
        for the whole session, then loop pulling captured utterances off the
        queue and answering each. Cleans up the stream + COM on exit."""
        # WASAPI needs COM initialized on the thread that opens the stream.
        # This long-lived worker owns the stream for the whole live session,
        # so it works regardless of what thread called start() (PC or phone).
        com = False
        try:
            try:
                ctypes.windll.ole32.CoInitializeEx(None, 0)
                com = True
            except Exception:  # noqa: BLE001
                pass
            opened = False
            try:
                self._open()
                self._open_result = True
                opened = True
            except Exception as e:  # noqa: BLE001
                log.exception("live open failed")
                self._open_result = e
            if self._open_done:
                self._open_done.set()
            if not opened:
                return
            while self.active:
                try:
                    item = self._q.get(timeout=0.3)
                except queue.Empty:
                    self._maybe_reconnect()
                    continue
                if len(item) == 4:
                    utter, ch, rate, is_auto = item
                else:
                    utter, ch, rate = item
                    is_auto = False
                try:
                    self._process(utter, ch, rate, is_auto=is_auto)
                except Exception:  # noqa: BLE001
                    log.exception("live process error")
        finally:
            self._close_stream()
            if com:
                try:
                    ctypes.windll.ole32.CoUninitialize()
                except Exception:  # noqa: BLE001
                    pass

    def _maybe_reconnect(self):
        """Auto-recover when the output device changes or the stream stalls,
        so live mode survives switching speakers/headsets."""
        if not self.active or time.time() - self._last_dev_check < 5:
            return
        self._last_dev_check = time.time()
        stalled = self._stream is None or not self._stream.is_active()
        changed = False
        if not stalled:
            try:
                pa = pyaudio.PyAudio()  # fresh instance sees device changes
                try:
                    changed = find_loopback_device(pa)["name"] != self._dev_name
                finally:
                    pa.terminate()
            except Exception:  # noqa: BLE001
                pass
        if not (stalled or changed):
            return
        log.info("live: %s; reconnecting",
                 "stream stalled" if stalled else "output device changed")
        self._close_stream()
        self._reset_buffers()
        try:
            self._open()
        except Exception:  # noqa: BLE001
            log.exception("live reconnect failed; will retry")

    def _process(self, raw, ch, rate, is_auto=False):
        """Answer one captured live/auto utterance, serialized with CONTROLLER.busy."""
        with CONTROLLER._lock:
            if CONTROLLER.busy:
                return
            CONTROLLER.busy = True
        try:
            self._process_locked(raw, ch, rate, is_auto=is_auto)
        finally:
            CONTROLLER.busy = False

    def _process_locked(self, raw, ch, rate, is_auto=False):
        """Transcribe a live utterance and answer it (topic/mode/engine/context
        all apply), streaming the answer into STATE and adding it to history."""
        raw, ch, rate = downmix_for_whisper(raw, ch, rate)
        raw = normalize_pcm(raw)
        path = os.path.join(tempfile.gettempdir(),
                            f"live_{int(time.time()*1000)}.wav")
        with wave.open(path, "wb") as wf:
            wf.setnchannels(ch)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(raw)
        # In Auto mode with Nav ON and a real Q&A already on screen, transcribe
        # and answer quietly in the background without touching the display.
        snap_now = STATE.snapshot()
        bg_hold = bool(
            is_auto
            and snap_now.get("auto_nav")
            and snap_now.get("nav_count", 0) > 0
            and (snap_now.get("transcript") or "").strip()
            and (snap_now.get("answer") or "").strip()
        )
        if not bg_hold:
            STATE.update(status="processing")
        # Live uses a smaller beam for speed (short utterances). The _stt.STT
        # facade routes to the selected provider; the WAV is kept on failure.
        t_hear = time.monotonic()
        try:
            text = _stt.STT.text(path, beam_size=config.LIVE_BEAM,
                            vocab=CONTROLLER.vocab_hint())
        except STTError as e:
            STATE.update(status="idle",
                         answer=f"Transcription failed: {e}. Recording kept: "
                                f"{path}.")
            return
        hear_secs = time.monotonic() - t_hear
        audio_dur = len(raw) / rate if rate else 0
        log.info("live transcribe: %.1fs audio, heard in %.3fs",
                 audio_dur, hear_secs)
        try:
            os.remove(path)
        except OSError:
            pass
        if not text:
            if not bg_hold:
                STATE.update(status="idle", auto_hearing=False)
            else:
                STATE.update(auto_hearing=False)
            return
        if is_auto and config.AUTO_STRIP_FILLERS:
            if is_filler_only(text):
                log.info("auto: ignored filler-only utterance (%r)", text)
                if not bg_hold:
                    STATE.update(status="idle", auto_hearing=False)
                else:
                    STATE.update(auto_hearing=False)
                return
            cleaned = strip_fillers(text)
            if cleaned != text:
                log.info("auto: stripped fillers %r -> %r", text, cleaned)
            text = cleaned
            if not text:
                if not bg_hold:
                    STATE.update(status="idle", auto_hearing=False)
                else:
                    STATE.update(auto_hearing=False)
                return
        if config.STT_ALWAYS_ENGLISH:
            text = to_english_letters(text)
        composed = CONTROLLER.compose(text)
        cap_tag = "auto-detect" if is_auto else "live"
        if not bg_hold:
            CONTROLLER.last_question = text
            CONTROLLER.last_source = "voice"
            STATE.update(status="processing", transcript=text,
                         auto_hearing=False,
                         answer="Thinking...", elapsed="",
                         capture=f"{cap_tag}  |  {CONTROLLER.topic} / "
                         f"{CONTROLLER.answer_mode} / {CONTROLLER.engine}")
        else:
            STATE.update(auto_hearing=False)
        ok = False
        elapsed = ""
        usage = {}
        t0 = time.monotonic()
        try:
            answer = ask_llm(composed, style=CONTROLLER.style(),
                             engine=CONTROLLER.engine,
                             history=CONTROLLER.recent_context(),
                             max_tokens=CONTROLLER.mode_max_tokens(),
                             race=CONTROLLER.race_providers(), usage=usage,
                             on_delta=(None if bg_hold else
                                       lambda t: STATE.update(answer=t)))
            ok = True
        except requests.exceptions.ConnectionError:
            answer = "Could not reach the model."
        except Exception as e:  # noqa: BLE001
            answer = f"Error: {e}"
        elapsed = timing_phrase(hear_secs, "heard", time.monotonic() - t0)
        who = CONTROLLER.answered_by(usage) if ok else None
        if who and elapsed:
            elapsed += f"  ·  by {who}"
        if bg_hold:
            # Keep the currently displayed Q&A untouched; store the new Q&A
            # so mouse Back/Forward (or ◀/▶ buttons) reveal it instantly.
            if ok:
                CONTROLLER.remember(text, answer)
                STATE.add_history_background(text, answer)
                log.info("auto bg answered & queued (%d chars, %s)",
                         len(text), elapsed)
            else:
                log.warning("auto bg answer failed: %s", answer[:120])
            return
        if ok:
            CONTROLLER.remember(text, answer)
            STATE.add_history(text, answer)
            if is_auto and STATE.auto_nav:
                STATE.update(nav_index=max(0, len(STATE.history) - 1),
                             nav_unread=0)
        STATE.update(status="idle", transcript=text, answer=answer,
                     elapsed=elapsed)
        log.info("live answered (%d chars, %s)", len(text), elapsed)

    def stop(self):
        """End live / Smart Auto-Detect mode. Signals the worker to close the
        audio stream on its own COM thread."""
        if not self.active:
            return
        was_auto = self.smart_auto
        self.active = False
        self.smart_auto = False
        self._last_hearing = False
        if CONTROLLER.mode in ("live", "auto"):
            CONTROLLER.mode = "idle"
        msg = "Auto Detect OFF." if was_auto else "Live mode OFF."
        STATE.update(mode="idle", status="idle",
                     auto_detect=False, auto_hearing=False, answer=msg)
        log.info("%s stopped", "smart auto-detect" if was_auto else "live")


LIVE = LiveEngine()


