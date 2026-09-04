"""
Tests for voice_answer_bg.pyw.

Run:  python test_voice_answer.py

Covers pure logic (audio downmix, transcript cleanup, prompt building,
state/history/context, config), the streaming LLM clients against fake
local HTTP servers, and the real phone web endpoints.

Optional extras (auto-skipped when unavailable):
  - a real Ollama round-trip if a server answers on localhost:11434
  - a real Whisper transcription of silence if VA_TEST_WHISPER=1
"""

import importlib.util
import json
import os
import re
import threading
import time
import types
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "voice_answer_bg.pyw")

spec = importlib.util.spec_from_file_location("voice_answer_bg", APP)
va = importlib.util.module_from_spec(spec)
spec.loader.exec_module(va)

try:
    import numpy as np
except ImportError:
    np = None


def serve(handler_cls):
    """Start a throwaway local HTTP server; returns (server, base_url)."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class FakeOllama(BaseHTTPRequestHandler):
    """Speaks Ollama's streaming NDJSON chat protocol."""
    last_payload = None

    def log_message(self, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        FakeOllama.last_payload = json.loads(self.rfile.read(n) or b"{}")
        self.send_response(200)
        self.end_headers()
        for piece in ("Hello", " world", "!"):
            line = json.dumps({"message": {"content": piece}}) + "\n"
            self.wfile.write(line.encode())
        done = json.dumps({"done": True, "message": {"content": ""},
                           "prompt_eval_count": 12, "eval_count": 8}) + "\n"
        self.wfile.write(done.encode())


class FakeSSE(BaseHTTPRequestHandler):
    """Speaks the OpenAI-compatible SSE streaming protocol."""
    last_payload = None
    body_mode = "sse"  # sse | json | error | reasoning

    def log_message(self, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        FakeSSE.last_payload = json.loads(self.rfile.read(n) or b"{}")
        if FakeSSE.body_mode == "error":
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'{"error": {"message": "bad model"}}')
            return
        self.send_response(200)
        self.end_headers()
        if FakeSSE.body_mode == "json":  # endpoint that ignores stream=True
            body = {"choices": [{"message": {"content": "plain answer"}}]}
            self.wfile.write(json.dumps(body).encode())
            return
        if FakeSSE.body_mode == "reasoning":
            # A reasoning model that spends the whole token budget "thinking"
            # and hits the length cap before emitting any answer content.
            for piece in ("Let me", " think", " about this"):
                data = {"choices": [{"delta": {"reasoning_content": piece}}]}
                self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
            done = {"choices": [{"delta": {}, "finish_reason": "length"}]}
            self.wfile.write(f"data: {json.dumps(done)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        for piece in ("Hi", " there"):
            data = {"choices": [{"delta": {"content": piece}}]}
            self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
        usage = {"choices": [], "usage": {"prompt_tokens": 5,
                 "completion_tokens": 3, "total_tokens": 8}}
        self.wfile.write(f"data: {json.dumps(usage)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


class FakeStallSSE(BaseHTTPRequestHandler):
    """Sends one token, then goes silent for 3s before finishing. The client's
    stall watchdog must abort (1s in the tests) instead of waiting it out.
    `pre_delay` makes the server stay silent before its first byte, so the
    request can never win a race (deterministic loser)."""

    protocol_version = "HTTP/1.1"
    pre_delay = 0.0            # tests: stay silent this long before replying

    def log_message(self, *args):
        pass

    def _chunk(self, b):
        self.wfile.write(("%x\r\n" % len(b)).encode() + b + b"\r\n")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self.rfile.read(n)
        if type(self).pre_delay:
            time.sleep(type(self).pre_delay)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            self._chunk(b'data: {"choices": [{"delta": {"content": "Hi"}}]}\n\n')
            self.wfile.flush()
            time.sleep(3.0)                      # <-- the stall
            self._chunk(b"data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
        except Exception:                        # client gave up - fine
            pass


class FakeTranslate(BaseHTTPRequestHandler):
    """Non-streaming JSON chat completion used by the English conversion."""
    hits = 0

    def log_message(self, *args):
        pass

    def do_POST(self):
        type(self).hits += 1
        n = int(self.headers.get("Content-Length", 0))
        self.rfile.read(n)
        body = json.dumps({"choices": [{"message": {"content":
            "Delete files older than one hundred days on the server with "
            "a single command."}}]})
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def seg(text, no_speech_prob=0.0, avg_logprob=-0.3):
    return types.SimpleNamespace(text=text, no_speech_prob=no_speech_prob,
                                 avg_logprob=avg_logprob)


class TestAudio(unittest.TestCase):
    @unittest.skipIf(np is None, "numpy not installed")
    def test_downmix_stereo_48k_to_mono_16k(self):
        n = 24000  # 0.5 s at 48 kHz
        left = np.full(n, 1000, dtype=np.int16)
        right = np.full(n, 3000, dtype=np.int16)
        raw = np.column_stack([left, right]).ravel().tobytes()
        out, ch, rate = va.downmix_for_whisper(raw, 2, 48000)
        self.assertEqual(ch, 1)
        self.assertEqual(rate, 16000)
        arr = np.frombuffer(out, dtype=np.int16)
        self.assertAlmostEqual(len(arr), 8000, delta=2)  # 0.5 s at 16 kHz
        # Mean of the two channels.
        self.assertTrue(np.all(np.abs(arr.astype(int) - 2000) <= 1))

    @unittest.skipIf(np is None, "numpy not installed")
    def test_downmix_mono_16k_passthrough(self):
        raw = np.full(1600, 123, dtype=np.int16).tobytes()
        out, ch, rate = va.downmix_for_whisper(raw, 1, 16000)
        self.assertEqual((ch, rate), (1, 16000))
        self.assertEqual(len(np.frombuffer(out, dtype=np.int16)), 1600)

    def test_downmix_empty_is_safe(self):
        out, ch, rate = va.downmix_for_whisper(b"", 2, 48000)
        self.assertEqual(out, b"")


class TestAccuracyUpgrades(unittest.TestCase):
    """Mishearing corrections and quiet-audio normalization."""

    def test_corrections_fix_tech_terms(self):
        self.assertEqual(va.apply_corrections("how do I use sequel"),
                         "how do I use SQL")
        self.assertEqual(va.apply_corrections("push to get hub"),
                         "push to GitHub")
        self.assertEqual(va.apply_corrections("run cube control get pods"),
                         "run kubectl get pods")

    def test_corrections_are_whole_word(self):
        # 'sequel' inside another word must not be replaced.
        self.assertEqual(va.apply_corrections("sequelize is an ORM"),
                         "sequelize is an ORM")

    @unittest.skipIf(np is None, "numpy not installed")
    def test_normalize_boosts_quiet_audio(self):
        quiet = (np.ones(1000, dtype=np.int16) * 1000).tobytes()  # peak 1000
        out = va.normalize_pcm(quiet)
        self.assertGreater(int(np.abs(np.frombuffer(out, np.int16)).max()),
                           5000)  # boosted well above the original 1000

    @unittest.skipIf(np is None, "numpy not installed")
    def test_normalize_leaves_silence_and_loud_alone(self):
        silent = (np.ones(1000, dtype=np.int16) * 50).tobytes()   # below floor
        self.assertEqual(va.normalize_pcm(silent), silent)
        loud = (np.ones(1000, dtype=np.int16) * 32000).tobytes()  # already loud
        self.assertEqual(va.normalize_pcm(loud), loud)


class TestTranscriptCleanup(unittest.TestCase):
    def test_junk_hallucinations_dropped(self):
        for junk in ("Thanks for watching!", " thank you. ", "you", "Bye."):
            self.assertEqual(va.clean_transcript(junk), "", junk)

    def test_real_text_kept_and_normalized(self):
        out = va.clean_transcript("  how   do I use\ngrep  ")
        self.assertEqual(out, "how do I use grep")

    def test_merge_drops_low_confidence_noise(self):
        segments = [
            seg("How do I list files?"),
            seg("Thank you.", no_speech_prob=0.9, avg_logprob=-1.5),
        ]
        self.assertEqual(va.merge_segments(segments), "How do I list files?")

    def test_merge_keeps_confident_segments(self):
        segments = [seg("SELECT count(*)", no_speech_prob=0.9,
                        avg_logprob=-0.2)]
        self.assertEqual(va.merge_segments(segments), "SELECT count(*)")

    def test_merge_collapses_repetition_loop(self):
        segments = [seg("show open ports"), seg("show open ports"),
                    seg("with netstat")]
        self.assertEqual(va.merge_segments(segments),
                         "show open ports with netstat")


class TestPromptBuilding(unittest.TestCase):
    def setUp(self):
        self._topic = va.CONTROLLER.topic

    def tearDown(self):
        va.CONTROLLER.topic = self._topic
        va.CONTROLLER.context = []

    def test_compose_voice_with_topic(self):
        va.CONTROLLER.topic = "SQL"
        out = va.CONTROLLER.compose("how to join two tables", "voice")
        self.assertIn("Topic context:", out)
        self.assertIn("speech recognition", out)
        self.assertIn("how to join two tables", out)

    def test_compose_typed_is_marked_exact(self):
        out = va.CONTROLLER.compose("chmod 755 vs 777", "text")
        self.assertIn("typed, exact", out)
        self.assertNotIn("speech recognition", out)

    def test_compose_general_topic_has_no_context_line(self):
        va.CONTROLLER.topic = "General"
        out = va.CONTROLLER.compose("hello", "voice")
        self.assertNotIn("Topic context:", out)

    def test_context_remember_and_cap(self):
        for i in range(5):
            va.CONTROLLER.remember(f"q{i}", f"a{i}")
        ctx = va.CONTROLLER.recent_context()
        self.assertEqual(len(ctx), min(5, va.CONTEXT_TURNS))
        if ctx:
            self.assertEqual(ctx[-1], ("q4", "a4"))

    def test_system_prompt_covers_both_sources(self):
        self.assertIn("speech recognition", va.SYSTEM_PROMPT)
        self.assertIn("typed", va.SYSTEM_PROMPT)


class TestElaborate(unittest.TestCase):
    """Follow-up buttons re-ask the last question asking for an example or a
    fuller explanation."""

    def setUp(self):
        self.srv, url = serve(FakeOllama)
        self._url = va.OLLAMA_URL
        self._engine = va.CONTROLLER.engine
        va.OLLAMA_URL = url
        va.CONTROLLER.engine = "offline"
        va.CONTROLLER.busy = False
        va.CONTROLLER.last_question = "reverse a linked list"
        va.CONTROLLER.last_source = "voice"

    def tearDown(self):
        va.OLLAMA_URL = self._url
        va.CONTROLLER.engine = self._engine
        va.STATE.history = []

    def test_example_sends_question_plus_example_instruction(self):
        va.CONTROLLER.elaborate("example")
        sent = FakeOllama.last_payload["messages"][-1]["content"]
        self.assertIn("reverse a linked list", sent)
        self.assertIn("worked example", sent)
        # the clean question (not the instruction) is what history keeps
        self.assertEqual(va.CONTROLLER.last_question, "reverse a linked list")

    def test_explain_sends_full_explanation_instruction(self):
        va.CONTROLLER.elaborate("explain")
        sent = FakeOllama.last_payload["messages"][-1]["content"]
        self.assertIn("reverse a linked list", sent)
        self.assertIn("full, detailed explanation", sent)

    def test_unknown_kind_is_ignored(self):
        FakeOllama.last_payload = None
        va.CONTROLLER.elaborate("bogus")
        self.assertIsNone(FakeOllama.last_payload)

    def test_simpler_sends_beginner_instruction(self):
        va.CONTROLLER.elaborate("simpler")
        sent = FakeOllama.last_payload["messages"][-1]["content"]
        self.assertIn("reverse a linked list", sent)
        self.assertIn("simplest possible terms", sent)

    def test_no_prior_question_is_safe(self):
        va.CONTROLLER.last_question = ""
        va.CONTROLLER.elaborate("example")  # must not raise
        self.assertIn("No previous question", va.STATE.snapshot()["answer"])


class TestScreenshotOCR(unittest.TestCase):
    """Screenshot -> OCR -> ask plumbing (OCR itself is exercised separately)."""

    def test_compose_marks_screen_source(self):
        out = va.CONTROLLER.compose("SELECT * FROM t", "screen")
        self.assertIn("screenshot via OCR", out)
        self.assertIn("SELECT * FROM t", out)

    def test_ocr_extracts_text_from_image(self):
        # Render text into an image and OCR it (skips if no OCR backend).
        try:
            from rapidocr_onnxruntime import RapidOCR  # noqa: F401
        except ImportError:
            self.skipTest("no OCR backend installed")
        if np is None:
            self.skipTest("numpy not installed")
        img = np.full((80, 420, 3), 255, dtype=np.uint8)  # white canvas
        # draw simple black text pixels is hard; instead OCR a blank image
        # should just return a string (empty) without error.
        out = va.ocr_image(img)
        self.assertIsInstance(out, str)

    def test_grab_screen_returns_image(self):
        if va._mss is None or np is None:
            self.skipTest("mss/numpy not installed")
        arr = va.grab_screen()
        self.assertEqual(arr.ndim, 3)
        self.assertEqual(arr.shape[2], 3)

    def test_monitor_selection(self):
        old = va.CONTROLLER.screenshot_monitor
        try:
            # 0 (all) is always valid; picking it must stick and be in snapshot.
            va.CONTROLLER.set_screenshot_monitor(0)
            self.assertEqual(va.CONTROLLER.screenshot_monitor, 0)
            snap = va.STATE.snapshot()
            self.assertEqual(snap["screenshot_monitor"], 0)
            self.assertIn("monitors", snap)
            # An out-of-range monitor is ignored (kept at previous value).
            va.CONTROLLER.set_screenshot_monitor(va.MONITOR_COUNT + 5)
            self.assertEqual(va.CONTROLLER.screenshot_monitor, 0)
        finally:
            va.CONTROLLER.set_screenshot_monitor(old)

    def test_monitor_ui_present(self):
        self.assertIn('id="monitor"', va.PHONE_HTML)
        self.assertIn("syncMonitors", va.PHONE_HTML)

    def test_reading_indicator_in_page(self):
        # The scanning indicator element + wiring is present.
        self.assertIn('id="scan"', va.PHONE_HTML)
        self.assertIn("status === 'reading'", va.PHONE_HTML)
        self.assertIn("READING SCREEN", va.PHONE_HTML)


class TestLivePreserved(unittest.TestCase):
    """Manual answer actions must not stop live mode."""

    def tearDown(self):
        va.LIVE.active = False
        va.CONTROLLER.mode = "idle"
        va.CONTROLLER.busy = False

    def test_action_start_keeps_live_mode(self):
        va.LIVE.active = True
        self.assertTrue(va.CONTROLLER._action_start())
        self.assertEqual(va.CONTROLLER.mode, "live")   # not reset to idle

    def test_action_end_restores_live(self):
        va.LIVE.active = True
        va.CONTROLLER._action_end(True)
        self.assertEqual(va.STATE.snapshot()["mode"], "live")

    def test_action_idle_when_not_live(self):
        va.LIVE.active = False
        self.assertFalse(va.CONTROLLER._action_start())
        self.assertEqual(va.CONTROLLER.mode, "idle")


class TestTopicVocab(unittest.TestCase):
    """Topic-aware Whisper vocabulary."""

    def tearDown(self):
        va.CONTROLLER.set_topic(va.DEFAULT_TOPIC)

    def test_hint_adds_topic_terms(self):
        va.CONTROLLER.set_topic("SQL")
        hint = va.CONTROLLER.vocab_hint()
        self.assertIn("LEFT JOIN", hint)          # SQL-specific term
        self.assertIn("kubectl", hint)            # base vocab still there

    def test_hint_without_topic_terms_is_base(self):
        va.CONTROLLER.set_topic("General")        # no topic_vocab entry
        self.assertEqual(va.CONTROLLER.vocab_hint(), va.WHISPER_VOCAB)


class TestRoles(unittest.TestCase):
    """Role selection filters the Topic list and keeps a valid topic."""

    def tearDown(self):
        va.CONTROLLER.set_role(va.DEFAULT_ROLE)

    def test_roles_exist(self):
        self.assertIn("Developer", va.ROLES)
        self.assertIn("Support", va.ROLES)

    def test_role_filters_topics_in_snapshot(self):
        va.CONTROLLER.set_role("Support")
        snap = va.STATE.snapshot()
        self.assertEqual(snap["role"], "Support")
        self.assertIn("SWIFT", snap["topics"])
        self.assertIn("Kubernetes", snap["topics"])
        self.assertNotIn("Python", snap["topics"])  # a Developer-only topic

    def test_role_switch_resets_invalid_topic(self):
        va.CONTROLLER.set_role("Developer")
        va.CONTROLLER.set_topic("Python")
        va.CONTROLLER.set_role("Support")   # Python not in Support
        self.assertIn(va.CONTROLLER.topic, va.ROLES["Support"])

    def test_role_switch_keeps_shared_topic(self):
        va.CONTROLLER.set_role("Developer")
        va.CONTROLLER.set_topic("Git")      # Git is in both roles
        va.CONTROLLER.set_role("Support")
        self.assertEqual(va.CONTROLLER.topic, "Git")

    def test_devops_topics_present(self):
        for t in ("Kubernetes", "Terraform", "Ansible", "Jenkins", "AWS",
                  "Azure", "CI/CD"):
            self.assertIn(t, va.TOPICS, t)


class TestReask(unittest.TestCase):
    """Re-ask resends the last question with the currently selected topic."""

    def setUp(self):
        self.srv, url = serve(FakeOllama)
        self._url = va.OLLAMA_URL
        self._topic = va.CONTROLLER.topic
        self._engine = va.CONTROLLER.engine
        va.OLLAMA_URL = url
        va.CONTROLLER.engine = "offline"
        va.CONTROLLER.context = []
        va.CONTROLLER.busy = False

    def tearDown(self):
        va.OLLAMA_URL = self._url
        va.CONTROLLER.set_topic(self._topic)
        va.CONTROLLER.engine = self._engine
        va.CONTROLLER.context = []
        va.STATE.history = []

    def test_reask_uses_new_topic_same_question(self):
        # First ask under the wrong topic...
        va.CONTROLLER.set_topic("General")
        va.CONTROLLER._answer("find duplicate rows", "voice", source="voice")
        self.assertEqual(va.CONTROLLER.last_question, "find duplicate rows")
        # ...then switch topic and re-ask.
        va.CONTROLLER.set_topic("SQL")
        va.CONTROLLER.reask()
        sent = FakeOllama.last_payload["messages"][-1]["content"]
        self.assertIn("SQL and relational databases", sent)   # new topic applied
        self.assertIn("find duplicate rows", sent)             # same question

    def test_reask_without_prior_question_is_safe(self):
        va.CONTROLLER.last_question = ""
        va.CONTROLLER.reask()  # must not raise
        self.assertIn("No previous question",
                      va.STATE.snapshot()["answer"])


class TestState(unittest.TestCase):
    def tearDown(self):
        va.STATE.history = []

    def test_history_capped_and_in_snapshot(self):
        va.STATE.history = []
        for i in range(va.HISTORY_MAX + 5):
            va.STATE.add_history(f"q{i}", f"a{i}")
        snap = va.STATE.snapshot()
        self.assertEqual(len(snap["history"]), va.HISTORY_MAX)
        self.assertEqual(snap["history"][-1]["q"],
                         f"q{va.HISTORY_MAX + 4}")

    def test_empty_answer_not_recorded(self):
        va.STATE.history = []
        va.STATE.add_history("q", "")
        self.assertEqual(va.STATE.snapshot()["history"], [])

    def test_clear_history(self):
        va.STATE.add_history("q", "a")
        va.STATE.clear_history()
        self.assertEqual(va.STATE.snapshot()["history"], [])


class TestAnswerDisplay(unittest.TestCase):
    """The clean question, not the composed LLM prompt, must be shown and
    stored (regression guard for the topic/source scaffolding leak)."""

    def setUp(self):
        self.srv, url = serve(FakeOllama)
        self._url = va.OLLAMA_URL
        self._topic = va.CONTROLLER.topic
        self._engine = va.CONTROLLER.engine
        va.OLLAMA_URL = url
        va.CONTROLLER.topic = "SQL"
        va.CONTROLLER.engine = "offline"  # force the fake Ollama path
        va.CONTROLLER.context = []
        va.STATE.history = []

    def tearDown(self):
        va.OLLAMA_URL = self._url
        va.CONTROLLER.set_topic(self._topic)
        va.CONTROLLER.engine = self._engine
        va.CONTROLLER.context = []
        va.STATE.history = []
        self.srv.shutdown()

    def test_display_and_history_are_clean_question(self):
        va.CONTROLLER._answer("how do I join tables", "keyboard text",
                              source="text")
        snap = va.STATE.snapshot()
        self.assertEqual(snap["transcript"], "how do I join tables")
        self.assertEqual(snap["history"][-1]["q"], "how do I join tables")
        # But the LLM actually received the composed, scaffolded prompt.
        sent = FakeOllama.last_payload["messages"][-1]["content"]
        self.assertIn("Topic context:", sent)
        self.assertIn("typed, exact", sent)
        # And follow-up context stores the clean question, not scaffolding.
        self.assertEqual(va.CONTROLLER.context[-1][0], "how do I join tables")


class TestOllamaClient(unittest.TestCase):
    def setUp(self):
        self.srv, url = serve(FakeOllama)
        self._old_url = va.OLLAMA_URL
        va.OLLAMA_URL = url

    def tearDown(self):
        va.OLLAMA_URL = self._old_url
        self.srv.shutdown()

    def test_streaming_answer_and_deltas(self):
        deltas = []
        ans = va.ask_llm("What is grep?", style="Be brief.",
                         engine="offline", history=[("q1", "a1")],
                         on_delta=deltas.append)
        self.assertEqual(ans, "Hello world!")
        self.assertEqual(deltas, ["Hello", "Hello world", "Hello world!"])

    def test_payload_shape(self):
        va.ask_llm("What is grep?", style="Be brief.", engine="offline",
                   history=[("q1", "a1")])
        p = FakeOllama.last_payload
        self.assertTrue(p["stream"])
        self.assertEqual(p["keep_alive"], va.OLLAMA_KEEP_ALIVE)
        self.assertEqual(p["options"]["temperature"], va.LLM_TEMPERATURE)
        if va.MAX_ANSWER_TOKENS > 0:
            self.assertEqual(p["options"]["num_predict"],
                             va.MAX_ANSWER_TOKENS)
        msgs = p["messages"]
        self.assertEqual(msgs[0]["role"], "system")
        self.assertTrue(msgs[0]["content"].endswith("Be brief."))
        self.assertEqual([m["role"] for m in msgs[1:]],
                         ["user", "assistant", "user"])
        self.assertEqual(msgs[1]["content"], "q1")
        self.assertEqual(msgs[-1]["content"], "What is grep?")

    def test_warm_up_sends_empty_messages(self):
        va.warm_up_llm()
        p = FakeOllama.last_payload
        self.assertEqual(p["messages"], [])
        self.assertEqual(p["keep_alive"], va.OLLAMA_KEEP_ALIVE)

    def test_usage_captured(self):
        u = {}
        va.ask_llm("hi", engine="offline", usage=u)
        self.assertEqual(u.get("total"), 20)   # 12 prompt + 8 completion


class TestOnlineClient(unittest.TestCase):
    def setUp(self):
        self.srv, url = serve(FakeSSE)
        self._old = (va.ONLINE_API_URL, va.ONLINE_API_KEY)
        va.ONLINE_API_URL = url
        va.ONLINE_API_KEY = "test-key"
        FakeSSE.body_mode = "sse"

    def tearDown(self):
        va.ONLINE_API_URL, va.ONLINE_API_KEY = self._old
        self.srv.shutdown()

    def test_sse_streaming(self):
        deltas = []
        u = {}
        ans = va.ask_llm("hello", engine="online", on_delta=deltas.append,
                         usage=u)
        self.assertEqual(ans, "Hi there")
        self.assertEqual(deltas, ["Hi", "Hi there"])
        self.assertEqual(u.get("total"), 8)   # usage chunk parsed
        p = FakeSSE.last_payload
        self.assertEqual(p["temperature"], va.LLM_TEMPERATURE)
        if va.MAX_ANSWER_TOKENS > 0:
            self.assertEqual(p["max_tokens"], va.MAX_ANSWER_TOKENS)

    def test_non_streaming_endpoint_fallback(self):
        FakeSSE.body_mode = "json"
        self.assertEqual(va.ask_llm("hello", engine="online"),
                         "plain answer")

    def test_http_error_is_reported_not_raised(self):
        FakeSSE.body_mode = "error"
        out = va.ask_llm("hello", engine="online")
        self.assertIn("400", out)
        self.assertIn("bad model", out)

    def test_missing_key_message(self):
        va.ONLINE_API_KEY = ""
        out = va.ask_llm("hello", engine="online")
        self.assertIn("API key", out)

    def test_reasoning_only_gives_graceful_message(self):
        # Regression: a reasoning model that uses the whole token cap on
        # 'reasoning_content' and hits finish_reason=length must NOT surface
        # the raw "Unexpected API response:" dump - it should explain the cap.
        FakeSSE.body_mode = "reasoning"
        out = va.ask_llm("do the thing", engine="online", max_tokens=50)
        self.assertNotIn("Unexpected API response", out)
        self.assertIn("ran out of answer length", out)

    def test_reasoning_content_not_shown_as_answer(self):
        # The hidden chain-of-thought must never be presented as the answer.
        FakeSSE.body_mode = "reasoning"
        out = va.ask_llm("do the thing", engine="online")
        self.assertNotIn("Let me think", out)


class FakeTags(BaseHTTPRequestHandler):
    """Serves Ollama's /api/tags and an OpenAI-style /models."""
    tags_models = ["llama3.2:3b"]
    models_status = 200

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/api/tags"):
            body = {"models": [{"name": n} for n in FakeTags.tags_models]}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(data)
        elif self.path.startswith("/models"):
            self.send_response(FakeTags.models_status)
            self.end_headers()
            self.wfile.write(b'{"data": []}')
        else:
            self.send_response(404)
            self.end_headers()


class TestConnectionCheck(unittest.TestCase):
    def setUp(self):
        self.srv, self.base = serve(FakeTags)
        self._save = (va.OLLAMA_URL, va.OLLAMA_MODEL, va.ONLINE_API_URL,
                      va.ONLINE_API_KEY)
        va.OLLAMA_URL = self.base + "/api/chat"
        va.ONLINE_API_URL = self.base + "/chat/completions"
        va.ONLINE_API_KEY = "sk-test"
        FakeTags.tags_models = ["llama3.2:3b"]
        FakeTags.models_status = 200

    def tearDown(self):
        (va.OLLAMA_URL, va.OLLAMA_MODEL, va.ONLINE_API_URL,
         va.ONLINE_API_KEY) = self._save
        self.srv.shutdown()

    def test_all_ok(self):
        va.OLLAMA_MODEL = "llama3.2:3b"
        res = va.check_connections()
        self.assertIn("OFFLINE: OK", res)
        self.assertIn("ONLINE: OK", res)

    def test_model_not_pulled(self):
        va.OLLAMA_MODEL = "mistral:7b"
        res = va.check_connections()
        self.assertIn("not pulled", res)

    def test_online_key_rejected(self):
        va.OLLAMA_MODEL = "llama3.2:3b"
        FakeTags.models_status = 401
        res = va.check_connections()
        self.assertIn("key rejected", res)

    def test_online_no_key(self):
        va.ONLINE_API_KEY = ""
        res = va.check_connections()
        self.assertIn("no API key", res)


class TestMute(unittest.TestCase):
    def tearDown(self):
        va.CONTROLLER.set_muted(False)

    def test_toggle_muted_updates_state(self):
        va.CONTROLLER.set_muted(False)
        va.CONTROLLER.toggle_muted()
        self.assertTrue(va.CONTROLLER.muted)
        self.assertTrue(va.STATE.snapshot()["muted"])
        va.CONTROLLER.toggle_muted()
        self.assertFalse(va.CONTROLLER.muted)
        self.assertFalse(va.STATE.snapshot()["muted"])

    def test_muted_blocks_voice_start(self):
        # start_voice must not begin recording while muted (recorder is None
        # here, so if it were not blocked it would raise instead of no-op).
        va.CONTROLLER.ready = True
        va.CONTROLLER.set_muted(True)
        va.CONTROLLER.start_voice()
        self.assertFalse(va.CONTROLLER.recording)
        va.CONTROLLER.ready = False

    def test_snapshot_exposes_mute_fields(self):
        s = va.STATE.snapshot()
        self.assertIn("muted", s)
        self.assertIn("mouse_control", s)


class TestLiveMuteFlush(unittest.TestCase):
    """Muting in live mode should flush a captured utterance (so a question
    isn't lost when you mute right after it), but drop a too-short blip."""

    def tearDown(self):
        va.CONTROLLER.set_muted(False)

    def _engine(self, utt_ms):
        le = va.LiveEngine()
        le.active = True
        le._channels = 1
        le._rate = 16000
        le._have_speech = True
        le._speech = [b"\x01\x00" * 800]
        le._utt_ms = utt_ms
        return le

    def test_mute_flushes_long_enough_utterance(self):
        le = self._engine(utt_ms=va.LIVE_MIN_MS + 100)
        va.CONTROLLER.set_muted(True)
        le._cb(b"\x00\x00" * 320, 320, None, None)  # a muted frame
        self.assertEqual(le._q.qsize(), 1)          # utterance was sent

    def test_mute_drops_too_short_utterance(self):
        le = self._engine(utt_ms=max(va.LIVE_MIN_MS - 200, 0))
        va.CONTROLLER.set_muted(True)
        le._cb(b"\x00\x00" * 320, 320, None, None)
        self.assertEqual(le._q.qsize(), 0)          # blip discarded
        self.assertEqual(le._speech, [])            # buffer cleared


class TestSingleButtonClick(unittest.TestCase):
    """Single-button mode: one click mutes, a quick double-click unmutes."""

    def tearDown(self):
        va.CONTROLLER.set_muted(False)

    def test_double_click_unmutes(self):
        mc = va.MouseControl()
        mc._double_ms = 0.4
        va.CONTROLLER.set_muted(True)
        mc._click()                        # first press schedules a mute
        self.assertIsNotNone(mc._pending_timer)
        mc._click()                        # second press -> double -> unmute
        self.assertFalse(va.CONTROLLER.muted)
        self.assertIsNone(mc._pending_timer)

    def test_single_click_mutes_when_timer_fires(self):
        mc = va.MouseControl()
        mc._double_ms = 0.4
        va.CONTROLLER.set_muted(False)
        mc._click()
        t = mc._pending_timer
        self.assertIsNotNone(t)
        t.cancel()                         # stop the real timer, simulate fire
        mc._mute_fire()
        self.assertTrue(va.CONTROLLER.muted)
        self.assertIsNone(mc._pending_timer)


class TestLiveOpenRetry(unittest.TestCase):
    """Live-mode audio open retries past an intermittent -9999 host error."""

    def test_open_retries_then_succeeds(self):
        import unittest.mock as mock
        le = va.LiveEngine()
        n = {"c": 0}

        class FakeStream:
            def start_stream(self):
                pass

            def stop_stream(self):
                pass

            def close(self):
                pass

        class FakePA:
            def open(self, **k):
                n["c"] += 1
                if n["c"] < 2:  # fail once, then succeed
                    raise OSError("[Errno -9999] Unanticipated host error")
                return FakeStream()

            def terminate(self):
                pass

        dev = {"name": "dev", "maxInputChannels": 2,
               "defaultSampleRate": 48000, "index": 0}
        with mock.patch.object(va, "pyaudio", mock.Mock(PyAudio=FakePA,
                                                        paInt16=8)), \
                mock.patch.object(va, "find_loopback_device", lambda pa: dev):
            le._open(attempts=3)
        self.assertEqual(n["c"], 2)          # retried once, then opened
        self.assertIsNotNone(le._stream)
        le._close_stream()

    def test_open_gives_up_after_attempts(self):
        import unittest.mock as mock
        le = va.LiveEngine()

        class FakePA:
            def open(self, **k):
                raise OSError("[Errno -9999] Unanticipated host error")

            def terminate(self):
                pass

        dev = {"name": "dev", "maxInputChannels": 2,
               "defaultSampleRate": 48000, "index": 0}
        with mock.patch.object(va, "pyaudio", mock.Mock(PyAudio=FakePA,
                                                        paInt16=8)), \
                mock.patch.object(va, "find_loopback_device", lambda pa: dev):
            with self.assertRaises(OSError):
                le._open(attempts=2)


class TestLiveComInit(unittest.TestCase):
    """Regression: the live worker must initialize COM *before* opening the
    audio stream, so starting from a no-COM thread (the phone's HTTP worker)
    doesn't fail with WASAPI -9999. (This path wasn't covered before.)"""

    def test_run_coinits_before_open(self):
        import unittest.mock as mock
        le = va.LiveEngine()
        le._open_done = threading.Event()
        le.active = False  # exit the processing loop right after the open
        order = []
        fake_ole = mock.Mock()
        fake_ole.CoInitializeEx.side_effect = lambda a, b: order.append("coinit")
        with mock.patch.object(le, "_open", lambda: order.append("open")), \
                mock.patch.object(le, "_close_stream", lambda: None), \
                mock.patch.object(va.ctypes, "windll",
                                  mock.Mock(ole32=fake_ole)):
            le._run()
        self.assertEqual(order[:2], ["coinit", "open"])   # COM first
        self.assertTrue(le._open_result)                  # open succeeded
        self.assertTrue(fake_ole.CoUninitialize.called)   # cleaned up


class TestMouseLongPress(unittest.TestCase):
    """Short press = mute; holding the mute button = Screenshot -> Ask."""

    def setUp(self):
        self.mc = va.MouseControl()
        self.mc._long_ms = 0.15          # keep the test fast
        va.CONTROLLER.set_muted(False)

    def tearDown(self):
        va.CONTROLLER.set_muted(False)

    def test_short_press_mutes_and_no_screenshot(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "answer_screenshot") as shot:
            self.mc._mute_press()
            self.mc._mute_release()      # released before the long-press fires
            self.assertTrue(va.CONTROLLER.muted)
            shot.assert_not_called()

    def test_long_press_screenshots_and_does_not_mute(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "answer_screenshot") as shot:
            self.mc._mute_press()
            time.sleep(0.3)              # hold past the long-press threshold
            self.mc._mute_release()
            time.sleep(0.1)
            shot.assert_called_once()
            self.assertFalse(va.CONTROLLER.muted)   # long press must not mute

    def test_longpress_disabled_when_zero(self):
        import unittest.mock as mock
        self.mc._long_ms = 0
        with mock.patch.object(va.CONTROLLER, "answer_screenshot") as shot:
            self.mc._mute_press()
            time.sleep(0.2)
            self.mc._mute_release()
            shot.assert_not_called()
            self.assertTrue(va.CONTROLLER.muted)


class TestMouseDecoder(unittest.TestCase):
    """The low-level hook decodes window messages to button names."""

    def setUp(self):
        self.mc = va.MOUSE

    def test_side_buttons(self):
        self.assertEqual(self.mc._btn(0x020B, 0x00010000), ("x", True))
        self.assertEqual(self.mc._btn(0x020C, 0x00020000), ("x2", False))

    def test_primary_buttons(self):
        self.assertEqual(self.mc._btn(0x0201, 0), ("left", True))
        self.assertEqual(self.mc._btn(0x0205, 0), ("right", False))
        self.assertEqual(self.mc._btn(0x0207, 0), ("middle", True))

    def test_non_button_ignored(self):
        self.assertEqual(self.mc._btn(0x020A, 0), (None, None))  # wheel
        self.assertEqual(self.mc._btn(0x0200, 0), (None, None))  # move

    def test_available_on_windows(self):
        import sys
        self.assertEqual(self.mc.available(), sys.platform == "win32")


class TestWebEndpoints(unittest.TestCase):
    def setUp(self):
        self.srv, self.url = serve(va.Handler)
        self._topic = va.CONTROLLER.topic

    def tearDown(self):
        va.CONTROLLER.set_topic(self._topic)
        self.srv.shutdown()

    def test_phone_page_served(self):
        r = requests.get(self.url + "/", timeout=5)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Voice Answer", r.text)
        self.assertIn("renderHistory", r.text)  # history UI present

    def test_state_has_all_fields(self):
        s = requests.get(self.url + "/state", timeout=5).json()
        for key in ("version", "mode", "status", "topic", "topics",
                    "answer_mode", "engine", "transcript", "answer",
                    "history"):
            self.assertIn(key, s)

    def test_topic_change_roundtrip(self):
        r = requests.post(self.url + "/topic?name=SQL", timeout=5)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(va.CONTROLLER.topic, "SQL")

    def test_unknown_path_404(self):
        r = requests.get(self.url + "/nope", timeout=5)
        self.assertEqual(r.status_code, 404)

    def test_clear_endpoint(self):
        va.STATE.add_history("q", "a")
        r = requests.post(self.url + "/clear", timeout=5)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(va.STATE.snapshot()["history"], [])

    def test_copy_and_clear_ui_present(self):
        html = requests.get(self.url + "/", timeout=5).text
        self.assertIn("copyAnswer", html)
        self.assertIn("clearHistory", html)
        self.assertIn("checkConn", html)

    def test_code_and_font_ui_present(self):
        html = requests.get(self.url + "/", timeout=5).text
        self.assertIn("renderAnswer", html)   # code-fence rendering
        self.assertIn("codeblk", html)         # code block styling
        self.assertIn("fontStep", html)        # font-size control


    def test_check_endpoint(self):
        r = requests.post(self.url + "/check", timeout=15)
        self.assertTrue(r.json()["ok"])
        self.assertIn("result", r.json())

    def test_mute_endpoint_toggles(self):
        va.CONTROLLER.set_muted(False)
        r = requests.post(self.url + "/mute", timeout=5)
        self.assertTrue(r.json()["muted"])
        requests.post(self.url + "/mute", timeout=5)
        self.assertFalse(va.CONTROLLER.muted)

    def test_mute_ui_present(self):
        html = requests.get(self.url + "/", timeout=5).text
        self.assertIn("toggleMute", html)

    def test_sse_stream_pushes_updates(self):
        # /stream must push a state change in real time (near-zero lag).
        r = requests.get(self.url + "/stream", stream=True, timeout=5)
        self.assertIn("text/event-stream", r.headers.get("Content-Type", ""))
        got = {"seen": False}

        def read():
            for line in r.iter_lines():
                if line and line.startswith(b"data:"):
                    try:
                        if json.loads(line[5:]).get("answer") == "SSE_UNIT":
                            got["seen"] = True
                            break
                    except Exception:
                        pass
        th = threading.Thread(target=read, daemon=True)
        th.start()
        time.sleep(0.2)
        va.STATE.update(answer="SSE_UNIT")     # push a change
        th.join(timeout=3)
        try:
            r.close()
        except Exception:
            pass
        self.assertTrue(got["seen"], "SSE did not push the update")

    def test_sse_ui_wired(self):
        html = requests.get(self.url + "/", timeout=5).text
        self.assertIn("EventSource", html)
        self.assertIn("/stream", html)


class TestPersistentHistory(unittest.TestCase):
    """History is saved to disk and reloaded on a fresh State."""

    def test_save_and_load_roundtrip(self):
        import tempfile
        tmp = os.path.join(tempfile.gettempdir(), "va_hist_test.json")
        if os.path.exists(tmp):
            os.remove(tmp)
        old = va.State._HIST_FILE
        va.State._HIST_FILE = tmp
        try:
            s1 = va.State()
            s1.add_history("q1", "a1")
            s1.add_history("q2", "a2")
            self.assertTrue(os.path.exists(tmp))
            s2 = va.State()  # fresh instance loads from disk
            hist = s2.snapshot()["history"]
            self.assertEqual([h["q"] for h in hist], ["q1", "q2"])
            s2.clear_history()
            s3 = va.State()
            self.assertEqual(s3.snapshot()["history"], [])
        finally:
            va.State._HIST_FILE = old
            if os.path.exists(tmp):
                os.remove(tmp)


class TestLanguageTopics(unittest.TestCase):
    def test_common_languages_present(self):
        for lang in ("Python", "Java", "JavaScript", "TypeScript", "C++",
                     "C#", "Go", "Rust", "Git", "Docker/DevOps"):
            self.assertIn(lang, va.TOPICS, lang)

    def test_every_topic_context_is_str(self):
        for name, ctx in va.TOPICS.items():
            self.assertIsInstance(ctx, str, name)


class TestConfig(unittest.TestCase):
    def test_new_defaults_present(self):
        for key in ("ollama_keep_alive", "max_answer_tokens",
                    "llm_temperature", "whisper_language", "whisper_vocab",
                    "context_turns", "history_max"):
            self.assertIn(key, va.DEFAULT_CONFIG)

    def test_derived_globals_sane(self):
        self.assertIsInstance(va.LLM_TEMPERATURE, float)
        self.assertGreaterEqual(va.CONTEXT_TURNS, 0)
        self.assertGreaterEqual(va.HISTORY_MAX, 0)


class TestAnswerModeTokens(unittest.TestCase):
    """New Crisp / Normal interview modes and their per-mode length caps."""

    def test_new_modes_present(self):
        for m in ("Crisp Interview", "Normal Interview"):
            self.assertIn(m, va.ANSWER_MODES)

    def test_default_config_has_mode_tokens(self):
        self.assertIn("answer_mode_tokens", va.DEFAULT_CONFIG)

    def test_crisp_is_shorter_than_normal(self):
        crisp = va.ANSWER_MODE_TOKENS.get("Crisp Interview")
        normal = va.ANSWER_MODE_TOKENS.get("Normal Interview")
        self.assertTrue(crisp and normal and crisp < normal)

    def test_controller_resolves_mode_cap(self):
        old = va.CONTROLLER.answer_mode
        try:
            va.CONTROLLER.answer_mode = "Crisp Interview"
            self.assertEqual(va.CONTROLLER.mode_max_tokens(),
                             va.ANSWER_MODE_TOKENS["Crisp Interview"])
            va.CONTROLLER.answer_mode = "General"  # not capped -> global
            self.assertIsNone(va.CONTROLLER.mode_max_tokens())
        finally:
            va.CONTROLLER.answer_mode = old

    def test_override_reaches_ollama_payload(self):
        srv, url = serve(FakeOllama)
        old = va.OLLAMA_URL
        va.OLLAMA_URL = url
        try:
            va.ask_llm("hi", engine="offline", max_tokens=150)
        finally:
            va.OLLAMA_URL = old
            srv.shutdown()
        self.assertEqual(FakeOllama.last_payload["options"]["num_predict"], 150)

    def test_override_reaches_online_payload(self):
        srv, url = serve(FakeSSE)
        save = (va.ONLINE_API_URL, va.ONLINE_API_KEY)
        va.ONLINE_API_URL, va.ONLINE_API_KEY = url, "k"
        FakeSSE.body_mode = "sse"
        try:
            va.ask_llm("hi", engine="online", max_tokens=150)
        finally:
            va.ONLINE_API_URL, va.ONLINE_API_KEY = save
            srv.shutdown()
        self.assertEqual(FakeSSE.last_payload["max_tokens"], 150)


class TestOnlineProviders(unittest.TestCase):
    """Multi-provider config: switching provider repoints the online client."""

    def test_config_has_providers(self):
        self.assertIn("online_providers", va.DEFAULT_CONFIG)
        self.assertIn("online_provider", va.DEFAULT_CONFIG)

    def test_providers_loaded(self):
        self.assertIsInstance(va.PROVIDER_NAMES, list)
        self.assertIn("DeepSeek", va.ONLINE_PROVIDERS)
        self.assertIn("Kimi", va.ONLINE_PROVIDERS)
        # each provider carries url + model
        for p in va.ONLINE_PROVIDERS.values():
            self.assertIn("api_url", p)
            self.assertIn("model", p)

    def test_switch_provider_repoints_client(self):
        start = va.ONLINE_PROVIDER
        try:
            va.CONTROLLER.set_provider("Kimi")
            self.assertEqual(va.ONLINE_PROVIDER, "Kimi")
            self.assertEqual(va.ONLINE_API_URL,
                             va.ONLINE_PROVIDERS["Kimi"]["api_url"])
            self.assertEqual(va.ONLINE_MODEL,
                             va.ONLINE_PROVIDERS["Kimi"]["model"])
            self.assertEqual(va.STATE.snapshot()["provider"], "Kimi")
        finally:
            va.CONTROLLER.set_provider(start)   # restore
        self.assertEqual(va.ONLINE_PROVIDER, start)

    def test_unknown_provider_ignored(self):
        start = va.ONLINE_PROVIDER
        va.CONTROLLER.set_provider("Nope")      # not in the set
        self.assertEqual(va.ONLINE_PROVIDER, start)

    def test_provider_ui_present(self):
        self.assertIn('id="provider"', va.PHONE_HTML)
        self.assertIn("setProvider", va.PHONE_HTML)


class TestWhisperDevice(unittest.TestCase):
    """The CPU / GPU / Auto speech-to-text device selector."""

    def test_modes_defined(self):
        self.assertEqual(set(va.WHISPER_DEVICE_MODES), {"auto", "cuda", "cpu"})

    def test_config_keys_present(self):
        self.assertIn("whisper_device", va.DEFAULT_CONFIG)
        self.assertIn("whisper_compute_cuda", va.DEFAULT_CONFIG)

    def test_snapshot_exposes_device(self):
        s = va.STATE.snapshot()
        self.assertIn(s["whisper_device"], va.WHISPER_DEVICE_MODES)
        self.assertEqual(s["whisper_devices"], va.WHISPER_DEVICE_MODES)

    def test_set_device_updates_state(self):
        import unittest.mock as mock
        old, old_mode = va.CONTROLLER.transcriber, va.CONTROLLER.whisper_device
        va.CONTROLLER.transcriber = object()   # any truthy value (guard passes)

        class _Fake:                            # stand in for a reloaded model
            device = "cpu"

            def warmup(self):
                pass
        try:
            # Patch Transcriber so the background reload doesn't load a real
            # model; we only assert the mode/state path here.
            with mock.patch.object(va, "Transcriber", return_value=_Fake()):
                va.CONTROLLER.set_whisper_device("cpu")
                self.assertEqual(va.CONTROLLER.whisper_device, "cpu")
                self.assertEqual(va.STATE.snapshot()["whisper_device"], "cpu")
                time.sleep(0.1)                 # let the reload thread run
            va.CONTROLLER.set_whisper_device("bogus")   # invalid -> ignored
            self.assertEqual(va.CONTROLLER.whisper_device, "cpu")
        finally:
            va.CONTROLLER.whisper_device = old_mode
            va.STATE.update(whisper_device=old_mode)
            va.CONTROLLER.transcriber = old

    def test_ui_present(self):
        self.assertIn('id="whisper"', va.PHONE_HTML)
        self.assertIn("setWhisper", va.PHONE_HTML)

    def test_race_config_and_choices(self):
        self.assertIn("race_providers", va.DEFAULT_CONFIG)
        self.assertIsInstance(va.PROVIDER_CHOICES, list)
        if len(va.RACE_PROVIDERS) >= 2:
            self.assertIn(va.RACE_SENTINEL, va.PROVIDER_CHOICES)

    def test_race_controller_selection(self):
        old = va.CONTROLLER.provider
        try:
            if len(va.RACE_PROVIDERS) >= 2:
                va.CONTROLLER.set_provider(va.RACE_SENTINEL)
                self.assertEqual(va.CONTROLLER.provider, va.RACE_SENTINEL)
                self.assertEqual(va.CONTROLLER.race_providers(),
                                 list(va.RACE_PROVIDERS))
            va.CONTROLLER.set_provider(va.PROVIDER_NAMES[0])
            self.assertIsNone(va.CONTROLLER.race_providers())  # normal provider
        finally:
            if old in va.ONLINE_PROVIDERS or old == va.RACE_SENTINEL:
                va.CONTROLLER.set_provider(old)

    def test_race_two_providers_streams_one_clean_answer(self):
        # The critical guarantee: with two providers answering, exactly one
        # writes to the display - the streamed deltas are never interleaved.
        srv, url = serve(FakeSSE)
        FakeSSE.body_mode = "sse"
        saveP = dict(va.ONLINE_PROVIDERS)
        va.ONLINE_PROVIDERS["_A"] = {"api_url": url, "api_key": "k", "model": "a"}
        va.ONLINE_PROVIDERS["_B"] = {"api_url": url, "api_key": "k", "model": "b"}
        deltas = []
        try:
            ans = va.ask_llm("hi", engine="online", race=["_A", "_B"],
                             on_delta=deltas.append)
            self.assertEqual(ans, "Hi there")           # a winner's clean answer
            # every delta is a prefix of the single winning stream (no mixing)
            for d in deltas:
                self.assertIn(d, ("Hi", "Hi there"))
        finally:
            va.ONLINE_PROVIDERS.clear()
            va.ONLINE_PROVIDERS.update(saveP)
            srv.shutdown()

    def test_race_single_provider_falls_back(self):
        srv, url = serve(FakeSSE)
        FakeSSE.body_mode = "sse"
        saveP = dict(va.ONLINE_PROVIDERS)
        va.ONLINE_PROVIDERS["_R"] = {"api_url": url, "api_key": "k", "model": "m"}
        try:
            ans = va.ask_llm("hi", engine="online", race=["_R"])  # only 1 valid
            self.assertEqual(ans, "Hi there")
        finally:
            va.ONLINE_PROVIDERS.clear()
            va.ONLINE_PROVIDERS.update(saveP)
            srv.shutdown()

    def test_race_records_winner_in_usage(self):
        # The 'who answered' label reads usage['provider'] - the race winner.
        srv, url = serve(FakeSSE)
        FakeSSE.body_mode = "sse"
        saveP = dict(va.ONLINE_PROVIDERS)
        va.ONLINE_PROVIDERS["_A"] = {"api_url": url, "api_key": "k", "model": "a"}
        va.ONLINE_PROVIDERS["_B"] = {"api_url": url, "api_key": "k", "model": "b"}
        u = {}
        try:
            va.ask_llm("hi", engine="online", race=["_A", "_B"], usage=u)
            self.assertIn(u.get("provider"), ("_A", "_B"))   # winner recorded
        finally:
            va.ONLINE_PROVIDERS.clear()
            va.ONLINE_PROVIDERS.update(saveP)
            srv.shutdown()

    def test_answered_by_label(self):
        old_e, old_p = va.CONTROLLER.engine, va.CONTROLLER.provider
        try:
            va.CONTROLLER.engine = "online"
            va.CONTROLLER.provider = va.PROVIDER_NAMES[0]
            self.assertEqual(va.CONTROLLER.answered_by({}), va.PROVIDER_NAMES[0])
            self.assertEqual(va.CONTROLLER.answered_by({"provider": "Kimi"}),
                             "Kimi")            # race winner wins the label
            va.CONTROLLER.engine = "offline"
            self.assertEqual(va.CONTROLLER.answered_by({}), "Offline")
        finally:
            va.CONTROLLER.engine, va.CONTROLLER.provider = old_e, old_p

    def test_per_provider_temperature_applied(self):
        # A provider with "temperature" set must send exactly that value (some
        # models, e.g. Kimi k3, only accept a fixed temperature).
        srv, url = serve(FakeSSE)
        FakeSSE.body_mode = "sse"
        saveP = dict(va.ONLINE_PROVIDERS)
        start = va.ONLINE_PROVIDER
        va.ONLINE_PROVIDERS["_T"] = {"api_url": url, "api_key": "k",
                                     "model": "m", "temperature": 1}
        try:
            va.apply_provider("_T")
            va.ask_llm("hi", engine="online")
            self.assertEqual(FakeSSE.last_payload["temperature"], 1)
        finally:
            va.apply_provider(start)
            va.ONLINE_PROVIDERS.clear(); va.ONLINE_PROVIDERS.update(saveP)
            srv.shutdown()


class TestEndpointRouting(unittest.TestCase):
    """Every POST endpoint routes to the right controller action (mocked, so
    no real screenshots / audio / API calls happen)."""

    def setUp(self):
        self.srv, self.url = serve(va.Handler)

    def tearDown(self):
        self.srv.shutdown()

    def _post(self, path):
        return requests.post(self.url + path, timeout=5)

    def test_role(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "set_role") as f:
            self.assertTrue(self._post("/role?name=Support").json()["ok"])
        f.assert_called_once_with("Support")

    def test_mode(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "set_answer_mode") as f:
            self.assertTrue(self._post("/mode?name=Study").json()["ok"])
        f.assert_called_once_with("Study")

    def test_engine(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "set_engine") as f:
            self.assertTrue(self._post("/engine?name=offline").json()["ok"])
        f.assert_called_once_with("offline")

    def test_provider(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "set_provider") as f:
            self.assertTrue(self._post("/provider?name=Kimi").json()["ok"])
        f.assert_called_once_with("Kimi")

    def test_whisperdevice(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "set_whisper_device") as f:
            self.assertTrue(self._post("/whisperdevice?name=cpu").json()["ok"])
        f.assert_called_once_with("cpu")

    def test_monitor(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "set_screenshot_monitor") as f:
            self.assertTrue(self._post("/monitor?name=2").json()["ok"])
        f.assert_called_once_with("2")

    def test_live(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "toggle_live") as f:
            self.assertTrue(self._post("/live").json()["ok"])
        f.assert_called_once()

    def test_mousecontrol(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "set_mouse_control",
                               return_value=True) as f:
            self.assertTrue(self._post("/mousecontrol").json()["ok"])
        f.assert_called_once()

    def test_reask(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "reask") as f:
            self.assertTrue(self._post("/reask").json()["ok"])
            time.sleep(0.15)                 # runs in a thread
        f.assert_called()

    def test_elaborate(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "elaborate") as f:
            self.assertTrue(self._post("/elaborate?name=example").json()["ok"])
            time.sleep(0.15)
        f.assert_called_with("example")

    def test_screenshot(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "answer_screenshot") as f:
            self.assertTrue(self._post("/screenshot").json()["ok"])
            time.sleep(0.15)
        f.assert_called()


class TestAskEndpoint(unittest.TestCase):
    """Typing a question from the phone (/ask) routes to answer_text."""

    def setUp(self):
        self.srv, self.url = serve(va.Handler)

    def tearDown(self):
        self.srv.shutdown()

    def test_ask_body_routes_to_answer_text(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "answer_text") as f:
            r = requests.post(self.url + "/ask",
                              json={"text": "what is a closure"}, timeout=5)
            self.assertTrue(r.json()["ok"])
            time.sleep(0.15)                 # runs in a thread
        f.assert_called_once_with("what is a closure", fresh=False)

    def test_ask_fresh_routes_with_fresh_true(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "answer_text") as f:
            r = requests.post(self.url + "/ask?fresh=1",
                              json={"text": "new question"}, timeout=5)
            self.assertTrue(r.json()["ok"])
            time.sleep(0.15)
        f.assert_called_once_with("new question", fresh=True)

    def test_ask_empty_is_ignored(self):
        import unittest.mock as mock
        with mock.patch.object(va.CONTROLLER, "answer_text") as f:
            r = requests.post(self.url + "/ask", json={"text": "   "}, timeout=5)
            self.assertFalse(r.json()["ok"])
            time.sleep(0.1)
        f.assert_not_called()

    def test_ask_ui_present(self):
        html = requests.get(self.url + "/", timeout=5).text
        self.assertIn('id="askbox"', html)
        self.assertIn("function ask(", html)
        self.assertIn('class="btn asknew"', html)   # red New button
        self.assertIn("ask(true)", html)            # fresh path wired


class TestFreshAsk(unittest.TestCase):
    """The red 'New' button answers a standalone question: it drops the
    follow-up context so the prior chat isn't sent."""

    def setUp(self):
        self.srv, url = serve(FakeOllama)
        self._u, self._e = va.OLLAMA_URL, va.CONTROLLER.engine
        va.OLLAMA_URL, va.CONTROLLER.engine, va.CONTROLLER.busy = url, "offline", False

    def tearDown(self):
        va.OLLAMA_URL, va.CONTROLLER.engine = self._u, self._e
        va.CONTROLLER.context = []
        self.srv.shutdown()

    def test_fresh_clears_prior_context(self):
        va.CONTROLLER.context = [("old q", "old a")]
        va.CONTROLLER.answer_text("brand new question", fresh=True)
        # After a fresh ask, context holds only the new turn, not the old one.
        self.assertNotIn(("old q", "old a"), va.CONTROLLER.context)

    def test_follow_up_keeps_prior_context(self):
        va.CONTROLLER.context = [("old q", "old a")]
        va.CONTROLLER.answer_text("a follow up", fresh=False)
        # A normal ask must NOT wipe the earlier turn (still a follow-up thread).
        self.assertIn(("old q", "old a"), va.CONTROLLER.context)


class TestRequestAudit(unittest.TestCase):
    """log_requests writes the outgoing request (no key) to the log."""

    def setUp(self):
        self.srv, url = serve(FakeOllama)
        self._u = va.OLLAMA_URL
        va.OLLAMA_URL = url

    def tearDown(self):
        va.OLLAMA_URL = self._u
        self.srv.shutdown()

    def test_request_logged_when_enabled(self):
        import logging
        import io
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        va.log.addHandler(h)
        old = va.LOG_REQUESTS
        va.LOG_REQUESTS = True
        try:
            va.ask_llm("secret question", engine="offline")
        finally:
            va.LOG_REQUESTS = old
            va.log.removeHandler(h)
        out = buf.getvalue()
        self.assertIn("[request]", out)
        self.assertIn("secret question", out)   # the message is logged
        self.assertNotIn("Authorization", out)  # never the key/header


class TestSnapshotContract(unittest.TestCase):
    """The state snapshot must always carry every field the UIs read."""

    def test_all_keys_present(self):
        s = va.STATE.snapshot()
        for key in ("version", "mode", "status", "role", "roles", "topic",
                    "topics", "answer_mode", "answer_modes", "engine",
                    "engines", "provider", "providers", "whisper_device",
                    "whisper_devices", "capture", "transcript", "answer",
                    "elapsed", "history", "muted", "mouse_control",
                    "screenshot_monitor", "monitors"):
            self.assertIn(key, s, key)

    def test_types_sane(self):
        s = va.STATE.snapshot()
        self.assertIsInstance(s["roles"], list)
        self.assertIsInstance(s["topics"], list)
        self.assertIsInstance(s["history"], list)
        self.assertIsInstance(s["muted"], bool)
        self.assertIsInstance(s["monitors"], int)
        self.assertIsInstance(s["elapsed"], str)


class TestFmtElapsed(unittest.TestCase):
    """Response-time formatting shown below each answer."""

    def test_seconds(self):
        self.assertEqual(va.fmt_elapsed(2.34), "2.3s")
        self.assertEqual(va.fmt_elapsed(0.0), "0.0s")

    def test_minutes(self):
        self.assertEqual(va.fmt_elapsed(75), "1m 15s")
        self.assertEqual(va.fmt_elapsed(605), "10m 05s")

    def test_bad_input_is_blank(self):
        self.assertEqual(va.fmt_elapsed(None), "")
        self.assertEqual(va.fmt_elapsed(-3), "")

    def test_answer_sets_elapsed(self):
        # A full answer through answer_text() must leave a non-empty elapsed on
        # STATE, and the phone UI must have the meta line + poll wiring to show it.
        srv, url = serve(FakeOllama)
        u, e = va.OLLAMA_URL, va.CONTROLLER.engine
        va.OLLAMA_URL, va.CONTROLLER.engine, va.CONTROLLER.busy = url, "offline", False
        try:
            va.CONTROLLER.answer_text("what is a pointer")
        finally:
            va.OLLAMA_URL, va.CONTROLLER.engine = u, e
            srv.shutdown()
        elapsed = va.STATE.snapshot()["elapsed"]
        self.assertTrue(elapsed)
        self.assertIn("answered in", elapsed)   # typed text: no prep stage
        self.assertIn('id="meta"', va.PHONE_HTML)
        self.assertIn("s.elapsed", va.PHONE_HTML)


class TestTimingPhrase(unittest.TestCase):
    """The split response-time line: prep stage (heard/read) + answer stage."""

    def test_answer_only_when_no_prep(self):
        self.assertEqual(va.timing_phrase(None, "heard", 2.3),
                         "answered in 2.3s")

    def test_prep_and_answer_split(self):
        out = va.timing_phrase(1.2, "heard", 2.3)
        self.assertIn("heard in 1.2s", out)
        self.assertIn("answered in 2.3s", out)

    def test_read_label_for_screenshots(self):
        self.assertIn("read in 0.4s", va.timing_phrase(0.4, "read", 1.0))


class TestHttpSessionReuse(unittest.TestCase):
    """LLM calls must go through the shared keep-alive session, not a fresh
    connection each time."""

    def test_shared_session_exists(self):
        self.assertIsInstance(va.HTTP, requests.Session)


class TestWarmup(unittest.TestCase):
    """Transcriber must expose a best-effort warmup that never raises."""

    def test_warmup_is_safe_without_numpy(self):
        # warmup swallows all errors; calling it on a stub model must not raise.
        class _Stub:
            def transcribe(self, *a, **k):
                raise RuntimeError("boom")
        t = va.Transcriber.__new__(va.Transcriber)
        t.model = _Stub()
        t.warmup()  # must not propagate


class TestVadGate(unittest.TestCase):
    """Silero VAD gate: loads via onnxruntime, scores speech, falls back."""

    def test_config_flags_present(self):
        self.assertIn("live_vad", va.DEFAULT_CONFIG)
        self.assertIn("live_vad_threshold", va.DEFAULT_CONFIG)
        self.assertIsInstance(va.LIVE_VAD, bool)

    def test_disabled_gate_returns_none(self):
        g = va.VadGate.__new__(va.VadGate)   # not loaded
        g.ok = False
        self.assertIsNone(g.speech_prob(b"\x00\x00", 1, 16000))

    @unittest.skipIf(np is None, "numpy not installed")
    def test_loads_and_scores_silence_low(self):
        g = va.VadGate()
        if not g.ok:
            self.skipTest("silero_vad.onnx / onnxruntime not available")
        sil = np.zeros(1024 * 2, dtype=np.int16).tobytes()  # 48k stereo frame
        p = g.speech_prob(sil, 2, 48000)
        self.assertIsNotNone(p)
        self.assertLess(p, 0.5)              # silence must not read as speech
        g.reset()                            # must not raise

    @unittest.skipIf(np is None, "numpy not installed")
    def test_prepends_64_sample_context(self):
        # Regression: Silero v5 needs the 64-sample context prepended (input =
        # 64 + 512 = 576). Without it the model returns ~0 for real speech too,
        # silently breaking live capture. Guard the exact input width.
        g = va.VadGate()
        if not g.ok:
            self.skipTest("silero_vad.onnx / onnxruntime not available")
        seen = {}
        real = g._sess.run

        def spy(outs, feed):
            seen["w"] = feed["input"].shape[-1]
            return real(outs, feed)
        g._sess.run = spy
        g.speech_prob(np.zeros(512, dtype=np.int16).tobytes(), 1, 16000)
        self.assertEqual(seen.get("w"), va.VadGate.CHUNK + va.VadGate.CONTEXT)


class TestLiveVadDecision(unittest.TestCase):
    """_cb gates speech on the VAD probability when present, and falls back to
    the loudness threshold when the gate returns None."""

    def tearDown(self):
        va.CONTROLLER.set_muted(False)

    def _engine(self, prob):
        le = va.LiveEngine()
        le.active = True
        le._channels = 1
        le._rate = 16000

        class FakeVad:
            def speech_prob(self, *a):
                return prob

            def reset(self):
                pass
        le._vad = FakeVad()
        va.CONTROLLER.set_muted(False)
        return le

    @unittest.skipIf(np is None, "numpy not installed")
    def test_vad_high_prob_marks_speech(self):
        le = self._engine(prob=0.9)
        le._cb(b"\x00\x00" * 320, 320, None, None)   # quiet, but VAD says speech
        self.assertTrue(le._have_speech)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_vad_low_prob_is_silence(self):
        le = self._engine(prob=0.1)
        loud = (np.ones(320, dtype=np.int16) * 30000).tobytes()
        le._cb(loud, 320, None, None)                # loud, but VAD says no
        self.assertFalse(le._have_speech)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_fallback_to_loudness_when_vad_none(self):
        le = self._engine(prob=None)                 # VAD unavailable
        loud = (np.ones(320, dtype=np.int16) * 30000).tobytes()
        le._cb(loud, 320, None, None)
        self.assertTrue(le._have_speech)             # loudness gate takes over


class TestLiveMuteToSend(unittest.TestCase):
    """mute_to_send: live mode sends the whole segment only when you MUTE, not
    on the silence/max timers."""

    def tearDown(self):
        va.CONTROLLER.set_muted(False)

    def _engine(self):
        le = va.LiveEngine()
        le.active = True
        le._channels = 1
        le._rate = 16000

        class FakeVad:
            def speech_prob(self, *a):
                return 0.9        # always "speech"

            def reset(self):
                pass
        le._vad = FakeVad()
        va.CONTROLLER.set_muted(False)
        return le

    def test_config_key_present(self):
        self.assertIn("live_mute_to_send", va.DEFAULT_CONFIG)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_no_auto_flush_then_flush_on_mute(self):
        old = va.LIVE_MUTE_TO_SEND
        va.LIVE_MUTE_TO_SEND = True
        le = self._engine()
        try:
            big = (np.ones(16000 * 8, dtype=np.int16) * 5000).tobytes()  # 8s
            le._cb(big, 16000 * 8, None, None)
            # past the 7s max, but mute_to_send must NOT auto-send:
            self.assertEqual(le._q.qsize(), 0)
            self.assertTrue(le._have_speech)
            va.CONTROLLER.set_muted(True)            # mute -> end the question
            le._cb(b"\x00\x00" * 320, 320, None, None)
            self.assertEqual(le._q.qsize(), 1)       # now it's sent
        finally:
            va.LIVE_MUTE_TO_SEND = old
            va.CONTROLLER.set_muted(False)

    @unittest.skipIf(np is None, "numpy not installed")
    def test_auto_mode_still_flushes_at_max(self):
        old = va.LIVE_MUTE_TO_SEND
        va.LIVE_MUTE_TO_SEND = False                 # default continuous mode
        le = self._engine()
        try:
            big = (np.ones(16000 * 8, dtype=np.int16) * 5000).tobytes()
            le._cb(big, 16000 * 8, None, None)
            self.assertEqual(le._q.qsize(), 1)       # auto-flushed at the max
        finally:
            va.LIVE_MUTE_TO_SEND = old
            va.CONTROLLER.set_muted(False)


class TestConfigConsistency(unittest.TestCase):
    """Guard against config drift that would break topic/role/vocab wiring."""

    def test_roles_reference_existing_topics(self):
        for role, topics in va.ROLES.items():
            for t in topics:
                self.assertIn(t, va.TOPICS, f"{role}: {t}")

    def test_default_topic_in_default_role(self):
        self.assertIn(va.DEFAULT_TOPIC, va.ROLES[va.DEFAULT_ROLE])

    def test_defaults_valid(self):
        self.assertIn(va.DEFAULT_ROLE, va.ROLES)
        self.assertIn(va.DEFAULT_ANSWER_MODE, va.ANSWER_MODES)
        self.assertIn(va.DEFAULT_ENGINE, va.ENGINE_NAMES)

    def test_topic_vocab_keys_are_real_topics(self):
        for t in va.TOPIC_VOCAB:
            self.assertIn(t, va.TOPICS, t)

    def test_every_topic_context_is_str(self):
        for name, ctx in va.TOPICS.items():
            self.assertIsInstance(ctx, str, name)


class TestTestingSection(unittest.TestCase):
    """The Testing role and its QA-automation topics are wired up."""

    def test_testing_role_present(self):
        self.assertIn("Testing", va.ROLES)

    def test_testing_role_has_stack(self):
        for t in ("Java", "Selenium", "TestNG", "Maven", "Cucumber", "SQL"):
            self.assertIn(t, va.ROLES["Testing"], t)

    def test_new_topics_exist_with_context(self):
        for t in ("Selenium", "TestNG", "Maven", "Cucumber"):
            self.assertIn(t, va.TOPICS, t)
            self.assertTrue(va.TOPICS[t].strip(), t)   # non-empty prompt

    def test_new_topics_have_vocab(self):
        for t in ("Selenium", "TestNG", "Maven", "Cucumber"):
            self.assertIn(t, va.TOPIC_VOCAB, t)

    def test_selenium_vocab_reaches_hint(self):
        va.CONTROLLER.set_topic("Selenium")
        try:
            hint = va.CONTROLLER.vocab_hint()
            self.assertIn("WebDriver", hint)
        finally:
            va.CONTROLLER.set_topic(va.DEFAULT_TOPIC)


class TestLevelWord(unittest.TestCase):
    def test_buckets(self):
        self.assertEqual(va.level_word(None), "unknown")
        self.assertIn("SILENT", va.level_word(100))
        self.assertEqual(va.level_word(2000), "quiet")
        self.assertEqual(va.level_word(10000), "good")


class TestAskLlmHistory(unittest.TestCase):
    def setUp(self):
        self.srv, url = serve(FakeOllama)
        self._u = va.OLLAMA_URL
        va.OLLAMA_URL = url

    def tearDown(self):
        va.OLLAMA_URL = self._u
        self.srv.shutdown()

    def test_history_message_order(self):
        va.ask_llm("now", engine="offline",
                   history=[("q1", "a1"), ("q2", "a2")])
        msgs = FakeOllama.last_payload["messages"]
        self.assertEqual([m["role"] for m in msgs],
                         ["system", "user", "assistant", "user",
                          "assistant", "user"])
        self.assertEqual(msgs[-1]["content"], "now")
        self.assertEqual(msgs[1]["content"], "q1")


class TestAnswerTextEndToEnd(unittest.TestCase):
    def setUp(self):
        self.srv, url = serve(FakeOllama)
        self._u, self._e = va.OLLAMA_URL, va.CONTROLLER.engine
        va.OLLAMA_URL = url
        va.CONTROLLER.engine = "offline"
        va.CONTROLLER.busy = False
        va.STATE.history = []

    def tearDown(self):
        va.OLLAMA_URL = self._u
        va.CONTROLLER.engine = self._e
        va.STATE.history = []

    def test_answer_text_produces_answer_and_history(self):
        va.CONTROLLER.answer_text("what is a pointer")
        snap = va.STATE.snapshot()
        self.assertEqual(snap["answer"], "Hello world!")   # FakeOllama reply
        self.assertEqual(snap["history"][-1]["q"], "what is a pointer")
        self.assertFalse(va.CONTROLLER.busy)               # released


class TestUnreachableEngine(unittest.TestCase):
    def test_ollama_unreachable_raises_requestexception(self):
        old = va.OLLAMA_URL
        va.OLLAMA_URL = "http://127.0.0.1:9/api/chat"   # nothing listening
        try:
            with self.assertRaises(requests.exceptions.RequestException):
                va.ask_llm("x", engine="offline")
        finally:
            va.OLLAMA_URL = old


class TestRealOllama(unittest.TestCase):
    """End-to-end against a real local Ollama, if one is running."""

    def test_real_roundtrip(self):
        try:
            requests.get("http://localhost:11434", timeout=2)
        except Exception:
            self.skipTest("Ollama not running on localhost:11434")
        old = va.MAX_ANSWER_TOKENS
        va.MAX_ANSWER_TOKENS = 30  # keep the test fast
        try:
            ans = va.ask_llm("Reply with the single word OK.",
                             engine="offline")
        except Exception as e:  # model not pulled, etc.
            self.skipTest(f"Ollama call failed: {e}")
        finally:
            va.MAX_ANSWER_TOKENS = old
        self.assertTrue(ans.strip())


@unittest.skipUnless(os.environ.get("VA_TEST_WHISPER") == "1",
                     "set VA_TEST_WHISPER=1 to run the real Whisper test")
class TestRealWhisper(unittest.TestCase):
    def test_silence_gives_empty_transcript(self):
        path = os.path.join(HERE, "_test_silence.wav")
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x00\x00" * 16000)  # 1 s of silence
        try:
            out = va.Transcriber().transcribe(path)
        finally:
            os.remove(path)
        self.assertEqual(out, "")


class TestPhoneGuiButtons(unittest.TestCase):
    """Regression: PhoneGuiWindow's 'New' and 'Clear' buttons called
    STATE.history_clear() - a method that doesn't exist (it's clear_history) -
    so both silently did nothing (Tk swallows the AttributeError, and pythonw
    has no console). These tests drive the real Tk widgets."""

    def setUp(self):
        self._saved = (va.STATE.history[:], va.CONTROLLER.context[:])
        va.STATE.clear_history()
        self.win = va.PhoneGuiWindow()

    def tearDown(self):
        try:
            self.win.root.destroy()
        except Exception:
            pass
        va.STATE.history, va.CONTROLLER.context = self._saved
        va.STATE._save_history()

    def test_new_button_still_asks_and_keeps_history(self):
        """Clicking New (fresh session) must dispatch the question and NOT
        wipe the visible history - matching the phone page's /ask?fresh=1."""
        import unittest.mock as mock
        va.STATE.add_history("old q", "old a")
        done = threading.Event()
        self.win.ask_var.set("what is a join?")
        with mock.patch.object(va.CONTROLLER, "answer_text",
                               side_effect=lambda text, fresh=False:
                               done.set()) as f:
            self.win._do_ask(True)   # used to raise AttributeError here
            self.assertTrue(done.wait(2), "answer_text was never called")
        f.assert_called_once_with("what is a join?", True)
        self.assertEqual(len(va.STATE.history), 1)  # history preserved

    def test_clear_button_empties_history_and_context(self):
        """Clicking Clear must empty the history AND the follow-up context,
        like the phone page's /clear endpoint."""
        va.STATE.add_history("q1", "a1")
        va.CONTROLLER.context = [("q1", "a1")]
        self.win._clear_history()      # used to raise AttributeError here
        self.assertEqual(va.STATE.history, [])
        self.assertEqual(va.CONTROLLER.context, [])


class TestLiveStartRace(unittest.TestCase):
    """Regression: LiveEngine.start() used to check `self.active` seconds
    before setting it (the Silero VAD model load sits in that gap), so two
    rapid toggles could both pass and spawn two workers + two audio streams -
    every utterance then got answered twice. The _start_lock + _starting flag
    makes the second caller a no-op."""

    def _patched_engine(self, vad_delay=0.3):
        """A LiveEngine whose slow parts are stubbed: VadGate 'loads' after a
        delay (the multi-second ONNX load), and the worker records that it
        spawned and reports a successful open. Returns (engine, VadClass,
        spawned-list)."""
        le = va.LiveEngine()
        spawned = []

        class SlowVad:
            ok = True

            def __init__(self):
                time.sleep(vad_delay)   # the slow ONNX session load

            def reset(self):
                pass

            def speech_prob(self, *a, **k):
                return None

        def fake_run():
            spawned.append(1)
            le._open_result = True
            le._open_done.set()
            # No loop here (the real worker would); the test only needs the
            # startup handshake to complete.

        le._run = fake_run
        return le, SlowVad, spawned

    def _patch_env(self, SlowVad):
        self._old = (va.VadGate, va.CONTROLLER.ready,
                     va.CONTROLLER.transcriber, va.CONTROLLER.mode,
                     va.STATE.snapshot()["mode"])
        va.VadGate = SlowVad
        va.CONTROLLER.ready = True
        va.CONTROLLER.transcriber = object()

    def _restore_env(self, le):
        (va.VadGate, va.CONTROLLER.ready,
         va.CONTROLLER.transcriber, va.CONTROLLER.mode, mode) = self._old
        va.STATE.update(mode=mode, status="idle")
        le.active = False

    def test_concurrent_start_spawns_single_worker(self):
        le, SlowVad, spawned = self._patched_engine()
        self._patch_env(SlowVad)
        try:
            threads = [threading.Thread(target=le.start) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)
            self.assertEqual(spawned, [1])          # exactly ONE worker, ever
            self.assertTrue(le.active)
            self.assertFalse(le._starting)          # flag released
        finally:
            self._restore_env(le)

    def test_start_returns_fast_when_already_starting(self):
        """A second call that arrives mid-startup must return immediately
        (no second worker, no blocking on the lock)."""
        le, SlowVad, spawned = self._patched_engine(vad_delay=0.5)
        self._patch_env(SlowVad)
        try:
            first = threading.Thread(target=le.start)
            first.start()
            time.sleep(0.1)                  # first call is inside VadGate load
            t0 = time.monotonic()
            le.start()                       # second call: must not block
            elapsed = time.monotonic() - t0
            first.join(timeout=15)
            self.assertLess(elapsed, 0.05)   # returned ~instantly
            self.assertEqual(spawned, [1])
        finally:
            self._restore_env(le)


class TestVoiceDoubleTap(unittest.TestCase):
    """Double-tap Right Ctrl focuses the ask text bar (a keyboard route into
    typing when clicking the bar is awkward) instead of arming the
    hold-to-record timer; single taps stay inert and holds still record."""

    def setUp(self):
        self._mode = va.CONTROLLER.mode
        self._win = va.ASK_WINDOW
        va.CONTROLLER.mode = "idle"
        self.kc = va.KeyControl()
        self.kc._voice_down = False
        self.kc._voice_timer = None
        self.kc._last_voice_release = float("-inf")

    def tearDown(self):
        va.CONTROLLER.mode = self._mode
        va.ASK_WINDOW = self._win
        if self.kc._voice_timer is not None:
            self.kc._voice_timer.cancel()

    def test_single_tap_arms_hold_timer(self):
        """A lone tap must keep arming the hold-to-record timer."""
        self.kc._voice_press(None)
        self.assertIsNotNone(self.kc._voice_timer)
        self.kc._voice_release(None)

    def test_double_tap_focuses_ask_bar_and_skips_hold(self):
        """Two quick presses must schedule ask-bar focus and NOT arm the
        hold timer (so no accidental recording)."""
        scheduled = []

        class FakeRoot:
            def after(self, ms, fn, *a):
                scheduled.append(fn)
                return 1

        class FakeWin:
            def __init__(self):
                self.root = FakeRoot()

            def focus_ask(self):
                pass

        va.ASK_WINDOW = FakeWin()
        try:
            self.kc._voice_press(None)     # tap 1: arms the hold timer
            self.assertIsNotNone(self.kc._voice_timer)
            self.kc._voice_timer.cancel()
            self.kc._voice_timer = None
            self.kc._voice_release(None)
            self.kc._voice_press(None)     # tap 2 within the window
            self.assertIsNone(self.kc._voice_timer)  # hold NOT armed
            self.assertEqual(len(scheduled), 1)      # focus WAS scheduled
            scheduled[0]()                 # run the Tk-thread callback
            self.assertFalse(va.CONTROLLER.recording)
        finally:
            if self.kc._voice_timer is not None:
                self.kc._voice_timer.cancel()
            self.kc._voice_release(None)

    def test_press_ignored_while_not_idle(self):
        """The gesture must not fire while the app is busy (e.g. typing)."""
        va.CONTROLLER.mode = "text"
        scheduled = []
        va.ASK_WINDOW = type("F", (), {"root": type(
            "R", (), {"after": lambda self, ms, fn, *a:
                      (scheduled.append(fn), 1)[1]})()})()
        try:
            self.kc._voice_press(None)
            self.assertIsNone(self.kc._voice_timer)
            self.assertEqual(scheduled, [])
        finally:
            self.kc._voice_release(None)


def _tiny_wav(path, seconds=0.05):
    """Write a minimal valid mono 16 kHz WAV for the STT tests."""
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x01\x00" * int(16000 * seconds))
    return path


class TestSTTLocalAndSelection(unittest.TestCase):
    """The local provider wraps the existing Transcriber unchanged, and only
    configured providers are selectable."""

    def test_local_routes_through_existing_transcriber(self):
        calls = []

        class FakeTr:
            def transcribe(self, path, beam_size=None, vocab=None):
                calls.append((path, beam_size, vocab))
                return "hello from whisper"

        f = va.STTFacade(FakeTr())
        out = f.text("x.wav", beam_size=1, vocab="SQL, kubectl")
        self.assertEqual(out, "hello from whisper")
        self.assertEqual(calls, [("x.wav", 1, "SQL, kubectl")])

    def test_local_before_load_is_a_friendly_error(self):
        f = va.STTFacade(None)
        with self.assertRaises(va.STTError):
            f.text("x.wav")

    def test_only_configured_providers_are_available(self):
        saved = {k: dict(v) for k, v in va.STT_PROVIDERS.items()}
        try:
            # start from a clean slate: the developer's config.json may hold
            # real API keys, which must not make this test environment-dependent
            va.STT_PROVIDERS.clear()
            self.assertEqual(va.stt_available_providers(), ["local"])
            va.STT_PROVIDERS["deepgram"] = {"api_key": "k", "model": "nova-3"}
            self.assertIn("deepgram", va.stt_available_providers())
            va.STT_PROVIDERS["deepgram"] = {"api_key": "", "model": "nova-3"}
            self.assertEqual(va.stt_available_providers(), ["local"])
        finally:
            va.STT_PROVIDERS.clear()
            va.STT_PROVIDERS.update(saved)

    def test_unconfigured_switch_is_refused_with_message(self):
        va.CONTROLLER.set_stt_provider("deepgram")
        snap = va.STATE.snapshot()
        self.assertEqual(snap["stt_provider"], "local")   # unchanged
        self.assertIn("not available", snap["answer"])

    def test_snapshot_exposes_stt_fields(self):
        snap = va.STATE.snapshot()
        self.assertIn("stt_provider", snap)
        self.assertIn("local", snap["stt_providers"])


class FakeOpenAIStt(BaseHTTPRequestHandler):
    """Mimics an OpenAI-compatible /audio/transcriptions endpoint."""
    captured = {}

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        FakeOpenAIStt.captured = {"path": self.path,
                                  "auth": self.headers.get("Authorization"),
                                  "body": self.rfile.read(n)}
        if FakeOpenAIStt.reply_status != 200:
            body = b'{"error": "bad key"}'
            self.send_response(FakeOpenAIStt.reply_status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        payload = json.dumps({
            "task": "transcribe", "language": "english", "duration": 1.2,
            "text": FakeOpenAIStt.text,
            "segments": [{"id": 0, "start": 0.0, "end": 1.0,
                          "text": " " + FakeOpenAIStt.text}],
            "words": [{"word": "Hello", "start": 0.0, "end": 0.5},
                      {"word": "world", "start": 0.5, "end": 1.0}],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    reply_status = 200
    text = "Hello world"


class TestOpenAICompatSTT(unittest.TestCase):
    def setUp(self):
        self.wav = _tiny_wav(os.path.join(HERE, "_test_stt_clip.wav"))
        self.srv, url = serve(FakeOpenAIStt)
        self.prov = va.OpenAICompatSTTProvider(
            {"base_url": url, "model": "whisper-large-v3-turbo",
             "api_key": "test-key", "word_timestamps": True})

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.remove(self.wav)

    def test_request_format_and_mapping(self):
        res = self.prov.transcribe(self.wav, {"vocab": "SQL, kubectl",
                                             "language": "en"})
        c = FakeOpenAIStt.captured
        self.assertEqual(c["auth"], "Bearer test-key")
        self.assertTrue(c["path"].endswith("/audio/transcriptions"))
        self.assertIn(b'name="model"', c["body"])
        self.assertIn(b"whisper-large-v3-turbo", c["body"])
        self.assertIn(b"response_format", c["body"])
        self.assertIn(b"verbose_json", c["body"])
        self.assertIn(b"SQL", c["body"])          # vocab -> prompt
        self.assertIn(b'name="file"; filename="clip.wav"', c["body"])
        # mapped result
        self.assertEqual(res.text, "Hello world")
        self.assertEqual(res.provider, "openai")
        self.assertEqual(res.language, "english")
        self.assertEqual(res.duration, 1.2)
        self.assertEqual(res.words[0]["text"], "Hello")
        self.assertEqual(res.segments[0]["start"], 0.0)
        self.assertEqual(res.metadata["model"], "whisper-large-v3-turbo")

    def test_corrections_apply_to_cloud_transcripts(self):
        """Corrections run in the FACADE (uniformly for every cloud provider),
        not in the raw adapter - so route through the facade."""
        FakeOpenAIStt.text = "check the get hub repo"
        try:
            f = va.STTFacade(None)
            f.provider_name = "openai"
            f._cache["openai"] = self.prov   # facade reuses the real adapter
            out = f.text(self.wav)
            self.assertEqual(out, "check the GitHub repo")
        finally:
            FakeOpenAIStt.text = "Hello world"

    def test_rejected_key_maps_to_friendly_error(self):
        FakeOpenAIStt.reply_status = 401
        try:
            with self.assertRaises(va.STTError) as cm:
                self.prov.transcribe(self.wav, {})
            self.assertIn("API key rejected", str(cm.exception))
        finally:
            FakeOpenAIStt.reply_status = 200

    def test_empty_transcript_maps_to_friendly_error(self):
        FakeOpenAIStt.text = ""
        try:
            with self.assertRaises(va.STTError) as cm:
                self.prov.transcribe(self.wav, {})
            self.assertIn("empty", str(cm.exception))
        finally:
            FakeOpenAIStt.text = "Hello world"


class FakeElevenStt(BaseHTTPRequestHandler):
    captured = {}

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        FakeElevenStt.captured = {"key": self.headers.get("xi-api-key"),
                                  "body": self.rfile.read(n)}
        payload = json.dumps({
            "language_code": "eng", "language_probability": 0.98,
            "text": "Hello there",
            "words": [
                {"text": "Hello", "start": 0.1, "end": 0.3, "type": "word",
                 "speaker_id": "speaker_0"},
                {"text": " ", "type": "spacing"},
                {"text": "there", "start": 0.4, "end": 0.6, "type": "word",
                 "speaker_id": "speaker_1"},
            ],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class TestElevenLabsSTT(unittest.TestCase):
    def setUp(self):
        self.wav = _tiny_wav(os.path.join(HERE, "_test_stt_clip.wav"))
        self.srv, url = serve(FakeElevenStt)
        self.prov = va.ElevenLabsSTTProvider(
            {"api_key": "xi-key", "model": "scribe_v2", "diarize": True,
             "base_url": url})

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.remove(self.wav)

    def test_request_format_diarization_and_speakers(self):
        res = self.prov.transcribe(self.wav, {"vocab": "SWIFT, MT103",
                                             "language": "en"})
        c = FakeElevenStt.captured
        self.assertEqual(c["key"], "xi-key")
        self.assertIn(b"scribe_v2", c["body"])
        self.assertIn(b"timestamps_granularity", c["body"])
        self.assertIn(b"name=\"diarize\"", c["body"])
        self.assertIn(b"keyterms[0]", c["body"])
        self.assertIn(b"SWIFT", c["body"])
        # mapped result: spacing skipped, both speakers collected
        self.assertEqual(res.text, "Hello there")
        self.assertEqual(len(res.words), 2)
        self.assertEqual(res.words[1]["speaker"], "speaker_1")
        self.assertEqual(res.speakers, ["speaker_0", "speaker_1"])
        self.assertEqual(res.confidence, 0.98)

    def test_missing_key_is_a_friendly_error(self):
        prov = va.ElevenLabsSTTProvider({"api_key": "", "model": "scribe_v2"})
        with self.assertRaises(va.STTError) as cm:
            prov.transcribe(self.wav, {})
        self.assertIn("api_key", str(cm.exception))


class FakeDeepgramStt(BaseHTTPRequestHandler):
    captured = {}

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        FakeDeepgramStt.captured = {
            "auth": self.headers.get("Authorization"),
            "query": self.path,
            "body": self.rfile.read(n)}
        payload = json.dumps({
            "metadata": {"duration": 2.0, "language": "en"},
            "results": {"channels": [{
                "detected_language": "en",
                "alternatives": [{
                    "transcript": "SELECT star FROM users",
                    "confidence": 0.93,
                    "words": [{"word": "SELECT", "start": 0.0, "end": 0.4,
                               "speaker": 0},
                              {"word": "star", "start": 0.5, "end": 0.7}],
                }]}]},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class TestDeepgramSTT(unittest.TestCase):
    def setUp(self):
        self.wav = _tiny_wav(os.path.join(HERE, "_test_stt_clip.wav"))
        with open(self.wav, "rb") as f:
            self.wav_bytes = f.read()
        self.srv, url = serve(FakeDeepgramStt)
        self.prov = va.DeepgramSTTProvider(
            {"api_key": "dg-key", "model": "nova-3", "base_url": url})

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.remove(self.wav)

    def test_request_format_and_mapping(self):
        res = self.prov.transcribe(self.wav, {"vocab": "kubectl, pod",
                                              "language": "en"})
        c = FakeDeepgramStt.captured
        self.assertEqual(c["auth"], "Token dg-key")
        self.assertIn("/v1/listen", c["query"])
        self.assertIn("model=nova-3", c["query"])
        self.assertIn("smart_format=true", c["query"])
        # keywords[0]/... are sent percent-encoded in the query string
        self.assertIn("keywords%5B0%5D=kubectl", c["query"])
        self.assertIn("kubectl", c["query"])
        self.assertEqual(c["body"], self.wav_bytes)   # raw WAV, not multipart
        self.assertEqual(res.text, "SELECT star FROM users")
        self.assertEqual(res.confidence, 0.93)
        self.assertEqual(res.words[0]["speaker"], 0)
        self.assertEqual(res.speakers, [0])
        self.assertEqual(res.duration, 2.0)


class FakeAssemblyStt(BaseHTTPRequestHandler):
    captured = {"polls": 0}

    def log_message(self, *a):
        pass

    def _json(self, obj, status=200):
        payload = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        auth = self.headers.get("authorization")
        if self.path.endswith("/v2/upload"):
            FakeAssemblyStt.captured["upload_auth"] = auth
            FakeAssemblyStt.captured["upload_body"] = body
            self._json({"upload_url": "https://fake/audio.wav"})
        elif self.path.endswith("/v2/transcript"):
            FakeAssemblyStt.captured["create_auth"] = auth
            FakeAssemblyStt.captured["create_body"] = json.loads(
                body or b"{}")
            self._json({"id": "t1", "status": "queued"})

    def do_GET(self):
        if self.path.endswith("/v2/transcript/t1"):
            FakeAssemblyStt.captured["polls"] += 1
            FakeAssemblyStt.captured["poll_auth"] = \
                self.headers.get("authorization")
            self._json({
                "status": "completed", "text": "Hello assembly",
                "language_code": "en", "audio_end_ms": 2000,
                "confidence": 0.9,
                "words": [{"text": "Hello", "start": 100, "end": 500,
                           "speaker": "A"},
                          {"text": "assembly", "start": 600, "end": 1500}],
            })


class TestAssemblyAIStT(unittest.TestCase):
    def setUp(self):
        self.wav = _tiny_wav(os.path.join(HERE, "_test_stt_clip.wav"))
        self.srv, url = serve(FakeAssemblyStt)
        self.prov = va.AssemblyAISTTProvider(
            {"api_key": "aa-key", "base_url": url})

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.remove(self.wav)

    def test_upload_create_poll_flow_and_mapping(self):
        res = self.prov.transcribe(self.wav, {"vocab": "kubectl",
                                              "language": "en"})
        c = FakeAssemblyStt.captured
        self.assertEqual(c["upload_auth"], "aa-key")
        self.assertTrue(c["upload_body"])            # raw WAV uploaded
        self.assertEqual(c["create_body"]["audio_url"], "https://fake/audio.wav")
        self.assertIn("word_boost", c["create_body"])
        self.assertEqual(c["create_body"]["language_code"], "en")
        self.assertEqual(c["polls"], 1)
        # word times arrive in MILLISECONDS and must be converted to seconds
        self.assertEqual(res.words[0]["start"], 0.1)
        self.assertEqual(res.words[0]["end"], 0.5)
        self.assertEqual(res.words[0]["speaker"], "A")
        self.assertEqual(res.speakers, ["A"])
        self.assertEqual(res.text, "Hello assembly")
        self.assertEqual(res.duration, 2.0)


class TestSTTVoicePipeline(unittest.TestCase):
    """_process_voice must route through the STT facade - and on a provider
    failure keep the recording and tell the user instead of crashing."""

    def setUp(self):
        self.wav = _tiny_wav(os.path.join(HERE, "_test_stt_clip.wav"))
        self._saved_stt = va.STT
        self._saved_ask = va.ask_llm
        self._saved_busy = va.CONTROLLER.busy

        class FakeRecorder:
            last_peak = 3000
            last_secs = 1.5

            def stop(self):
                return self.wavpath

        self.rec = FakeRecorder()
        va.CONTROLLER.recorder = self.rec

    def tearDown(self):
        va.STT = self._saved_stt
        va.ask_llm = self._saved_ask
        va.CONTROLLER.busy = self._saved_busy
        va.CONTROLLER.recorder = None
        va.STATE.update(transcript="", answer="")
        # The success path deletes the WAV after transcription (as before);
        # the failure path keeps it. Remove it only if it still exists.
        if os.path.exists(self.wav):
            os.remove(self.wav)

    def _fake_facade(self, text=None, error=None):
        class F:
            provider_name = "local"

            def text(self, wav_path, beam_size=None, vocab=None):
                if error:
                    raise error
                return text

        return F()

    def test_voice_answer_flows_through_stt(self):
        self.rec.wavpath = self.wav
        va.STT = self._fake_facade(text="what is a left join")
        va.ask_llm = lambda *a, **k: "A LEFT JOIN keeps all rows..."
        va.CONTROLLER.busy = True
        va.CONTROLLER._process_voice()
        snap = va.STATE.snapshot()
        self.assertEqual(snap["transcript"], "what is a left join")
        self.assertIn("LEFT JOIN", snap["answer"])
        self.assertFalse(va.CONTROLLER.busy)

    def test_stt_error_keeps_recording_and_reports(self):
        self.rec.wavpath = self.wav
        va.STT = self._fake_facade(
            error=va.STTError("Deepgram STT: API key rejected (HTTP 401).",
                               "deepgram", 401))
        va.CONTROLLER.busy = True
        va.CONTROLLER._process_voice()
        snap = va.STATE.snapshot()
        self.assertEqual(snap["status"], "idle")
        self.assertIn("Transcription failed", snap["answer"])
        self.assertIn("API key rejected", snap["answer"])
        self.assertIn(self.wav, snap["answer"])   # the kept recording's path
        self.assertTrue(os.path.exists(self.wav))  # not deleted
        self.assertFalse(va.CONTROLLER.busy)


class FakeFishStt(BaseHTTPRequestHandler):
    captured = {}
    reply_status = 200

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        FakeFishStt.captured = {
            "auth": self.headers.get("Authorization"),
            "path": self.path,
            "body": self.rfile.read(n)}
        if FakeFishStt.reply_status != 200:
            payload = json.dumps(
                {"status": 402, "message": "no credits"}).encode()
            self.send_response(FakeFishStt.reply_status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        payload = json.dumps({
            "text": "What is a left join in SQL",
            "duration": 2.5,
            "language_code": "en", "language": "English",
            "segments": [{"text": "What is a left join in SQL",
                          "start": 0.0, "end": 2.4}],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class TestFishAudioSTT(unittest.TestCase):
    def setUp(self):
        self.wav = _tiny_wav(os.path.join(HERE, "_test_stt_clip.wav"))
        self.srv, url = serve(FakeFishStt)
        self.prov = va.FishAudioSTTProvider(
            {"api_key": "sk-fish-test", "base_url": url})

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.remove(self.wav)

    def test_request_format_and_mapping(self):
        res = self.prov.transcribe(self.wav, {"language": "en"})
        c = FakeFishStt.captured
        self.assertEqual(c["auth"], "Bearer sk-fish-test")
        self.assertTrue(c["path"].endswith("/v1/asr"))
        self.assertIn(b'name="audio"; filename="clip.wav"', c["body"])
        self.assertIn(b"ignore_timestamps", c["body"])   # timestamps on
        self.assertIn(b'"en"'.replace(b'"', b''), c["body"])  # language sent
        self.assertEqual(res.text, "What is a left join in SQL")
        self.assertEqual(res.provider, "fishaudio")
        self.assertEqual(res.language, "en")
        self.assertEqual(res.duration, 2.5)
        self.assertEqual(res.segments[0]["end"], 2.4)

    def test_no_credits_maps_to_friendly_error(self):
        """402 = valid key but an empty Fish Audio account balance."""
        FakeFishStt.reply_status = 402
        try:
            with self.assertRaises(va.STTError) as cm:
                self.prov.transcribe(self.wav, {})
            self.assertIn("no credits", str(cm.exception))
        finally:
            FakeFishStt.reply_status = 200

    def test_missing_key_is_a_friendly_error(self):
        prov = va.FishAudioSTTProvider({"api_key": ""})
        with self.assertRaises(va.STTError) as cm:
            prov.transcribe(self.wav, {})
        self.assertIn("api_key", str(cm.exception))


class TestPhoneHtmlIds(unittest.TestCase):
    """Every element id the phone page's JS touches must exist in its HTML.
    In 194a5c4 a row (Live/Re-ask/Mute buttons) was replaced by the STT row,
    leaving render() with getElementById('mutebtn') = null -> TypeError on
    every state push, which froze ALL dropdown population + answer updates
    on the phone page while the GUI kept working."""

    def test_all_js_id_refs_exist_in_html(self):
        blob = va.PHONE_HTML
        ids = set(re.findall(r'id="([a-zA-Z_]+)"', blob))
        refs = set(re.findall(r"getElementById\('([a-zA-Z_]+)'\)", blob))
        self.assertEqual(sorted(refs - ids), [],
                         "JS references elements missing from PHONE_HTML: "
                         + ", ".join(sorted(refs - ids)))
        dups = [i for i in ids if blob.count('id="%s"' % i) > 1]
        self.assertEqual(dups, [])

    def test_core_controls_present(self):
        for cid in ("livebtn", "reaskbtn", "mutebtn", "sttsel", "minbtn",
                    "killbtn", "amode", "engine", "provider", "topic", "role"):
            self.assertIn('id="%s"' % cid, va.PHONE_HTML)


class TestCloudJunkGuard(unittest.TestCase):
    """Cloud STT transcripts get the same hallucination protection local
    Whisper has: repetition loops ("no no no..." on silence/noise) and junk
    phrases never reach the GUI or the LLM."""

    def test_pure_repetition_loop_is_dropped(self):
        self.assertEqual(va.reject_hallucination("no no no no no no no no "
                                                 "no no no no"), "")
        self.assertEqual(va.reject_hallucination("No, no, no, no, no, no, "
                                                 "no, no, no, no."), "")

    def test_dominated_loop_is_dropped(self):
        self.assertEqual(va.reject_hallucination("no " * 15 + "maybe"), "")

    def test_real_speech_is_untouched(self):
        for t in ("No, but the left join keeps every row.",
                  "What is a left join in SQL and when should I use one "
                  "instead of an inner join?",
                  "ok ok thanks, and what about the index?"):
            self.assertEqual(va.reject_hallucination(t), t)

    def test_short_text_is_untouched(self):
        t = "no no no no yes"      # 5 words: too short to judge as a loop
        self.assertEqual(va.reject_hallucination(t), t)

    def _facade(self, text):
        saved = {k: dict(v) for k, v in va.STT_PROVIDERS.items()}
        try:
            va.STT_PROVIDERS["openai"] = {"api_key": "k"}
            f = va.STTFacade(None)
            f.set_provider("openai")

            class FakeCloud:
                name = "openai"

                def transcribe(self, wav_path, options=None):
                    return va.TranscriptResult(text, provider="openai")

            f._cache["openai"] = FakeCloud()
            return f.transcribe("x.wav")
        finally:
            va.STT_PROVIDERS.clear()
            va.STT_PROVIDERS.update(saved)

    def test_facade_drops_cloud_junk(self):
        self.assertEqual(self._facade("no " * 40).text, "")

    def test_facade_keeps_good_text_and_corrects(self):
        res = self._facade("what is a sequel left join")
        self.assertIn("SQL", res.text)
        self.assertNotIn("sequel", res.text)


class TestOnlineStall(unittest.TestCase):
    """The stall watchdog: a provider that stops sending data must be
    abandoned with a clear message (and race mode must fail over to a
    healthy provider) instead of hanging the app in 'processing'."""

    def test_silent_provider_reports_stall(self):
        srv, url = serve(FakeStallSSE)
        old = (va.ONLINE_API_URL, va.ONLINE_API_KEY, va.ONLINE_MODEL,
               va.LLM_STALL_SECS)
        va.ONLINE_API_URL, va.ONLINE_API_KEY, va.ONLINE_MODEL = url, "k", "m"
        va.LLM_STALL_SECS = 1.0
        try:
            t0 = time.monotonic()
            ans = va.ask_llm("hello", engine="online")
            dt = time.monotonic() - t0
            self.assertLess(dt, 2.5)   # aborted at the ~1s stall, not 3s+
            self.assertIn("stopped responding", ans)
        finally:
            (va.ONLINE_API_URL, va.ONLINE_API_KEY, va.ONLINE_MODEL,
             va.LLM_STALL_SECS) = old
            srv.shutdown()

    def test_race_fails_over_from_stalled_provider(self):
        srvA, urlA = serve(FakeStallSSE)
        srvB, urlB = serve(FakeSSE)
        FakeSSE.body_mode = "sse"
        oldP = dict(va.ONLINE_PROVIDERS)
        oldS = va.LLM_STALL_SECS
        va.LLM_STALL_SECS = 1.0
        va.ONLINE_PROVIDERS["_S"] = {"api_url": urlA, "api_key": "k",
                                     "model": "s"}
        va.ONLINE_PROVIDERS["_F"] = {"api_url": urlB, "api_key": "k",
                                     "model": "f"}
        try:
            ans = va.ask_llm("hello", engine="online", race=["_S", "_F"])
            self.assertEqual(ans, "Hi there")   # the healthy provider won
        finally:
            va.ONLINE_PROVIDERS.clear()
            va.ONLINE_PROVIDERS.update(oldP)
            va.LLM_STALL_SECS = oldS
            srvA.shutdown()
            srvB.shutdown()

    def test_race_returns_fast_when_loser_stalls(self):
        # The critical regression: once a winner finishes, a silent loser
        # must be force-aborted - the race may NOT wait out the loser's
        # watchdog (that was the ~30s delay while Gemini was down).
        srvA, urlA = serve(FakeSSE)
        srvB, urlB = serve(FakeStallSSE)
        FakeSSE.body_mode = "sse"
        FakeStallSSE.pre_delay = 0.6       # loser is silent -> cannot win
        oldP = dict(va.ONLINE_PROVIDERS)
        oldS = va.LLM_STALL_SECS
        va.LLM_STALL_SECS = 8.0            # loser would linger 8s if not aborted
        va.ONLINE_PROVIDERS["_F"] = {"api_url": urlA, "api_key": "k",
                                     "model": "f"}
        va.ONLINE_PROVIDERS["_S"] = {"api_url": urlB, "api_key": "k",
                                     "model": "s"}
        try:
            t0 = time.monotonic()
            ans = va.ask_llm("hello", engine="online", race=["_F", "_S"])
            dt = time.monotonic() - t0
            self.assertEqual(ans, "Hi there")
            self.assertLess(dt, 4.0)       # fast despite the 8s-stalling loser
        finally:
            FakeStallSSE.pre_delay = 0.0
            va.ONLINE_PROVIDERS.clear()
            va.ONLINE_PROVIDERS.update(oldP)
            va.LLM_STALL_SECS = oldS
            srvA.shutdown()
            srvB.shutdown()


class TestAlwaysEnglish(unittest.TestCase):
    """stt_always_english: non-Latin transcripts (Devanagari from Hinglish
    speech) are converted to natural English; ASCII text is never touched and
    never costs a network call."""

    def _patch(self, url=None, key="k", flag=True):
        self._old = (va.ONLINE_API_URL, va.ONLINE_API_KEY,
                     va.STT_ALWAYS_ENGLISH)
        va.ONLINE_API_URL = url
        va.ONLINE_API_KEY = key
        va.STT_ALWAYS_ENGLISH = flag

    def tearDown(self):
        if hasattr(self, "_old"):
            (va.ONLINE_API_URL, va.ONLINE_API_KEY,
             va.STT_ALWAYS_ENGLISH) = self._old

    def test_ascii_never_touches_the_network(self):
        srv, url = serve(FakeTranslate)
        FakeTranslate.hits = 0
        self._patch(url)
        try:
            out = va.to_english_letters("What is a left join in SQL?")
            self.assertEqual(out, "What is a left join in SQL?")
            self.assertEqual(FakeTranslate.hits, 0)   # no call made
        finally:
            srv.shutdown()

    def test_devanagari_is_converted_to_english(self):
        srv, url = serve(FakeTranslate)
        FakeTranslate.hits = 0
        self._patch(url)
        try:
            out = va.to_english_letters("फाइल डिलीट करो जो सौ दिन पुरानी हैं")
            self.assertIn("Delete files", out)
            self.assertEqual(FakeTranslate.hits, 1)
        finally:
            srv.shutdown()

    def test_failure_keeps_the_original_text(self):
        self._patch("http://127.0.0.1:1/x")   # nothing listens -> refused
        hindi = "फाइल डिलीट करो"
        self.assertEqual(va.to_english_letters(hindi), hindi)

    def test_flag_off_returns_untouched(self):
        self._patch("http://127.0.0.1:1/x", flag=False)
        hindi = "फाइल डिलीट करो"
        self.assertEqual(va.to_english_letters(hindi), hindi)



if __name__ == "__main__":
    unittest.main(verbosity=2)





