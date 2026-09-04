"""Accent test: Indian-English (en-IN) TTS question -> ElevenLabs vs local
Whisper -> Gemini LLM. Scratch tool - not part of the app, git-ignored.
"""
import asyncio
import importlib.util
import time
import wave

import av
import edge_tts

spec = importlib.util.spec_from_file_location("voice_answer_bg", "voice_answer_bg.pyw")
va = importlib.util.module_from_spec(spec)
spec.loader.exec_module(va)

# Deterministic Gemini run (no race), so this tests Gemini alone.
G = va.ONLINE_PROVIDERS["Gemini"]
va.ONLINE_PROVIDER = "Gemini"
va.ONLINE_API_URL, va.ONLINE_API_KEY, va.ONLINE_MODEL = (
    G["api_url"], G["api_key"], G["model"])
va.RACE_PROVIDERS = []

QUESTION = ("Alright, next question. Tell me about a time you had to fix "
            "a slow database query. What steps did you take?")
MP3, WAV = "_test_speech_indian.mp3", "_test_speech_indian.wav"


def mp3_to_wav(mp3, wav, rate=16000):
    fin = av.open(mp3)
    fout = av.open(wav, "w")
    st = fout.add_stream("pcm_s16le", rate=rate)
    st.layout = "mono"
    res = av.AudioResampler(format="s16", layout="mono", rate=rate)
    for frame in fin.decode(audio=0):
        for f in res.resample(frame):
            for pkt in st.encode(f):
                fout.mux(pkt)
    for f in res.resample(None):
        for pkt in st.encode(f):
            fout.mux(pkt)
    for pkt in st.encode(None):
        fout.mux(pkt)
    fout.close()


# 1) Indian-English voice speaks the interviewer's question.
asyncio.run(edge_tts.Communicate(QUESTION, "en-IN-NeerjaNeural").save(MP3))
mp3_to_wav(MP3, WAV)
with wave.open(WAV) as w:
    secs = w.getnframes() / w.getframerate()
print(f"audio: {secs:.1f}s, spoken by Microsoft Neerja (English, India)")

# 2) Head-to-head transcription.
f = va.STTFacade(None)
f.set_provider("elevenlabs")
t0 = time.monotonic()
heard_11l = f.text(WAV, vocab="SQL, join, query, database")
t11 = time.monotonic() - t0
print(f"\nElevenLabs Scribe ({t11:.2f}s): {heard_11l!r}")

tr = va.Transcriber()
t0 = time.monotonic()
heard_local = tr.transcribe(WAV, beam_size=2, vocab="SQL, join, query, database")
tl = time.monotonic() - t0
print(f"Local Whisper base ({tl:.2f}s): {heard_local!r}")

# 3) Gemini answers, driven through the app's real path with the
#    ElevenLabs transcript (same chain as the earlier demos).
t0 = time.monotonic()
va.CONTROLLER._answer(heard_11l, f"{secs:.1f}s voice  |  en-IN accent",
                      source="voice", prep_secs=t11, prep_label="heard")
answ = time.monotonic() - t0
print(f"\nGemini answered in {answ:.2f}s:")
print(va.STATE.snapshot().get("answer"))
