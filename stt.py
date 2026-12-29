"""Speech-to-text layer: local faster-whisper Transcriber, transcript
cleanup/hallucination guards, and pluggable cloud STT adapters."""

import json
import os
import re
import time

import requests

import config
from config import log
from llm import HTTP

_JUNK_TRANSCRIPTS = {
    "you", "bye", "so", "the", "thank you", "thanks for watching",
    "thank you for watching", "thanks for listening", "please subscribe",
    "subscribe", "like and subscribe", "see you next time",
    "see you in the next video",
}

config.register_cuda_dlls()
try:
    from faster_whisper import WhisperModel
except ImportError as _exc:
    WhisperModel = None
    log.error("faster-whisper not installed: %s", _exc)

try:
    import numpy as np
except ImportError:
    np = None

def clean_transcript(text):
    """Normalize whitespace; drop transcripts that are pure Whisper noise."""
    text = " ".join(text.split())
    if text.lower().strip(" .!?,") in _JUNK_TRANSCRIPTS:
        return ""
    return text


# Standalone spoken filler tokens ("hmm", "aah", "um", "uh", "er", ...).
# Matched strictly on word boundaries so real words ("ahead", "server", "sum",
# "html") are never touched.
_FILLER_TOKEN = (
    r"(?:h+m+|m+m+|m+h+m+|u+h+|u+m+|e+r+m*|a+h+|e+h+|o+h+|h+a+h+|h+u+h+)"
)
_LEADING_FILLER_RE = re.compile(
    rf"^(?:{_FILLER_TOKEN}(?:\s*[,.\-;:!?…]+|\s+))+", re.IGNORECASE
)
_TRAILING_FILLER_RE = re.compile(
    rf"(?:[,.\-;:…]*\s+{_FILLER_TOKEN}\s*[,.!?;:…]*)+$", re.IGNORECASE
)
_ONLY_FILLER_RE = re.compile(
    rf"^(?:[\s,.\-;:!?…]*{_FILLER_TOKEN})+[\s,.\-;:!?…]*$", re.IGNORECASE
)


def is_filler_only(text):
    """Return True if text is empty or consists solely of hesitation fillers
    such as 'hmm', 'aah', 'um', 'uh', 'er', 'mhm' (with punctuation)."""
    s = " ".join((text or "").split())
    if not s:
        return True
    if not re.search(r"[a-zA-Z0-9]", s):
        return True
    return bool(_ONLY_FILLER_RE.match(s))


def strip_fillers(text):
    """Remove leading and trailing hesitation fillers ('hmm', 'aah', 'um', 'uh',
    etc.) while keeping the actual question intact and clean.

    Examples:
      'Hmm... aah, what is Oracle ROWNUM?' -> 'What is Oracle ROWNUM?'
      'Explain left join, hmm...'          -> 'Explain left join'
      'hmm aah um'                         -> ''
    """
    s = " ".join((text or "").split())
    if not s:
        return ""
    if is_filler_only(s):
        return ""
    had_lead = False
    while True:
        new_s = _LEADING_FILLER_RE.sub("", s).lstrip(" ,.-;:…")
        if new_s == s:
            break
        had_lead = True
        s = new_s
    while True:
        # Preserve a trailing '?' if the question itself ended with one.
        ends_q = s.rstrip().endswith("?")
        new_s = _TRAILING_FILLER_RE.sub("", s).rstrip(" ,.-;:…")
        if new_s == s:
            break
        s = new_s
        if ends_q and s and not s.endswith(("?", "!", ".")):
            s += "?"
    s = s.strip()
    if is_filler_only(s):
        return ""
    if had_lead and s and s[0].islower():
        s = s[0].upper() + s[1:]
    return s


def reject_hallucination(text):
    """Drop the repetition loops STT models fall into on silence/noise (the
    classic endless "no no no"). Real speech never repeats a single word to
    the exclusion of everything else, so a transcript that is one word
    repeated end-to-end, or dominated by one repeated word, is a
    hallucination - treat it as empty, like the local path's per-segment
    no-speech filter already does. Cloud providers only return text (no
    per-segment confidence), so the pattern has to be detected in text."""
    if not text:
        return text
    words = re.findall(r"[a-z']+", text.lower())
    if len(words) < 8:              # too short to be a repetition loop
        return text
    counts = {}
    for w in words:
        counts[w] = counts.get(w, 0) + 1
    top, n = max(counts.items(), key=lambda kv: kv[1])
    if n == len(words) or (n >= 8 and n >= len(words) * 0.5):
        return ""
    return text


