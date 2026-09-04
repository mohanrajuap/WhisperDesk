"""One-shot interview demo: TTS question -> ElevenLabs STT -> app LLM path.
Mirrors Controller._process_voice (STT.text -> _answer) on a file clip.
LLM provider: argv[1] (e.g. 'Gemini', 'DeepSeek', 'Kimi') - if missing, the
config's selected provider is used as-is (including race mode).
Scratch tool - not part of the app, git-ignored.
"""
import importlib.util
import subprocess
import sys
import time
import wave

spec = importlib.util.spec_from_file_location("voice_answer_bg", "voice_answer_bg.pyw")
va = importlib.util.module_from_spec(spec)
spec.loader.exec_module(va)

want = (sys.argv[1] if len(sys.argv) > 1 else "").lower()
if want:
    key = next((k for k in va.ONLINE_PROVIDERS
                if k.lower() == want), None)
    if not key:
        raise SystemExit(f"unknown provider {want!r}; have: "
                         + ", ".join(va.ONLINE_PROVIDERS))
    p = va.ONLINE_PROVIDERS[key]
    # Deterministic single-provider run: no race, log shows the endpoint hit.
    va.ONLINE_PROVIDER = key
    va.ONLINE_API_URL = p["api_url"]
    va.ONLINE_API_KEY = p["api_key"]
    va.ONLINE_MODEL = p["model"]
    va.RACE_PROVIDERS = []
    va.LOG_REQUESTS = True
    print(f"LLM provider: {key} ({va.ONLINE_MODEL}) - race disabled")

QUESTION = ("Alright, next question. Tell me about a time you had to fix "
            "a slow database query. What steps did you take?")
WAV = "_test_speech_interview.wav"

# 1) Speak the interviewer's question into a WAV (Windows TTS).
ps = ("Add-Type -AssemblyName System.Speech; "
      "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
      "$s.Rate = 0; "
      "$s.SetOutputToWaveFile('D:\\voiceapp\\_test_speech_interview.wav'); "
      f"$s.Speak('{QUESTION}'); "
      "$s.Dispose()")
subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
with wave.open(WAV) as w:
    secs = w.getnframes() / w.getframerate()
print(f"audio: {secs:.1f}s of speech")

# 2) Transcribe exactly like the voice pipeline does (STT facade -> ElevenLabs).
f = va.STTFacade(None)
f.set_provider("elevenlabs")
t0 = time.monotonic()
transcript = f.text(WAV, vocab=va.CONTROLLER.vocab_hint())
hear = time.monotonic() - t0
print(f"STT (ElevenLabs Scribe): {hear:.2f}s")
print("transcript:", repr(transcript))

# 3) Answer through the app's real path (compose + history + streaming).
t0 = time.monotonic()
va.CONTROLLER._answer(transcript, f"{secs:.1f}s voice  |  demo",
                      source="voice", prep_secs=hear, prep_label="heard")
answ = time.monotonic() - t0
snap = va.STATE.snapshot()
print(f"\nLLM answered in: {answ:.2f}s")
print("answer:", snap.get("answer"))
print("mode:", snap.get("mode"), "| engine:", snap.get("engine"),
      "| topic:", snap.get("topic"))
