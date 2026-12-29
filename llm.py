"""LLM clients: local Ollama streaming, OpenAI-compatible SSE streaming,
and multi-provider race mode with stall watchdog & hot-standby failover."""

import json
import re
import threading
import time

import requests
import urllib3

import config
from config import log

HTTP = requests.Session()


def to_english_letters(text):
    """'stt_always_english': convert a transcript that came back in a non-Latin
    script (Hinglish speech often transcribes to Devanagari even when the
    language is forced to English - the cloud engines use the hint loosely)
    into natural English, so the screen and the LLM always see English text.

    Pure-ASCII transcripts are returned untouched (no API call). The conversion
    is one small non-streamed online request; any failure keeps the original
    text, so this can never break the flow."""
    if not config.STT_ALWAYS_ENGLISH or not text:
        return text
    if len(text) > 1500:                    # don't pay to convert a wall of text
        return text
    if not re.search(r"[^\x00-\x7F]", text):
        return text                          # already plain ASCII English
    if not config.ONLINE_API_KEY:
        return text
    try:
        resp = HTTP.post(
            config.ONLINE_API_URL,
            json={"model": config.ONLINE_MODEL, "stream": False,
                  "temperature": 0.2, "max_tokens": 400,
                  "messages": [
                      {"role": "system", "content":
                       "You convert speech-recognition transcripts to clean "
                       "English. The text may be Hinglish/Hindi or another "
                       "language written in a non-Latin script. Output the "
                       "same question or intent in natural English. Reply "
                       "with ONLY the converted text - no quotes, no "
                       "preamble, no explanations."},
                      {"role": "user", "content": text}]},
            headers={"Authorization": f"Bearer {config.ONLINE_API_KEY}",
                     "Content-Type": "application/json"},
            timeout=(10, 25))
        if resp.status_code >= 400:
            raise requests.RequestException(f"HTTP {resp.status_code}")
        out = (resp.json()["choices"][0]["message"]["content"] or "").strip()
        if not out:
            raise requests.RequestException("empty conversion")
        log.info("transcript -> English (%d chars)", len(out))
        return out
    except Exception as e:  # noqa: BLE001 - keep the original on any failure
        log.info("transcript English conversion skipped: %s", e)
        return text