def merge_segments(segments):
    """Join Whisper segments, dropping likely-hallucinated ones and
    collapsing the repetition loops Whisper falls into on noisy audio."""
    parts = []
    prev = ""
    for seg in segments:
        t = (getattr(seg, "text", "") or "").strip()
        if not t:
            continue
        # High no-speech probability + low confidence = invented from noise.
        if (getattr(seg, "no_speech_prob", 0.0) > 0.6
                and getattr(seg, "avg_logprob", 0.0) < -1.0):
            continue
        if t.lower() == prev.lower():  # repetition loop
            continue
        parts.append(t)
        prev = t
    return clean_transcript(" ".join(parts))


def apply_corrections(text):
    """Fix common Whisper mis-hearings of tech terms (whole-word, case-
    insensitive), e.g. 'sequel' -> 'SQL', 'get hub' -> 'GitHub'."""
    for pat, val in config._CORRECTIONS:
        text = pat.sub(val, text)
    return text


def normalize_pcm(raw, target=0.95, floor=250, max_gain=8.0):
    """Boost quiet mono int16 audio toward a target peak so Whisper hears it
    better. Leaves silence/noise (below `floor`) and already-loud audio alone,
    and caps the gain so background hiss isn't blown up."""
    if np is None or not config.AUDIO_NORMALIZE or not raw:
        return raw
    arr = np.frombuffer(raw, dtype=np.int16)
    if not arr.size:
        return raw
    peak = int(np.abs(arr).max())
    tgt = target * 32767
    if peak < floor or peak >= tgt:
        return raw
    gain = min(tgt / peak, max_gain)
    out = np.clip(arr.astype(np.float32) * gain, -32768, 32767).astype(np.int16)
    return out.tobytes()


class Transcriber:
    """Wraps a faster-whisper model. transcribe() takes a WAV path and returns
    cleaned, corrected text. One instance is created at startup and reused for
    both voice mode and live mode."""

    def __init__(self, model_size=config.WHISPER_MODEL_SIZE, device=None):
        """Load the faster-whisper model once (slow) for reuse. Tries the GPU
        first when configured (much faster), and transparently falls back to
        CPU+int8 if CUDA isn't usable - so the app always starts. `device`
        ('auto'/'cuda'/'cpu') overrides the configured default, for the in-app
        device switch."""
        self.device = "cpu"
        self.model = self._load(model_size, device or config.WHISPER_DEVICE)

    def _load(self, model_size, want):
        """Build the model on the requested device (`want`: auto/cuda/cpu).
        'auto'/'cuda' try CUDA (float16) first; any failure - including the
        common missing-cuBLAS/cuDNN DLL, which only shows up at inference time -
        falls back to CPU. 'cpu' skips the GPU entirely. Each candidate is
        validated with a tiny real decode so a broken GPU can't slip through and
        crash later."""
        candidates = []
        if want in ("auto", "cuda"):
            candidates.append(("cuda", config.WHISPER_COMPUTE_CUDA))
        candidates.append(("cpu", config.WHISPER_COMPUTE_CPU))
        last = None
        for device, compute in candidates:
            try:
                model = WhisperModel(model_size, device=device,
                                     compute_type=compute)
                if np is not None:   # validate: a real decode loads CUDA libs
                    segs, _ = model.transcribe(
                        np.zeros(8000, dtype=np.float32), beam_size=1,
                        language=config.WHISPER_LANGUAGE, vad_filter=False,
                        condition_on_previous_text=False)
                    for _ in segs:
                        pass
                self.device = device
                log.info("whisper '%s' on %s (%s)", model_size, device, compute)
                return model
            except Exception as e:  # noqa: BLE001
                last = e
                log.warning("whisper load on %s failed (%s); trying next",
                            device, str(e)[:120])
        raise last if last else RuntimeError("whisper failed to load")

    def warmup(self):
        """Run one throwaway decode on silence at startup. The very first real
        transcription otherwise pays a one-time cost (kernel/model allocation),
        which shows up as a slow first answer. Doing it here moves that cost to
        load time, so the user's first question is as fast as the rest."""
        try:
            if np is None:
                return
            silence = np.zeros(8000, dtype=np.float32)  # 0.5s at 16 kHz
            segs, _ = self.model.transcribe(
                silence, beam_size=1, language=config.WHISPER_LANGUAGE,
                vad_filter=False, condition_on_previous_text=False)
            for _ in segs:   # segments are lazy; iterate to force the decode
                pass
            log.info("whisper warmed up")
        except Exception:  # noqa: BLE001 - warmup is best-effort, never fatal
            log.exception("whisper warmup skipped")

    def transcribe(self, wav_path, beam_size=None, vocab=None):
        """WAV file -> text. Forces the language, biases the decoder with the
        vocab hint, drops likely hallucinations, then applies the mis-hearing
        corrections. `beam_size` lets live mode decode faster than voice mode."""
        segments, info = self.model.transcribe(
            wav_path,
            vad_filter=config.WHISPER_VAD,
            beam_size=beam_size or config.WHISPER_BEAM,   # higher = more accurate
            language=config.WHISPER_LANGUAGE,             # skip language detection
            # Bias the decoder toward our tech vocabulary. `hotwords` is the
            # purpose-built keyword-boosting knob: unlike initial_prompt it
            # applies to the WHOLE utterance (not just the first 30s window), so
            # terms like XML / Mockito / pom.xml are recognised throughout.
            hotwords=vocab or config.WHISPER_VOCAB,
            condition_on_previous_text=False,      # avoid hallucination drift
            compression_ratio_threshold=2.4,       # drop gibberish
            log_prob_threshold=-1.0,
            no_speech_threshold=0.6,
        )
        text = apply_corrections(merge_segments(segments))
        log.info("whisper lang=%s beam=%s -> %d chars",
                 getattr(info, "language", "?"), beam_size or config.WHISPER_BEAM,
                 len(text))
        return text


