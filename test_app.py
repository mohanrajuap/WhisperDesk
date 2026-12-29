"""Verification suite for the modular Voice Answer rewrite."""

import json
import sys
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import audio
import capture_guard
import config
import controller as ctrl_mod
import hooks
import llm
import main
import state
import stt
import ui
import web_server


class TestModularVoiceAnswer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        main.wire_modules()

    def test_config_loads_local_copy_with_keys(self):
        local_cfg = Path(config.BASE_DIR) / "config.json"
        if local_cfg.exists():
            self.assertEqual(Path(config.CONFIG_PATH).resolve(), local_cfg.resolve())
        self.assertGreater(len(config.TOPIC_NAMES), 10)
        self.assertIn("Developer", config.ROLE_NAMES)
        self.assertTrue(config.VAD_MODEL_PATH.endswith("silero_vad.onnx"))
        # If local config has API keys configured, confirm loader sees them (never printed).
        has_online_keys = sum(
            1 for p in config.ONLINE_PROVIDERS.values()
            if str((p or {}).get("api_key", "")).strip()
        )
        if local_cfg.exists() and config.DEFAULT_ENGINE == "online" and has_online_keys == 0:
            self.skipTest("Online engine selected in config.json but no API keys configured yet")

    def test_audio_helpers(self):
        # 48 kHz stereo int16 silence-ish pulse -> 16 kHz mono
        import struct
        frames = struct.pack("<" + "hh" * 480, *([1000, -1000] * 480))
        out, ch, rate = audio.downmix_for_whisper(frames, 2, 48000)
        self.assertEqual(ch, 1)
        self.assertEqual(rate, 16000)
        self.assertGreater(len(out), 0)

        norm = stt.normalize_pcm(struct.pack("<100h", *([600] * 100)))
        self.assertEqual(len(norm), 200)

    def test_stt_cleanup_and_hallucination_guard(self):
        self.assertEqual(stt.clean_transcript("Thanks for watching!"), "")
        self.assertEqual(stt.clean_transcript("  hello   world  "), "hello world")
        self.assertEqual(stt.reject_hallucination("no " * 40), "")
        self.assertEqual(stt.reject_hallucination("what is sql join"), "what is sql join")
        self.assertEqual(stt.apply_corrections("explain my sequel"), "explain MySQL")

    def test_smart_auto_filler_guard(self):
        # Filler-only utterances must be rejected completely.
        for f in ("hmm", "Hmm...", "aah", "um, uh, er", "mhm hm", "aaah! hmm?", "   "):
            self.assertTrue(stt.is_filler_only(f), f"Expected filler-only: {f!r}")
            self.assertEqual(stt.strip_fillers(f), "")

        # Leading & trailing fillers stripped cleanly, punctuation preserved.
        self.assertEqual(
            stt.strip_fillers("Hmm... aah, what is Oracle ROWNUM?"),
            "What is Oracle ROWNUM?",
        )
        self.assertEqual(
            stt.strip_fillers("Explain left join, hmm..."),
            "Explain left join",
        )
        self.assertEqual(
            stt.strip_fillers("Uh, how do you find duplicates, aah?"),
            "How do you find duplicates?",
        )
        # Real words containing filler substrings must NEVER be damaged.
        self.assertEqual(
            stt.strip_fillers("Sum server HTML ahead"),
            "Sum server HTML ahead",
        )
        self.assertFalse(stt.is_filler_only("What is sum?"))

    def test_smart_auto_endpointing_state_machine(self):
        eng = audio.LiveEngine()
        eng.smart_auto = True
        eng._channels = 1
        eng._rate = 16000
        eng._reset_buffers()
        frame = b"\x00" * 640  # 20ms at 16kHz int16 mono

        # 1. Pre-roll fills while silent; single click (80ms) must NOT trigger.
        for _ in range(15):
            eng._cb_smart_auto(frame, peak=50, prob=0.05, frame_ms=20.0)
        self.assertFalse(eng._have_speech)
        for _ in range(4):  # 80ms blip < 180ms start_ms
            eng._cb_smart_auto(frame, peak=2000, prob=0.90, frame_ms=20.0)
        self.assertFalse(eng._have_speech)
        # Silence > 120ms drops pending blip cleanly.
        for _ in range(8):
            eng._cb_smart_auto(frame, peak=50, prob=0.05, frame_ms=20.0)
        self.assertFalse(eng._have_speech)
        self.assertEqual(len(eng._pending), 0)

        # 2. Sustained start ("hmm..." ~500ms) confirms speech & keeps pre-roll.
        for _ in range(10):  # 200ms >= 180ms
            eng._cb_smart_auto(frame, peak=2000, prob=0.85, frame_ms=20.0)
        self.assertTrue(eng._have_speech)
        self.assertGreater(eng._utt_ms, 300.0)  # includes pre-roll!
        # More voiced frames up to ~500ms (short start -> grace pause applies)
        for _ in range(15):
            eng._cb_smart_auto(frame, peak=2000, prob=0.45, frame_ms=20.0)  # hysteresis >= 0.38!
        # Pause 1500ms (> 1350ms normal end, < 2200ms short grace): MUST NOT flush yet!
        for _ in range(75):
            eng._cb_smart_auto(frame, peak=50, prob=0.05, frame_ms=20.0)
        self.assertTrue(eng._have_speech, "Short 'hmm...' pause flushed too early!")

        # 3. Speaker continues with real question (>1600ms voiced total).
        for _ in range(70):  # +1400ms voiced -> total ~1900ms voiced
            eng._cb_smart_auto(frame, peak=2200, prob=0.90, frame_ms=20.0)
        # Pause 1400ms (>= 1350ms end_silence_ms): SHOULD flush cleanly!
        flushed = []
        while not eng._q.empty():
            eng._q.get_nowait()
        for _ in range(72):
            eng._cb_smart_auto(frame, peak=50, prob=0.05, frame_ms=20.0)
        self.assertFalse(eng._have_speech, "Expected flush after end-of-question pause")
        self.assertEqual(eng._q.qsize(), 1)
        utter, ch, rate, is_auto = eng._q.get_nowait()
        self.assertTrue(is_auto)
        self.assertEqual((ch, rate), (1, 16000))
        self.assertGreater(len(utter), 0)
        # Confirm trailing silence was trimmed (total audio < 4.5s).
        secs = len(utter) / (rate * 2)
        self.assertLess(secs, 4.6, f"Trailing silence not trimmed ({secs:.2f}s)")

    def test_auto_nav_background_hold_and_mouse_isolation(self):
        import ctypes
        ctrl = ctrl_mod.CONTROLLER
        orig_mode = ctrl.mode
        orig_mc = ctrl.mouse_control
        orig_hist = list(state.STATE.history)
        try:
            # 1. Start with Q1 displayed & Nav ON.
            state.STATE.clear_history()
            state.STATE.add_history("Q1", "A1")
            state.STATE.update(transcript="Q1", answer="A1", nav_index=0, nav_unread=0)
            ctrl.set_auto_nav(True)
            self.assertTrue(state.STATE.snapshot()["auto_nav"])

            # 2. Background answers Q2 and Q3 arrive -> screen MUST stay on Q1!
            state.STATE.add_history_background("Q2", "A2")
            state.STATE.add_history_background("Q3", "A3")
            snap = state.STATE.snapshot()
            self.assertEqual(snap["transcript"], "Q1")
            self.assertEqual(snap["answer"], "A1")
            self.assertEqual(snap["nav_index"], 0)
            self.assertEqual(snap["nav_unread"], 2)
            self.assertEqual(snap["nav_count"], 3)

            # 3. Step Next -> Q2 (unread=1) -> Q3 (unread=0) -> Prev -> Q2.
            self.assertTrue(ctrl.nav_next())
            self.assertEqual(state.STATE.snapshot()["transcript"], "Q2")
            self.assertEqual(state.STATE.snapshot()["nav_unread"], 1)
            self.assertTrue(ctrl.nav_next())
            self.assertEqual(state.STATE.snapshot()["transcript"], "Q3")
            self.assertEqual(state.STATE.snapshot()["nav_unread"], 0)
            self.assertTrue(ctrl.nav_prev())
            self.assertEqual(state.STATE.snapshot()["transcript"], "Q2")

            # 4. Mouse hook isolation: ONLY intercepts x/x2 when mode=='auto' AND auto_nav==True!
            m = hooks.MOUSE
            m.enabled = True
            prev_calls, next_calls = [], []
            orig_prev, orig_next = ctrl.nav_prev, ctrl.nav_next
            ctrl.nav_prev = lambda: prev_calls.append(1)
            ctrl.nav_next = lambda: next_calls.append(1)

            def make_ev(xb):
                msll = m._MSLL()
                msll.mouseData = xb << 16
                return ctypes.addressof(msll), msll

            try:
                # In LIVE mode: must NOT trigger nav_prev/nav_next!
                ctrl.mode = "live"
                ctrl.mouse_control = False
                addr, _keep = make_ev(1)
                ret_live = m._proc(0, 0x020B, addr)
                self.assertEqual(len(prev_calls), 0)
                self.assertNotEqual(ret_live, 1)

                # In AUTO mode with Nav OFF: must NOT intercept!
                ctrl.mode = "auto"
                state.STATE.update(auto_nav=False)
                addr, _keep = make_ev(1)
                ret_off = m._proc(0, 0x020B, addr)
                self.assertEqual(len(prev_calls), 0)
                self.assertNotEqual(ret_off, 1)

                # In AUTO mode with Nav ON: x -> nav_prev, x2 -> nav_next (swallowed!)
                state.STATE.update(auto_nav=True)
                addr1, _k1 = make_ev(1)
                addr2, _k2 = make_ev(2)
                self.assertEqual(m._proc(0, 0x020B, addr1), 1)
                self.assertEqual(m._proc(0, 0x020B, addr2), 1)
                import time
                time.sleep(0.05)
                self.assertEqual(len(prev_calls), 1)
                self.assertEqual(len(next_calls), 1)
            finally:
                ctrl.nav_prev = orig_prev
                ctrl.nav_next = orig_next
        finally:
            ctrl.set_auto_nav(False)
            ctrl.mode = orig_mode
            ctrl.mouse_control = orig_mc
            with state.STATE._lock:
                state.STATE.history = orig_hist
                state.STATE._save_history()

    def test_controller_compose_and_state(self):
        ctrl = ctrl_mod.CONTROLLER
        orig_topic = ctrl.topic
        ctrl.set_topic("SQL")
        prompt = ctrl.compose("what is a join", source="voice")
        self.assertIn("Topic context:", prompt)
        self.assertIn("what is a join", prompt)
        # Screen OCR parser extracts ONLY question and answer (no UI noise).
        qp, ap = ctrl._split_screen_qa(
            "QUESTION: Which SQL statement creates a table?\nANSWER:\n```sql\nCREATE TABLE t (id INT);\n```"
        )
        self.assertEqual(qp, "Which SQL statement creates a table?")
        self.assertTrue(ap.startswith("```sql"))
        # Partial streaming prefix shouldn't leak raw marker text.
        qp2, ap2 = ctrl._split_screen_qa("QUES")
        self.assertIsNone(qp2)
        self.assertEqual(ap2, "")
        # Fallback preview stays compact on giant webpage OCR dumps.
        prev = ctrl._ocr_fallback_preview("Home / X\nBookmarks\nQuestion 1\nWhich SQL statement is used to create a new table?\nAds\n" * 20)
        self.assertLessEqual(len(prev), 140)
        self.assertIn("Which SQL statement", prev)
        ctrl.set_topic(orig_topic)

    def test_online_llm_streaming_against_fake_server(self):
        class FakeSSE(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for tok in ("Hello ", "world!"):
                    chunk = json.dumps({"choices": [{"delta": {"content": tok}}]})
                    self.wfile.write(f"data: {chunk}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")

        srv = HTTPServer(("127.0.0.1", 0), FakeSSE)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            deltas = []
            orig_trust = llm.HTTP.trust_env
            llm.HTTP.trust_env = False
            try:
                ans = llm._ask_online(
                    [{"role": "user", "content": "hi"}],
                    on_delta=deltas.append,
                    provider={
                        "api_url": f"http://127.0.0.1:{port}/v1/chat/completions",
                        "api_key": "test-key",
                        "model": "fake-model",
                    },
                )
            finally:
                llm.HTTP.trust_env = orig_trust
            self.assertEqual(ans, "Hello world!")
            self.assertEqual(deltas[-1], "Hello world!")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_web_server_endpoints(self):
        srv = HTTPServer(("127.0.0.1", 0), web_server.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            html = opener.open(f"http://127.0.0.1:{port}/").read().decode("utf-8")
            self.assertIn("Voice Answer", html)
            snap = json.loads(
                opener.open(f"http://127.0.0.1:{port}/state").read().decode("utf-8")
            )
            self.assertIn("topic", snap)
            self.assertIn("stt_providers", snap)

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/mute", method="POST"
            )
            m1 = json.loads(opener.open(req).read().decode("utf-8"))
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/mute", method="POST"
            )
            m2 = json.loads(opener.open(req2).read().decode("utf-8"))
            self.assertNotEqual(m1["muted"], m2["muted"])

            # Wrong passcode must be rejected.
            req_k = urllib.request.Request(
                f"http://127.0.0.1:{port}/kill?code=wrong", method="POST"
            )
            kj = json.loads(opener.open(req_k).read().decode("utf-8"))
            self.assertFalse(kj["ok"])

            # /auto endpoint exists and returns JSON with auto_detect flag.
            req_a = urllib.request.Request(
                f"http://127.0.0.1:{port}/auto", method="POST"
            )
            aj = json.loads(opener.open(req_a).read().decode("utf-8"))
            self.assertIn("auto_detect", aj)
            self.assertTrue(aj["ok"])

            # /autonav toggle and /nav endpoints work cleanly.
            req_n = urllib.request.Request(
                f"http://127.0.0.1:{port}/autonav", method="POST"
            )
            nj = json.loads(opener.open(req_n).read().decode("utf-8"))
            self.assertIn("auto_nav", nj)
            if nj["auto_nav"]:
                opener.open(urllib.request.Request(
                    f"http://127.0.0.1:{port}/autonav", method="POST"
                ))

            # Switching STT via HTTP must stay synced in controller & state.
            if "fishaudio" in config.stt_available_providers():
                req_s = urllib.request.Request(
                    f"http://127.0.0.1:{port}/stt?name=fishaudio", method="POST"
                )
                sj = json.loads(opener.open(req_s).read().decode("utf-8"))
                self.assertEqual(sj["stt_provider"], "fishaudio")
                self.assertEqual(ctrl_mod.CONTROLLER.stt_provider, "fishaudio")
                self.assertEqual(state.STATE.snapshot()["stt_provider"], "fishaudio")
                ctrl_mod.CONTROLLER.set_stt_provider("local")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_vad_gate_loads(self):
        gate = audio.VadGate()
        self.assertTrue(gate.ok)
        prob = gate.speech_prob(b"\x00" * 2048, 1, 16000)
        self.assertIsNotNone(prob)
        self.assertGreaterEqual(prob, 0.0)
        self.assertLessEqual(prob, 1.0)

    def test_ui_smoke_and_resize(self):
        win = ui.VoiceAnswerWindow(phone_url="http://127.0.0.1:8600")
        try:
            win.root.update()
            # Ensure settings/history drawers toggle cleanly without TclError.
            win._toggle_settings()
            win.root.update()
            win._toggle_settings()
            win.root.update()
            win._toggle_history()
            win.root.update()
            win._toggle_history()
            win.root.update()
            # Ensure preset cycle resizes window cleanly.
            win.cycle_size()
            win.root.update()
            self.assertGreaterEqual(win.root.winfo_width(), ui.MIN_W)
            self.assertGreaterEqual(win.root.winfo_height(), ui.MIN_H)
            # Ensure code block rendering works cleanly.
            win._set_answer_text("Example:\n```sql\nSELECT * FROM users;\n```\nDone.")
            content = win.answer_txt.get("1.0", "end-1c")
            self.assertIn("SELECT * FROM users;", content)
            # Clean up any persisted window_state from test run.
            if Path(ui._STATE_FILE).exists():
                Path(ui._STATE_FILE).unlink()
            # Ensure capture exclusion API reports available on Windows.
            self.assertTrue(capture_guard.DXVA_AVAILABLE)
        finally:
            win.root.destroy()


if __name__ == "__main__":
    unittest.main(verbosity=2)
