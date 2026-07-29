# Voice Answer — Timing & Regression Report

**Date:** 2026-07-29 · **Build:** commit `92557be` · **Machine:** Windows 11,
RTX 3050 Laptop (not used for inference), 16 logical CPUs, Whisper on CPU (int8)
· **Engines:** DeepSeek v4-flash (online), llama3.2:3b (offline)

Every figure is a warmed measurement of the identical input, driven through the
app's real `ask_llm` / `Transcriber` / `VadGate` code — not a synthetic
benchmark. "Previous" is this session's earlier baseline.

---

## At a glance

| | Result | vs previous |
|---|---|---|
| **Regression suite** | 146 / 146 passed in 36.4s | +32 tests (was 114), still green |
| **Online answer (TTFT)** | 1.83s | ▼ 9% faster (was 2.02s) |
| **Offline answer (TTFT)** | 2.59s | ▼ 10% faster (was 2.88s) |
| **Speech → text** | 0.81s / utterance | ≈ unchanged (by design) |
| **VAD overhead** | 0.35 ms / frame | new — negligible |

---

## Speech-to-text conversion — Whisper `base` (CPU)

| Metric | Previous | Now | Change |
|---|---:|---:|:--|
| Decode · beam 1 (on 5.2s of real speech) | 0.79s | 0.81s | ≈ flat |
| Decode · beam 2 (current default) | 0.85s | 0.86s | ≈ flat |

**Expected.** We deliberately kept the `base` model — `small.en` measured **2.4×
slower** on this CPU and hallucinated on silence. STT time is unchanged by
design, and is now verified on **genuine 5.2s speech** (transcribed correctly),
not just a synthetic clip.

---

## LLM answer — online (DeepSeek v4-flash)

| Metric | Previous | Now | Change |
|---|---:|---:|:--|
| Time to first token (felt latency) | 2.02s | 1.83s | ▼ 9% |
| Total answer time (same "what is grep?") | 2.30s | 2.11s | ▼ 8% |

## LLM answer — offline (Ollama · llama3.2:3b)

| Metric | Previous | Now | Change |
|---|---:|---:|:--|
| Time to first token | 2.88s | 2.59s | ▼ 10% |
| Total answer time (same "what is grep?") | 4.10s | 3.68s | ▼ 10% |

**Likely cause.** The shared keep-alive HTTP session added this cycle skips the
TCP+TLS handshake on every request after the first, and the offline model stays
warm in RAM. Both engines got a little quicker with no downside.

---

## New this cycle — Silero VAD

| Metric | Now |
|---|---:|
| VAD overhead per audio frame (runs on the audio thread) | 0.35 ms |

At **0.35 ms/frame** against a ~21 ms frame budget, neural voice-activity
detection is essentially free — cleaner utterance boundaries at no latency cost.

---

## Answer modes (context)

Measured on the broad question *"How is memory managed in Python?"*:

| Mode | Total | Answer length |
|---|---:|---:|
| Crisp Interview (1–2 sentences) | 2.6s | ~150 chars |
| Normal Interview (direct + points) | 3.5s | ~630 chars |
| General (full explanation) | 6.1s | ~1200 chars |

Brevity is the lever, and it's a big one: Crisp answers in **~2.6s vs 6.1s** for
General.

---

## How to read this

- **TTFT is the honest comparator.** Total time depends on how many tokens the
  model chooses to write (55 vs 72 completion tokens between runs), which varies
  per run; time-to-first-token isolates the latency we actually control.
- **Server-side floor.** DeepSeek's ~1.8–3.3s "thinking" before the first token
  is outside our control (it's a reasoning model); the app's own overhead is
  minimal.
- **No regressions.** Every metric is flat or better, and the test suite grew
  from 114 to 146 checks while staying green.

*A styled HTML version of this report is at [`docs/timing_report.html`](docs/timing_report.html).*