# ------------------------- STT provider layer ------------------------------- #
#
# A thin, accuracy-focused abstraction over the existing local Transcriber:
# every provider receives the SAME recorded WAV and returns the same
# TranscriptResult, so the rest of the app (controller, UIs, phone page) does
# not know or care which engine ran. The local faster-whisper path is wrapped
# as-is - its code above is untouched and remains the offline default.
#
# Adding a provider later:
#   1. subclass STTProvider, implement transcribe(wav_path, options)
#   2. register it in STT_PROVIDER_CLASSES / a config entry
#   3. it appears in the STT dropdown (when configured) - nothing else changes.


class STTError(Exception):
    """A provider failure, already phrased for the user (shown as the answer
    on the phone/PC; the recording is kept so nothing is lost)."""

    def __init__(self, message, provider=None, status=None):
        super().__init__(message)
        self.provider = provider
        self.status = status


class TranscriptResult:
    """What every STT provider returns. `text` is the only required field -
    everything else is filled when the provider supplies it and left as None
    otherwise (missing capabilities never break the app)."""

    def __init__(self, text, provider=None, language=None, duration=None,
                 words=None, segments=None, speakers=None, confidence=None,
                 metadata=None):
        self.text = text or ""
        self.provider = provider          # 'local' | 'elevenlabs' | ...
        self.language = language          # detected/forced language code
        self.duration = duration          # audio duration, seconds
        self.words = words                # [{'text','start','end','speaker'?}]
        self.segments = segments          # [{'text','start','end'}]
        self.speakers = speakers          # ['speaker_0', ...] when diarized
        self.confidence = confidence      # 0..1 when the API reports one
        self.metadata = metadata or {}     # provider-specific extras

    def __repr__(self):  # pragma: no cover - debug aid
        return (f"<TranscriptResult {self.provider!r} {len(self.text)} chars, "
                f"{len(self.words or [])} words>")


class STTProvider:
    """Base class for speech-to-text providers. Subclasses implement
    transcribe() and return a TranscriptResult; they raise STTError with a
    user-ready message for anything that fails (bad key, network, rate limit,
    unexpected response...). Providers must be stateless across calls."""

    #: capabilities advertised to the UI (all optional)
    capabilities = ()

    name = "base"

    def transcribe(self, wav_path, options=None):
        """wav_path: the app's mono 16 kHz WAV (the existing recording
        pipeline's output). options: dict with 'vocab' (the existing
        hotwords hint), 'language', 'beam_size'. Return TranscriptResult."""
        raise NotImplementedError


class LocalSTTProvider(STTProvider):
    """The existing local faster-whisper Transcriber, wrapped unchanged.
    Offline, no key, same vocab/hotwords behavior as before - including the
    hallucination filtering and the mis-hearing corrections map."""

    name = "local"
    capabilities = ("vocabulary", "batch", "language")

    def __init__(self, transcriber):
        self.transcriber = transcriber   # the shared Transcriber instance

    def transcribe(self, wav_path, options=None):
        options = options or {}
        text = self.transcriber.transcribe(
            wav_path,
            beam_size=options.get("beam_size"),
            vocab=options.get("vocab"))
        return TranscriptResult(text, provider=self.name)


def _stt_word_count_check(payload, provider):
    """Common guard: a 200 response with no usable text is an empty
    transcription, not a crash - phrase it for the user."""
    text = str(payload.get("text") or "").strip()
    if not text:
        raise STTError(f"{provider}: the audio was transcribed as empty - "
                       "no speech was recognized. Try again or use another "
                       "STT provider.", provider=provider)
    return text