def ask_llm(text, style="", engine="offline", history=None, on_delta=None,
            usage=None, max_tokens=None, race=None):
    """Ask the LLM. Streams: on_delta(partial_text) is called as tokens
    arrive so the UI can show the answer while it's being generated.
    `history` is a list of (question, answer) pairs for follow-up context.
    If `usage` is a dict, it is filled with token counts when available.
    `max_tokens` overrides the global answer-length cap (used by per-mode
    caps, e.g. a short cap for Crisp Interview); None = the global cap.
    `race` (a list of provider names) sends the question to all of them at once
    and streams the fastest to answer - online engine only."""
    system = config.SYSTEM_PROMPT + ((" " + style) if style else "")
    messages = [{"role": "system", "content": system}]
    for q, a in (history or []):
        messages.append({"role": "user", "content": q})
        messages.append({"role": "assistant", "content": a})
    messages.append({"role": "user", "content": text})
    cap = config.MAX_ANSWER_TOKENS if max_tokens is None else max(0, int(max_tokens))
    if config.LOG_REQUESTS:
        # Audit: log exactly what leaves the machine. The API key lives in the
        # HTTP header (added later) and is never part of this, so it's safe.
        endpoint = config.ONLINE_API_URL if engine == "online" else config.OLLAMA_URL
        model = config.ONLINE_MODEL if engine == "online" else config.OLLAMA_MODEL
        try:
            log.info("[request] POST %s model=%s temp=%s max_tokens=%s\n"
                     "messages=%s", endpoint, model, config.LLM_TEMPERATURE,
                     cap or "unlimited",
                     json.dumps(messages, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
    if engine == "online":
        if race:
            return _race_online(messages, on_delta, usage, cap, race)
        return _ask_online(messages, on_delta, usage, cap)
    return _ask_ollama(messages, on_delta, usage, cap)


def _ask_ollama(messages, on_delta=None, usage=None, cap=None):
    """Offline path: stream a chat completion from a local Ollama server,
    calling on_delta with the growing text and filling `usage` with token
    counts from the final 'done' chunk. `cap` limits answer length (tokens)."""
    if cap is None:
        cap = config.MAX_ANSWER_TOKENS
    payload = {"model": config.OLLAMA_MODEL, "stream": True, "messages": messages,
               "keep_alive": config.OLLAMA_KEEP_ALIVE,
               "options": {"temperature": config.LLM_TEMPERATURE}}
    if cap > 0:
        payload["options"]["num_predict"] = cap
    resp = HTTP.post(config.OLLAMA_URL, json=payload, timeout=300, stream=True)
    resp.raise_for_status()
    parts = []
    for line in resp.iter_lines():
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        piece = data.get("message", {}).get("content", "")
        if piece:
            parts.append(piece)
            if on_delta:
                on_delta("".join(parts))
        if data.get("done"):
            if usage is not None:
                p = data.get("prompt_eval_count") or 0
                c = data.get("eval_count") or 0
                if p or c:
                    usage.update(prompt=p, completion=c, total=p + c)
            break
    return "".join(parts).strip()


def _stall_message(model):
    """Friendly text when an online provider goes silent (no data for
    config.LLM_STALL_SECS): the API is queued or congested, not the app."""
    log.warning("online stall detected: %s (no data for %ss)",
                model, int(config.LLM_STALL_SECS))
    return (f"The online model '{model}' stopped responding "
            f"(no data for {int(config.LLM_STALL_SECS)}s) - the API may be "
            "congested. Press Re-ask to try again, or use the Offline "
            "engine.")


def _ask_online(messages, on_delta=None, usage=None, cap=None, provider=None,
                should_stop=None, on_open=None):
    """Online path: stream a chat completion from an OpenAI-compatible API
    (DeepSeek/Kimi/Gemini/...). Parses SSE 'data:' chunks for tokens and the
    usage record; returns an error string (not an exception) on HTTP errors so
    the message shows in the UI. Falls back to a non-streamed body if needed.
    `cap` limits answer length (tokens).

    `provider` (a dict with api_url/api_key/model/temperature) overrides the
    active globals - used by race mode to hit a specific provider. `should_stop`
    is an optional callable checked while streaming; when it returns True the
    request is abandoned (the other racer already won), saving tokens."""
    if cap is None:
        cap = config.MAX_ANSWER_TOKENS
    # Endpoint/key/model/temp come from an explicit provider (race mode) or the
    # active globals (normal single-provider path).
    if provider is not None:
        url = provider.get("api_url", "")
        key = provider.get("api_key", "")
        model = provider.get("model", "")
        t = provider.get("temperature")
        temp = float(t) if isinstance(t, (int, float)) else config.LLM_TEMPERATURE
    else:
        url, key, model = config.ONLINE_API_URL, config.ONLINE_API_KEY, config.ONLINE_MODEL
        temp = (config.LLM_TEMPERATURE if config.ONLINE_TEMPERATURE is None
                else config.ONLINE_TEMPERATURE)
    if not key:
        return ("No online API key set. Add your key to config.json "
                "(\"online_api_key\") and restart.")
    headers = {"Authorization": f"Bearer {key}",
               "Content-Type": "application/json"}
    payload = {"model": model, "stream": True, "messages": messages,
               "temperature": temp,
               "stream_options": {"include_usage": True}}
    if cap > 0:
        payload["max_tokens"] = cap
    # Stall watchdog: the read timeout is the time we wait for ANY data, so a
    # provider that stops sending (or never starts) is abandoned after
    # config.LLM_STALL_SECS instead of hanging the app for minutes. A provider that
    # trickles tokens keeps the read alive; config.LLM_TOTAL_SECS caps even that.
    try:
        resp = HTTP.post(url, json=payload, headers=headers,
                         timeout=(config.LLM_CONNECT_SECS, config.LLM_STALL_SECS),
                         stream=True)
    except requests.exceptions.RequestException as e:
        log.error("online API unreachable (%s): %s", model, e)
        return _stall_message(model)
    if resp.status_code >= 400:
        # Surface the API's real explanation (bad model, bad key, etc.)
        body = resp.text[:500]
        log.error("online API %s: %s", resp.status_code, body)
        return (f"Online API error {resp.status_code} "
                f"(model='{model}'): {body[:300]}")
    if on_open is not None:
        on_open(resp)          # race mode: register to force-abort later
    parts = []
    raw_lines = []       # kept in case the endpoint ignores stream=True
    reasoning_seen = False   # reasoning models stream 'reasoning_content' first
    finish = None            # 'stop' = done, 'length' = hit the token cap
    t_start = time.monotonic()
    stalled = False
    try:
        for line in resp.iter_lines():
            if should_stop is not None and should_stop():
                return ""    # another racer won -> abandon this stream
            if time.monotonic() - t_start > config.LLM_TOTAL_SECS:
                stalled = True   # alive but far too slow - keep any partial
                break
            if not line:
                continue
            s = (line.decode("utf-8", "replace")
                 if isinstance(line, bytes) else line)
            if not s.startswith("data:"):
                raw_lines.append(s)
                continue
            chunk = s[5:].strip()
            if chunk == "[DONE]":
                break
            try:
                obj = json.loads(chunk)
            except ValueError:
                continue
            if usage is not None and obj.get("usage"):
                u = obj["usage"]
                usage.update(prompt=u.get("prompt_tokens"),
                             completion=u.get("completion_tokens"),
                             total=u.get("total_tokens"))
            choices = obj.get("choices") or []
            if choices:
                ch0 = choices[0]
                delta = ch0.get("delta", {}) or {}
                # Reasoning models (e.g. deepseek-v4) emit the chain-of-thought
                # in 'reasoning_content' before any real answer. We don't show
                # that, but note it so we can explain an empty answer below.
                if delta.get("reasoning_content"):
                    reasoning_seen = True
                if ch0.get("finish_reason"):
                    finish = ch0["finish_reason"]
                piece = delta.get("content") or ""
                if piece:
                    parts.append(piece)
                    if on_delta:
                        on_delta("".join(parts))
    except (requests.exceptions.RequestException,
            urllib3.exceptions.ReadTimeoutError,
            urllib3.exceptions.ProtocolError) as e:
        # The provider went silent past config.LLM_STALL_SECS, or the connection
        # died mid-stream. Recover with a clear message (not a frozen UI);
        # any answer text already shown stays, and the caller can re-ask.
        log.error("online stream aborted (%s): %s", model, e)
        stalled = True
    finally:
        try:
            resp.close()   # release the connection (esp. an abandoned racer)
        except Exception:  # noqa: BLE001
            pass
    if parts and not stalled:
        return "".join(parts).strip()
    if parts and stalled:
        return "".join(parts).strip() + "\n\n[Answer cut off - the API " \
               "stopped responding. Press Re-ask to retry.]"
    if stalled:
        return _stall_message(model)
    # No answer text arrived. Explain *why* instead of dumping raw bytes.
    if finish == "length" or reasoning_seen:
        # The token cap was used up before the model produced an answer -
        # typically a reasoning model that spent the whole budget thinking.
        log.warning("online: no answer content (finish=%s reasoning=%s) - "
                    "token cap likely too low", finish, reasoning_seen)
        return ("The model ran out of answer length while thinking and never "
                "reached an answer. Try a longer mode (Normal Interview / "
                "Study), or ask more specifically.")
    try:  # non-streaming fallback: whole body was one JSON object
        data = json.loads("".join(raw_lines))
        return data["choices"][0]["message"]["content"].strip()
    except Exception:  # noqa: BLE001
        return f"Unexpected API response: {''.join(raw_lines)[:300]}"


def _race_online(messages, on_delta=None, usage=None, cap=None,
                 provider_names=None):
    """Send the same question to several online providers at once and stream the
    FIRST one that starts producing an answer. Whoever emits the first answer
    token becomes the provisional winner and streams to the UI immediately.

    Hot-standby failover: the losers are NOT cancelled on the first token.
    They keep streaming until the winner is *confirmed* - it either completes
    or streams cleanly for config.RACE_CONFIRM_SECS. If the provisional winner
    stalls or dies before confirmation it is demoted, and a standby (a loser
    that already produced a full clean answer, or one still streaming) takes
    over. A winner that stalls AFTER confirmation keeps its partial answer
    with a cut-off note.

    Once a final answer exists the remaining threads are force-aborted (their
    sockets closed), so a stalled loser can never delay the result - the race
    returns as soon as a winner is decided, not when the slowest provider
    dies. Concurrency-safe display: a single lock decides the winner
    atomically, so even if two providers respond at the exact same instant
    only ONE ever writes to the UI."""
    provs = [(n, config.ONLINE_PROVIDERS[n]) for n in (provider_names or [])
             if n in config.ONLINE_PROVIDERS]
    if len(provs) == 0:                    # nothing named -> active provider
        return _ask_online(messages, on_delta, usage, cap)
    if len(provs) == 1:                    # only one -> just use it, no race
        return _ask_online(messages, on_delta, usage, cap,
                           provider=provs[0][1])

    lock = threading.Lock()
    winner = {"name": None, "t": 0.0, "confirmed": False}
    result = {"answer": None}              # the winner's final text
    errors = []                            # error/stall replies from losers
    standbys = []                          # full clean answers from losers
    resps = {}                             # name -> open response, to abort

    def claim(name):
        """Become the provisional winner on the first answer token. Returns
        True only for the provider that currently holds the race."""
        with lock:
            if winner["name"] is None:
                winner["name"] = name
                winner["t"] = time.monotonic()
                winner["confirmed"] = False
                log.info("race winner: %s", name)
            return winner["name"] == name

    def is_stall(ans):
        return ans is not None and config.STALL_MARK in ans

    def abort_losers(keep=None):
        """Close every loser's open response so a thread blocked waiting for
        data (a stalled provider) returns immediately instead of running out
        its read timeout. Callers must hold `lock`."""
        for n, r in list(resps.items()):
            if n != keep and r is not None:
                try:
                    r.close()
                except Exception:  # noqa: BLE001
                    pass

    def finalize(name, ans, u):
        result["answer"] = ans
        if usage is not None:
            usage.update(u)
            usage["provider"] = name   # record who won the race
        abort_losers(keep=name)

    def demote(name):
        """Release the race after a provisional winner stalled. A standby
        with a full clean answer is promoted; otherwise the next provider to
        emit a token claims the race (the losers are still streaming)."""
        log.info("race failover: %s stalled before confirmation", name)
        winner["name"] = None
        if standbys:
            n2, ans2, u2 = standbys.pop(0)
            winner["name"] = n2
            winner["confirmed"] = True
            if on_delta:
                try:
                    on_delta(ans2)
                except Exception:  # noqa: BLE001
                    pass
            finalize(n2, ans2, u2)

    def run(name, prov):
        won = {"v": False}

        def od(partial):
            # First answer token claims the race; only the current winner
            # reaches the UI (a demoted winner's later tokens are ignored).
            if claim(name):
                won["v"] = True
                if on_delta:
                    on_delta(partial)

        def should_stop():
            # Losers stop only once the winner is confirmed (completed or
            # past the grace window). Until then they stay warm so a winner
            # that dies instantly is replaceable.
            with lock:
                w = winner["name"]
                if w is None or w == name:
                    return False
                if winner["confirmed"]:
                    return True
                return time.monotonic() - winner["t"] > config.RACE_CONFIRM_SECS

        def on_open(r):
            with lock:
                resps[name] = r

        u = {}
        try:
            ans = _ask_online(messages, od, u, cap, provider=prov,
                              should_stop=should_stop, on_open=on_open)
        except Exception as e:  # noqa: BLE001
            ans = None
            err = f"{name}: {e}"
        else:
            err = None
        with lock:
            if winner["name"] == name:
                if not winner["confirmed"]:
                    if won["v"] and ans and not is_stall(ans):
                        # Healthy completion inside the grace window.
                        winner["confirmed"] = True
                        if result["answer"] is None:
                            finalize(name, ans, u)
                    else:
                        # Died/stalled/empty before confirmation: demote so a
                        # standby or still-streaming provider can take over.
                        demote(name)
                        if err is None and ans:
                            errors.append(f"{name}: {ans[:120]}")
                elif result["answer"] is None:
                    if ans and not is_stall(ans):
                        finalize(name, ans, u)   # healthy finish after grace
                    else:
                        errors.append(err or f"{name}: {config.STALL_MARK}")
            elif err is not None:
                errors.append(err)
            elif ans is not None and not is_stall(ans):
                if ans.strip():
                    standbys.append((name, ans, u))
                else:
                    errors.append(f"{name}: empty")

    threads = [threading.Thread(target=run, args=(n, p), daemon=True)
               for n, p in provs]
    for t in threads:
        t.start()
    # Wait until a final answer exists or every provider has finished (each
    # thread is bounded by its own stall watchdog, so this always ends).
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        with lock:
            if result["answer"] is not None:
                break
        if not any(t.is_alive() for t in threads):
            break
        time.sleep(0.2)
    with lock:
        abort_losers()                       # nothing may linger past here
    for t in threads:
        t.join(timeout=2)

    if result["answer"] is not None:
        return result["answer"]
    # Nobody produced a final answer. If a winner streamed part of an answer
    # and died after confirmation, say so; otherwise surface the errors.
    if winner["name"] is not None and winner["confirmed"]:
        return ("The answer was cut off (the provider stopped responding "
                "after starting). Press Re-ask to try again.")
    if errors:
        return "All models failed - " + " | ".join(errors[:2])
    return "No answer from any model."

def warm_up_llm():
    """Preload the Ollama model (with keep_alive) so the first answer
    doesn't pay the model-load stall after startup or idle."""
    try:
        requests.post(config.OLLAMA_URL,
                      json={"model": config.OLLAMA_MODEL, "messages": [],
                            "keep_alive": config.OLLAMA_KEEP_ALIVE},
                      timeout=180)
        log.info("ollama warmed: %s (keep_alive=%s)", config.OLLAMA_MODEL,
                 config.OLLAMA_KEEP_ALIVE)
    except Exception:  # noqa: BLE001
        log.info("ollama warm-up skipped (not reachable)")


def check_connections():
    """Test both engines and return a short human-readable report:
    OFFLINE = is Ollama up and is the model pulled; ONLINE = is the API
    endpoint reachable and the key accepted."""
    lines = []

    # --- Offline: Ollama ---
    tags_url = config.OLLAMA_URL.replace("/api/chat", "/api/tags")
    try:
        r = requests.get(tags_url, timeout=5)
        if r.status_code == 200:
            names = [m.get("name", "") for m in r.json().get("models", [])]
            base = config.OLLAMA_MODEL.split(":")[0]
            ready = any(n == config.OLLAMA_MODEL or n.split(":")[0] == base
                        for n in names)
            if ready:
                lines.append(f"OFFLINE: OK - Ollama up, model "
                             f"'{config.OLLAMA_MODEL}' ready.")
            else:
                lines.append(f"OFFLINE: Ollama is up, but model "
                             f"'{config.OLLAMA_MODEL}' is not pulled. Run:  "
                             f"ollama pull {config.OLLAMA_MODEL}")
        else:
            lines.append(f"OFFLINE: Ollama returned HTTP {r.status_code}.")
    except Exception as e:  # noqa: BLE001
        lines.append(f"OFFLINE: Ollama not reachable - is it running? ({e})")

    # --- Online: API key + endpoint ---
    if not config.ONLINE_API_KEY:
        lines.append("ONLINE: no API key set in config.json "
                     "(\"online_api_key\").")
    else:
        models_url = config.ONLINE_API_URL.replace("/chat/completions", "/models")
        try:
            r = requests.get(models_url,
                             headers={"Authorization": "Bearer "
                                      + config.ONLINE_API_KEY}, timeout=10)
            if r.status_code == 200:
                lines.append(f"ONLINE: OK - endpoint reachable, key accepted "
                             f"(model '{config.ONLINE_MODEL}').")
            elif r.status_code in (401, 403):
                lines.append(f"ONLINE: key rejected (HTTP {r.status_code}). "
                             f"Check online_api_key.")
            else:
                lines.append(f"ONLINE: reachable but HTTP {r.status_code} "
                             f"on /models.")
        except Exception as e:  # noqa: BLE001
            lines.append(f"ONLINE: endpoint not reachable ({e}).")

    result = "\n".join(lines)
    log.info("connection check:\n%s", result)
    return result

