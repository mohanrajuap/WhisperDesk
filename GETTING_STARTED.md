# Getting Started — Voice Answer

Voice Answer listens to your computer's audio (or typed text), transcribes it
locally, asks an AI model, and shows the answer on your PC and phone. It runs on
**Windows**, and can work **fully offline** (local model) or **online** (a cloud
API key).

This guide takes you from nothing to a working app in a few minutes.

---

## 1. Install Python

1. Download Python 3.10 or newer from <https://www.python.org/downloads/>.
2. Run the installer and **check "Add Python to PATH"** on the first screen.
3. Verify: open a terminal (PowerShell) and run
   ```
   python --version
   ```
   You should see `Python 3.1x.x`.

## 2. Get the app

- **With Git:**
  ```
  git clone https://github.com/mohanrajuap/Prep-helper.git
  cd Prep-helper
  ```
- **Or download the ZIP** from the GitHub page ("Code" → "Download ZIP") and
  extract it. Open a terminal in that folder.

## 3. Install the Python packages

In the app folder, run the installer — it asks whether you want a **CPU** or
**GPU (NVIDIA)** setup and installs everything accordingly:
```
python install.py
```
- **CPU** works on any machine.
- **GPU** is much faster but needs an NVIDIA card with a recent driver. If the
  GPU can't be used, the app automatically falls back to CPU.

Then confirm everything installed correctly:
```
python verify_install.py
```
It checks the dependencies, the speech-to-text model (CPU and GPU), the audio
device, and the voice detector, printing `PASS` / `WARN` / `FAIL` for each.
`WARN` just means an optional feature is off; `FAIL` means re-run `install.py`.

> Prefer to do it manually? `pip install -r requirements.txt` installs the core
> packages (add `nvidia-cublas-cu12 nvidia-cudnn-cu12 nvidia-cuda-runtime-cu12`
> for GPU). The `install.py` route is recommended - it handles the GPU packages
> and the Python-3.13 OCR quirk for you.

## 4. Choose how the AI answers

Pick **one** (you can switch later in the app):

### Option A — Offline (private, no internet, free)
1. Install **Ollama** from <https://ollama.com/download>.
2. Pull a small model:
   ```
   ollama pull llama3.2:3b
   ```
   Ollama then runs in the background automatically.

### Option B — Online (faster/smarter, needs internet + an API key)
1. Get an API key from a provider (e.g. DeepSeek, OpenAI, Google Gemini, xAI
   Grok — any OpenAI-compatible API works).
2. You'll paste it into `config.json` after the first run (step 5).

## 5. First run (creates your settings file)

Start the app once:
```
python voice_answer_bg.pyw
```
A small **Voice Answer** window appears on your PC, and a `config.json` file is
created next to the app. Everything is configured there.

- **If you chose Online**, open `config.json`, set your engine and key:
  ```json
  "engine": "online",
  "online_api_url": "https://api.deepseek.com/v1/chat/completions",
  "online_api_key": "YOUR-KEY-HERE",
  "online_model": "deepseek-v4-flash",
  ```
  (For OpenAI/Gemini/Grok, change the URL and model to that provider's.)
  Save and restart the app (use the **Restart** button).

> Your `config.json` stays on your machine only — it is never uploaded.

## 6. Make it easy to launch (optional)

Double-click **`make_shortcut.vbs`** once to put a **"Voice Answer"** icon on
your Desktop. From then on, just double-click that icon to start the app — no
terminal needed. (You can also double-click `Start Voice Answer.bat`.)

---

## Using it

### The PC window
Wait for the button to turn green ("Start Recording"). You'll see dropdowns for
**Topic**, **Mode**, **Engine**, and buttons for recording, keyboard, live mode,
**Check connections**, **Restart**, and **Mute**.

### See answers on your phone
1. On startup the app writes **`PHONE_URL.txt`** with an address like
   `http://192.168.0.103:8600`.
2. On your phone's browser (**same Wi-Fi** as the PC), open that exact address.
3. Leave the page open — the transcript and answer appear there automatically.

> The address can change when your PC reconnects to Wi-Fi. Always use the one in
> `PHONE_URL.txt`.

### Three ways to ask

- **Voice** — captures your computer's sound (a meeting, a video). Hold
  **Right Ctrl** ~1s to start, release to send. (Or click **Start Recording**.)
- **Text** — hold **Caps Lock** ~1s (or click **Start Keyboard**), type your
  question, press **Enter twice** to send. **Esc** cancels.
- **Live** — click **Start Live**; it listens continuously and answers each
  spoken question automatically. Click **Stop Live** to end.

### Topic, Mode, Engine
- **Topic** adds context (e.g. Python, SQL, Git) so answers stay on-domain.
- **Mode** controls answer style: General / Interview (short) / Study (detailed).
- **Engine** switches Offline (local) vs Online (cloud).

### Mute (optional)
- **Mute** button stops audio going to the model. In live mode, muting also
  sends the question you just captured.
- **Mouse mute:** tick "Mouse mute" to control mute/unmute with mouse side
  buttons (`x` = mute, `x2` = unmute by default). Run `python map_mouse.py` to
  assign your own buttons.

### Check your setup
Click **Check connections** anytime — it tells you if Ollama is running and the
model is pulled (offline), and if your API endpoint/key work (online). It costs
no tokens.

---

## Troubleshooting

**Phone says "can't be reached" / times out**
- Use the exact address in `PHONE_URL.txt` (the IP changes sometimes).
- Phone and PC must be on the **same Wi-Fi** (not cellular/guest network).
- If it still times out, allow **inbound port 8600** for Python in Windows
  Firewall (Private networks).

**"Captured audio was silent" / nothing transcribed**
- Make sure sound is actually **playing** when you record.
- Set the device you're listening through as the **Default output** in Windows
  Sound settings. **Bluetooth** outputs often can't be captured — use a wired /
  built-in speaker device as default, or a virtual audio cable.

**"Live mode could not start" / audio errors**
- Usually a transient device glitch after switching outputs or sleep/wake — the
  app retries automatically; if it persists, click **Restart** and make sure
  sound is playing on your default output.

**"Could not reach Ollama"**
- Make sure Ollama is installed and running, and the model is pulled
  (`ollama list`). Use **Check connections** to confirm.

**Online API error / key rejected**
- Re-check `online_api_key`, `online_api_url`, and `online_model` in
  `config.json`. **Check connections** will say if the key is accepted.

**Antivirus flags the app**
- The global keyboard hook (for Text mode) can look like a keylogger to
  antivirus. It's a false positive — add the app's folder as an exception, or
  just run it from a terminal.

**Typing in Text mode leaks into other apps**
- Run the app **as administrator** (global keystroke blocking needs elevation).

---

## Everything runs on your machine
Speech is always transcribed locally. In **Offline** engine mode, nothing leaves
your PC at all. In **Online** mode, only the question text is sent to the API you
configured. The phone page is served directly from your PC over your local Wi-Fi.