class OpenAICompatSTTProvider(STTProvider):
    """Generic adapter for every OpenAI-compatible /audio/transcriptions
    endpoint: OpenAI, Groq (whisper-large-v3(-turbo)), Together AI, or a
    self-hosted server. Verified request: multipart file + model (+ language,
    prompt, response_format=verbose_json, timestamp_granularities[])."""

    name = "openai"
    capabilities = ("batch", "word_timestamps", "segment_timestamps",
                    "language", "vocabulary")

    def __init__(self, cfg):
        self.base_url = str(cfg.get("base_url", "")).rstrip("/")
        self.model = str(cfg.get("model", ""))
        self.api_key = str(cfg.get("api_key", ""))
        self.word_timestamps = bool(cfg.get("word_timestamps", True))

    def transcribe(self, wav_path, options=None):
        if not self.base_url or not self.model:
            raise STTError("OpenAI-compatible STT: set base_url and model "
                           "in config.json (stt_providers.openai).",
                           provider=self.name)
        options = options or {}
        with open(wav_path, "rb") as f:
            files = {"file": ("clip.wav", f, "audio/wav")}
            data = {"model": self.model, "response_format": "verbose_json"}
            if options.get("language"):
                data["language"] = options["language"]
            if options.get("vocab"):
                # The OpenAI prompt is limited to 224 tokens; keep the hint
                # short so it biases recognition without filling the budget.
                hint = ", ".join(options["vocab"].split(","))[:800]
                data["prompt"] = f"Technical terms: {hint}"
            if self.word_timestamps:
                data["timestamp_granularities[]"] = "word"
            url = f"{self.base_url}/audio/transcriptions"
            headers = ({"Authorization": f"Bearer {self.api_key}"}
                       if self.api_key else {})
            try:
                resp = HTTP.post(url, files=files, data=data,
                                 headers=headers, timeout=180)
            except requests.exceptions.Timeout:
                raise STTError("OpenAI-compatible STT timed out.", self.name)
            except requests.exceptions.ConnectionError:
                raise STTError("OpenAI-compatible STT: could not reach "
                               f"{self.base_url} - check the base_url or your "
                               "connection.", self.name)
        if resp.status_code == 401:
            raise STTError("OpenAI-compatible STT: API key rejected "
                           "(HTTP 401). Check stt_providers.openai.api_key.",
                           self.name, 401)
        if resp.status_code == 429:
            raise STTError("OpenAI-compatible STT: rate limited (HTTP 429) - "
                           "wait a moment and try again.", self.name, 429)
        if resp.status_code >= 400:
            raise STTError(f"OpenAI-compatible STT error HTTP "
                           f"{resp.status_code}: {resp.text[:200]}",
                           self.name, resp.status_code)
        try:
            payload = resp.json()
        except ValueError:
            raise STTError("OpenAI-compatible STT: unexpected non-JSON "
                           f"response: {resp.text[:200]}", self.name)
        text = _stt_word_count_check(payload, "STT")
        words = [
            {"text": w.get("word", w.get("text", "")),
             "start": w.get("start"), "end": w.get("end")}
            for w in (payload.get("words") or [])
            if w.get("word") or w.get("text")]
        segments = [
            {"text": s.get("text", "").strip(),
             "start": s.get("start"), "end": s.get("end")}
            for s in (payload.get("segments") or []) if s.get("text")]
        return TranscriptResult(
            text, provider=self.name, language=payload.get("language"),
            duration=payload.get("duration"), words=words or None,
            segments=segments or None,
            metadata={"model": self.model, "base_url": self.base_url})


