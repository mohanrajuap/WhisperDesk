"""Live probe of a cloud STT provider with the test speech clip.
Usage: python _live_stt_probe.py <provider_name>
"""
import sys

import importlib.util

spec = importlib.util.spec_from_file_location("voice_answer_bg", "voice_answer_bg.pyw")
va = importlib.util.module_from_spec(spec)
spec.loader.exec_module(va)

name = sys.argv[1] if len(sys.argv) > 1 else "elevenlabs"
prov = va.build_stt_provider(name)
print("provider:", name, "| class:", type(prov).__name__)
try:
    r = prov.transcribe("_test_speech16k.wav",
                        {"language": "en", "keyterms": ["SQL", "join"]})
    print("TEXT:", repr(r.text))
    print("language:", r.language, "| duration:", r.duration,
          "| confidence:", r.confidence)
    print("words:", len(r.words or []), "| segments:", len(r.segments or []),
          "| speakers:", r.speakers)
    if r.words:
        print("first words:", [(w.get("word"), w.get("start")) for w in r.words[:4]])
except va.STTError as e:
    print("STTError:", e)