class ElevenLabsSTTProvider(STTProvider):
    """ElevenLabs Scribe (POST /v1/speech-to-text, xi-api-key). Verified:
    multipart file + model_id (+ language_code, diarize,
    timestamps_granularity=word, keyterms); response words carry speaker_id
    and start/end. Keyterms are Scribe's equivalent of the app's vocab."""

    name = "elevenlabs"
    capabilities = ("batch", "word_timestamps", "speakers", "language",
                    "vocabulary", "audio_events")

    def __init__(self, cfg):
        self.api_key = str(cfg.get("api_key", ""))
        self.model = str(cfg.get("model", "") or "scribe_v2")
        self.diarize = bool(cfg.get("diarize", False))
        # base_url defaults to the public API; override for the regional
        # servers (api.us.elevenlabs.io, api.eu.residency.elevenlabs.io, ...).
        self.base_url = str(cfg.get("base_url", "") or
                             "https://api.elevenlabs.io").rstrip("/")

    def transcribe(self, wav_path, options=None):
        if not self.api_key:
            raise STTError("ElevenLabs STT: set stt_providers.elevenlabs."
                           "api_key in config.json.", self.name)
        options = options or {}
        with open(wav_path, "rb") as f:
            files = {"file": ("clip.wav", f, "audio/wav")}
            data = {"model_id": self.model,
                    "timestamps_granularity": "word"}
            if options.get("language"):
                data["language_code"] = options["language"]
            if self.diarize:
                data["diarize"] = "true"
            vocab = options.get("vocab")
            if vocab:
                # Scribe accepts up to 1000 keyterms; reuse the app's hint.
                terms = [t.strip() for t in vocab.split(",") if t.strip()]
                for i, term in enumerate(terms[:999]):
                    data[f"keyterms[{i}]"] = term[:49]
            headers = {"xi-api-key": self.api_key}
            try:
                resp = HTTP.post(f"{self.base_url}/v1/speech-to-text",
                                 files=files, data=data, headers=headers,
                                 timeout=180)
            except requests.exceptions.Timeout:
                raise STTError("ElevenLabs STT timed out.", self.name)
            except requests.exceptions.ConnectionError:
                raise STTError("ElevenLabs STT: could not reach "
                               f"{self.base_url} - check your connection.",
                               self.name)
        if resp.status_code == 401:
            raise STTError("ElevenLabs STT: API key rejected (HTTP 401).",
                           self.name, 401)
        if resp.status_code == 429:
            raise STTError("ElevenLabs STT: rate limited (HTTP 429).",
                           self.name, 429)
        if resp.status_code >= 400:
            raise STTError(f"ElevenLabs STT error HTTP {resp.status_code}: "
                           f"{resp.text[:200]}", self.name, resp.status_code)
        try:
            payload = resp.json()
        except ValueError:
            raise STTError("ElevenLabs STT: unexpected non-JSON response: "
                           f"{resp.text[:200]}", self.name)
        text = _stt_word_count_check(payload, "ElevenLabs STT")
        words = []
        speakers = []
        for w in (payload.get("words") or []):
            if w.get("type") not in ("word", None):
                continue     # skip 'spacing' and 'audio_event' markers
            entry = {"text": w.get("text", ""),
                     "start": w.get("start"), "end": w.get("end")}
            spk = w.get("speaker_id")
            if spk:
                entry["speaker"] = spk
                if spk not in speakers:
                    speakers.append(spk)
            words.append(entry)
        return TranscriptResult(
            text, provider=self.name, language=payload.get("language_code"),
            words=words or None, speakers=speakers or None,
            confidence=payload.get("language_probability"),
            metadata={"model": self.model})


class DeepgramSTTProvider(STTProvider):
    """Deepgram pre-recorded (POST /v1/listen, Authorization: Token ...).
    Verified: raw audio/wav body, query model=nova-3, smart_format, keywords
    (Deepgram's vocab equivalent); response results.channels[].alternatives[]
    with words (start/end/word/speaker) and confidence."""

    name = "deepgram"
    capabilities = ("batch", "word_timestamps", "speakers", "language",
                    "vocabulary", "smart_format")

    def __init__(self, cfg):
        self.api_key = str(cfg.get("api_key", ""))
        self.model = str(cfg.get("model", "") or "nova-3")
        self.base_url = str(cfg.get("base_url", "") or
                            "https://api.deepgram.com").rstrip("/")

    def transcribe(self, wav_path, options=None):
        if not self.api_key:
            raise STTError("Deepgram STT: set stt_providers.deepgram.api_key "
                           "in config.json.", self.name)
        options = options or {}
        params = {"model": self.model, "smart_format": "true",
                  "punctuate": "true"}
        if options.get("language"):
            params["language"] = options["language"]
        else:
            params["language"] = "multi"     # auto-detect across languages
        vocab = options.get("vocab")
        if vocab:
            terms = [t.strip() for t in vocab.split(",") if t.strip()]
            for i, term in enumerate(terms[:99]):
                params[f"keywords[{i}]"] = term[:64]
        headers = {"Authorization": f"Token {self.api_key}",
                   "Content-Type": "audio/wav"}
        with open(wav_path, "rb") as f:
            try:
                resp = HTTP.post(f"{self.base_url}/v1/listen",
                                 params=params, data=f, headers=headers,
                                 timeout=180)
            except requests.exceptions.Timeout:
                raise STTError("Deepgram STT timed out.", self.name)
            except requests.exceptions.ConnectionError:
                raise STTError("Deepgram STT: could not reach "
                               f"{self.base_url} - check your connection.",
                               self.name)
        if resp.status_code == 401:
            raise STTError("Deepgram STT: API key rejected (HTTP 401).",
                           self.name, 401)
        if resp.status_code == 429:
            raise STTError("Deepgram STT: rate limited (HTTP 429) or "
                           "concurrency exceeded.", self.name, 429)
        if resp.status_code >= 400:
            raise STTError(f"Deepgram STT error HTTP {resp.status_code}: "
                           f"{resp.text[:200]}", self.name, resp.status_code)
        try:
            payload = resp.json()
        except ValueError:
            raise STTError("Deepgram STT: unexpected non-JSON response: "
                           f"{resp.text[:200]}", self.name)
        try:
            channel = payload["results"]["channels"][0]
            alt = channel["alternatives"][0]
        except (KeyError, IndexError, TypeError):
            raise STTError("Deepgram STT: unexpected response shape - "
                           f"{str(payload)[:200]}", self.name)
        text = str(alt.get("transcript") or "").strip()
        if not text:
            raise STTError("Deepgram STT: the audio was transcribed as "
                           "empty - no speech recognized.", self.name)
        words = []
        speakers = []
        for w in (alt.get("words") or []):
            entry = {"text": w.get("word", ""),
                     "start": w.get("start"), "end": w.get("end")}
            spk = w.get("speaker")
            if spk is not None:
                entry["speaker"] = spk
                if spk not in speakers:
                    speakers.append(spk)
            words.append(entry)
        return TranscriptResult(
            text, provider=self.name, language=payload.get("metadata",
                                                           {}).get(
                                                               "language"),
            duration=(payload.get("metadata", {}).get("duration")),
            words=words or None, speakers=speakers or None,
            confidence=alt.get("confidence"),
            metadata={"model": self.model})


class AssemblyAISTTProvider(STTProvider):
    """AssemblyAI v2 (upload -> create transcript -> poll). Verified:
    POST /v2/upload then POST /v2/transcript {audio_url, speaker_labels,
    word_boost} then poll GET /v2/transcript/{id} until completed; words
    carry start/end (ms) and speaker labels."""

    name = "assemblyai"
    capabilities = ("batch", "word_timestamps", "speakers", "language",
                    "vocabulary")

    def __init__(self, cfg):
        self.api_key = str(cfg.get("api_key", ""))
        self.base_url = str(cfg.get("base_url", "") or
                            "https://api.assemblyai.com").rstrip("/")

    def _headers(self):
        return {"authorization": self.api_key}

    def _post(self, url, **kw):
        """POST with the auth header merged in (kw may carry its own headers,
        e.g. the upload's content-type - merge rather than pass twice)."""
        headers = {**self._headers(), **(kw.pop("headers", None) or {})}
        try:
            return HTTP.post(url, headers=headers, timeout=180, **kw)
        except requests.exceptions.Timeout:
            raise STTError("AssemblyAI STT timed out.", self.name)
        except requests.exceptions.ConnectionError:
            raise STTError("AssemblyAI STT: could not reach "
                           "api.assemblyai.com - check your connection.",
                           self.name)

    def transcribe(self, wav_path, options=None):
        if not self.api_key:
            raise STTError("AssemblyAI STT: set stt_providers.assemblyai."
                           "api_key in config.json.", self.name)
        options = options or {}
        with open(wav_path, "rb") as f:
            resp = self._post(f"{self.base_url}/v2/upload", data=f,
                              headers={"content-type": "application/wav"})
        if resp.status_code >= 400:
            raise STTError(f"AssemblyAI upload failed HTTP "
                           f"{resp.status_code}: {resp.text[:200]}",
                           self.name, resp.status_code)
        try:
            upload_url = resp.json()["upload_url"]
        except (ValueError, KeyError):
            raise STTError("AssemblyAI upload: unexpected response "
                           f"{resp.text[:200]}", self.name)

        body = {"audio_url": upload_url, "speech_model": "universal"}
        if options.get("language"):
            body["language_code"] = options["language"]
        vocab = options.get("vocab")
        if vocab:
            terms = [t.strip() for t in vocab.split(",") if t.strip()]
            body["word_boost"] = terms[:200]
        resp = self._post(f"{self.base_url}/v2/transcript", json=body)
        if resp.status_code == 401:
            raise STTError("AssemblyAI STT: API key rejected (HTTP 401).",
                           self.name, 401)
        if resp.status_code >= 400:
            raise STTError(f"AssemblyAI STT error HTTP {resp.status_code}: "
                           f"{resp.text[:200]}", self.name, resp.status_code)
        try:
            tid = resp.json()["id"]
        except (ValueError, KeyError):
            raise STTError("AssemblyAI STT: no transcript id in response: "
                           f"{resp.text[:200]}", self.name)

        # Poll until done (their flow is async by design).
        for _ in range(120):            # ~6 minutes max
            try:
                poll = HTTP.get(f"{self.base_url}/v2/transcript/{tid}",
                                headers=self._headers(), timeout=30)
            except requests.exceptions.RequestException as e:
                raise STTError(f"AssemblyAI polling failed: {e}", self.name)
            if poll.status_code >= 400:
                raise STTError(f"AssemblyAI poll error HTTP "
                               f"{poll.status_code}: {poll.text[:200]}",
                               self.name, poll.status_code)
            data = poll.json()
            status = data.get("status")
            if status == "completed":
                break
            if status == "error":
                raise STTError(f"AssemblyAI STT failed: "
                               f"{data.get('error', 'unknown error')}",
                               self.name)
            time.sleep(3.0)
        else:
            raise STTError("AssemblyAI STT: still processing after several "
                           "minutes - try again or use another provider.",
                           self.name)
        text = str(data.get("text") or "").strip()
        if not text:
            raise STTError("AssemblyAI STT: the audio was transcribed as "
                           "empty - no speech recognized.", self.name)
        words = []
        speakers = []
        for w in (data.get("words") or []):
            entry = {"text": w.get("text", ""),
                     "start": (w.get("start") or 0) / 1000.0,   # ms -> s
                     "end": (w.get("end") or 0) / 1000.0}
            spk = w.get("speaker")
            if spk is not None:
                entry["speaker"] = spk
                if spk not in speakers:
                    speakers.append(spk)
            words.append(entry)
        return TranscriptResult(
            text, provider=self.name, language=data.get("language_code"),
            duration=((data.get("audio_end_ms") or 0) / 1000.0 or None),
            words=words or None, speakers=speakers or None,
            confidence=data.get("confidence"),
            metadata={"transcript_id": tid})


class FishAudioSTTProvider(STTProvider):
    """Fish Audio ASR (POST /v1/asr, Bearer 'sk-fish-...' key). Verified:
    multipart audio + optional language + ignore_timestamps=false for
    segment times; response text/duration/segments/language_code. A
    dedicated adapter because their request/response format is NOT
    OpenAI-compatible (no /audio/transcriptions path, no model field)."""

    name = "fishaudio"
    capabilities = ("batch", "segment_timestamps", "language")

    def __init__(self, cfg):
        self.api_key = str(cfg.get("api_key", ""))
        self.base_url = str(cfg.get("base_url", "") or
                            "https://api.fish.audio").rstrip("/")

    def transcribe(self, wav_path, options=None):
        if not self.api_key:
            raise STTError("Fish Audio STT: set stt_providers.fishaudio."
                           "api_key in config.json.", self.name)
        options = options or {}
        with open(wav_path, "rb") as f:
            files = {"audio": ("clip.wav", f, "audio/wav")}
            data = {"ignore_timestamps": "false"}   # want segment times
            if options.get("language"):
                data["language"] = options["language"]
            try:
                resp = HTTP.post(f"{self.base_url}/v1/asr",
                                 files=files, data=data,
                                 headers={"Authorization":
                                          f"Bearer {self.api_key}"},
                                 timeout=180)
            except requests.exceptions.Timeout:
                raise STTError("Fish Audio STT timed out.", self.name)
            except requests.exceptions.ConnectionError:
                raise STTError("Fish Audio STT: could not reach "
                               f"{self.base_url} - check your connection.",
                               self.name)
        if resp.status_code == 401:
            raise STTError("Fish Audio STT: API key rejected (HTTP 401).",
                           self.name, 401)
        if resp.status_code == 402:
            raise STTError("Fish Audio STT: account has no credits "
                           "(HTTP 402).", self.name, 402)
        if resp.status_code == 503:
            raise STTError("Fish Audio STT: server overloaded (HTTP 503) - "
                           "try again in a moment.", self.name, 503)
        if resp.status_code == 429:
            raise STTError("Fish Audio STT: rate limited (HTTP 429).",
                           self.name, 429)
        if resp.status_code >= 400:
            raise STTError(f"Fish Audio STT error HTTP {resp.status_code}: "
                           f"{resp.text[:200]}", self.name, resp.status_code)
        try:
            payload = resp.json()
        except ValueError:
            raise STTError("Fish Audio STT: unexpected non-JSON response: "
                           f"{resp.text[:200]}", self.name)
        text = _stt_word_count_check(payload, "Fish Audio STT")
        segments = [
            {"text": str(s.get("text", "")).strip(),
             "start": s.get("start"), "end": s.get("end")}
            for s in (payload.get("segments") or []) if s.get("text")]
        return TranscriptResult(
            text, provider=self.name, language=payload.get("language_code"),
            duration=payload.get("duration"), segments=segments or None,
            metadata={"endpoint": f"{self.base_url}/v1/asr"})


# Registry: config name -> adapter class. A new provider is added by
# writing one class and one line here; nothing else in the app changes.
STT_PROVIDER_CLASSES = {
    "openai": OpenAICompatSTTProvider,
    "elevenlabs": ElevenLabsSTTProvider,
    "deepgram": DeepgramSTTProvider,
    "assemblyai": AssemblyAISTTProvider,
    "fishaudio": FishAudioSTTProvider,
}

# Friendly labels for the dropdowns (PC window + phone page).
STT_LABELS = {
    "local": "Local Whisper (offline)",
    "openai": "OpenAI-compatible",
    "elevenlabs": "ElevenLabs Scribe",
    "deepgram": "Deepgram",
    "assemblyai": "AssemblyAI",
    "fishaudio": "Fish Audio",
}


def build_stt_provider(name):
    """Instantiate the named provider (or None for 'local' - the existing
    Transcriber is used directly). Raises STTError for unknown names."""
    if name == "local":
        return None
    cls = STT_PROVIDER_CLASSES.get(name)
    if cls is None:
        raise STTError(f"Unknown STT provider '{name}'.", name)
    cfg = config.STT_PROVIDERS.get(name) or {}
    return cls(cfg)


class STTFacade:
    """The single entry point the app uses for transcription. Holds the
    selected provider name, keeps one adapter instance per provider (they are
    stateless and cheap to reuse), and dispatches transcribe() to the local
    Transcriber (offline, unchanged) or the selected cloud adapter. Cloud
    transcripts also get the app's corrections map, like local always has."""

    def __init__(self, transcriber):
        self.transcriber = transcriber     # the shared local Transcriber
        self._local = LocalSTTProvider(transcriber)
        self._cache = {}                   # name -> provider instance
        self.provider_name = config.STT_PROVIDER_DEFAULT
        if self.provider_name not in self.available():
            self.provider_name = "local"

    def available(self):
        """The selectable provider names (local + key-configured clouds)."""
        return config.stt_available_providers()

    def set_provider(self, name):
        """Select the provider (validated against the available list)."""
        if name not in self.available():
            raise STTError(f"STT provider '{name}' is not configured "
                           "(missing api_key in config.json?)", name)
        self.provider_name = name
        log.info("stt provider set: %s", name)

    def _provider(self):
        """The adapter for the current selection ('local' -> None)."""
        if self.provider_name == "local":
            return None
        if self.provider_name not in self._cache:
            self._cache[self.provider_name] = build_stt_provider(
                self.provider_name)
        return self._cache[self.provider_name]

    def transcribe(self, wav_path, options=None, beam_size=None, vocab=None):
        """Transcribe a WAV with the selected provider. Returns
        TranscriptResult. STTError exceptions carry a user-ready message;
        the caller keeps the WAV so the recording is never lost on failure."""
        opts = dict(options or {})
        opts.setdefault("beam_size", beam_size)
        opts.setdefault("vocab", vocab)
        opts.setdefault("language", config.WHISPER_LANGUAGE)
        prov = self._provider()
        try:
            if prov is None:
                result = self._local.transcribe(wav_path, opts)
            else:
                result = prov.transcribe(wav_path, opts)
        except STTError:
            raise
        except Exception as e:  # noqa: BLE001 - never crash on provider bugs
            if prov is None and self.transcriber is None:
                # the local model hasn't finished loading yet
                raise STTError("Speech-to-text is still loading - try again "
                               "in a moment.", self.provider_name) from e
            raise STTError(f"STT provider '{self.provider_name}' failed: {e}",
                           self.provider_name) from e
        if prov is None:
            return result   # local: corrections applied inside
        # Cloud transcripts get the same protection local Whisper has: drop
        # hallucinated repetition loops ("no no no..." on silence/noise) and
        # known junk phrases before the text reaches the GUI or the LLM.
        text = clean_transcript(reject_hallucination(result.text))
        if not text:
            log.info("stt[%s] -> junk transcript dropped", self.provider_name)
            result.text = ""
            return result
        result.text = apply_corrections(text)
        log.info("stt[%s] -> %d chars", self.provider_name, len(result.text))
        return result

    def text(self, wav_path, beam_size=None, vocab=None):
        """Convenience: just the transcript string (what both existing
        pipelines consume). Raises STTError with the user-ready message."""
        return self.transcribe(wav_path, beam_size=beam_size,
                               vocab=vocab).text

    def swap_transcriber(self, transcriber):
        """Point the local path at a new Transcriber (after a CPU/GPU device
        switch) without disturbing the selected cloud provider."""
        self.transcriber = transcriber
        self._local = LocalSTTProvider(transcriber)


STT = None   # initialized in main.load_models() once Transcriber is loaded



