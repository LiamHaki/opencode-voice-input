# OpenCode Voice Input Plugin

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![OpenCode Plugin Contract](https://img.shields.io/badge/OpenCode_Contract-1.23-18181b.svg)](opencode-plugin/plugin.toml)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows-0078D6.svg)](#prerequisites)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)

A lightweight, real-time **voice dictation GUI plugin for OpenCode Desktop** on Windows. It adds a compact `28×28` rounded-square microphone button right next to OpenCode's Send button, streams speech live into the composer via **Deepgram Nova-3 WebSocket**, and optionally polishes punctuation and technical terminology with **Groq LLM** (`openai/gpt-oss-20b`).

> **Zero bloat inside OpenCode:** Only ~33 KB of plugin files (`plugin.toml`, `package.json`, `init.js`) are installed into `%USERPROFILE%\.config\opencode\plugins\voice-input\`. The Python environment lives in this repository folder.

---

## Features

- **Native OpenCode Desktop UI:** Single compact `28×28` rounded-square button right-aligned in the composer toolbar (`composer.toolbar`) that turns bright red (`#ef4444`) while recording and displays a spinner while finalizing.
- **True Real-Time Streaming (Deepgram Nova-3):** Sends `20ms` PCM16 audio frames over WebSocket with `TCP_NODELAY`, `smart_format`, `punctuate`, `endpointing=200`, and instant `from_finalize` exit.
- **Code-Switching & Keyterms:** Defaults to `language=multi` (multilingual code-switching such as Vietnamese + English IT terms) with customizable keyterms (`OpenCode`, `Git`, `commit`, `React`, `TypeScript`, `Python`, etc.).
- **Persistent Warm Daemon:** Keeps Python audio and networking libraries loaded in RAM for near-instant recording start (~10–26 ms `start → ready`), with automatic capped respawn on unexpected exit and zero-await RAM-cached API keys.
- **Clean Windows Audio Pipeline:** Prefers **Windows WASAPI** at native `48kHz`, decimates cleanly `3:1` to `16kHz`, removes DC offset, and applies smooth streaming AGC (`StreamingAudioProcessor`) for quiet microphones without boosting silence or clipping.
- **Optional Groq LLM Polish & Whisper Fallback:** Automatically cleans punctuation, diacritics, filler words, and IT terminology using Groq's free `openai/gpt-oss-20b` (`reasoning_effort: "low"`), preserving the speaker's original voice and pronouns. Falls back to `whisper-large-v3` if you switch providers.
- **Native Settings Page:** Configure engine, API keys (stored via OS keyring `Secrets` or `.env`), language, keyterms, and AI polish directly inside **OpenCode Desktop → Settings → Nhập giọng nói**.
- **Privacy-First:** Audio is processed purely in memory and never written to disk. `daemon.log` records only event names, request IDs, character lengths, and timestamps—never API keys or spoken text.
- **Standalone Floating Pill (Bonus):** Includes `run.bat` for system-wide voice dictation into any Windows app (terminals, editors, browsers) via clipboard + `SendInput`.

---

## Architecture

```mermaid
flowchart LR
    OC["OpenCode Desktop UI\n(opencode-plugin/init.js)"] <-->|"JSON lines (stdin/stdout)"| DM["Persistent Warm Daemon\n(stream_worker.py --daemon)"]
    MIC["Windows WASAPI Mic\n(48kHz -> 16kHz + AGC)"] -->|"20ms PCM16 frames"| DM
    DM <-->|"WebSocket (TCP_NODELAY)"| DG["Deepgram Nova-3\nRealtime Streaming"]
    DM <-->|"Optional HTTPS Keep-Alive"| GQ["Groq API\n(gpt-oss-20b / Whisper)"]
```

---

## Prerequisites

- **Windows 10 / 11** with a working microphone.
- **OpenCode Desktop** supporting GUI plugin contract `1.23` (tested on `2.6.7`).
- **Python 3.11+** (or [`uv`](https://docs.astral.sh/uv/) for faster setup).
- **Deepgram API key** — sign up at [console.deepgram.com](https://console.deepgram.com) (new accounts typically receive free introductory credit).
- *(Optional)* **Groq API key** — free key without a credit card at [console.groq.com/keys](https://console.groq.com/keys) for AI text polishing and Whisper fallback.

---

## Quick Start

1. **Clone this repository:**
   ```powershell
   git clone https://github.com/LiamHaki/opencode-voice-input.git
   cd opencode-voice-input
   ```

2. **Run the one-click setup script:**
   ```bat
   setup.bat
   ```
   This will:
   - Create `.venv` (using `uv` if installed, otherwise `python -m venv`).
   - Install dependencies from `requirements.txt`.
   - Copy `.env.example` to `.env` (if missing).
   - Render and install `plugin.toml`, `package.json`, and `init.js` into `%USERPROFILE%\.config\opencode\plugins\voice-input\` pointing to your local clone directory.

3. **Add your API key(s):**
   - Edit `.env` in the repo root:
     ```env
     DEEPGRAM_API_KEY=your_deepgram_api_key_here
     GROQ_API_KEY=gsk_your_api_key_here
     ```
   - *(Alternatively, leave `.env` blank and enter keys inside OpenCode's **Settings** page—stored in Windows Credential Manager via OpenCode `Secrets`.)*

4. **Enable in OpenCode Desktop:**
   - Restart OpenCode Desktop (or run **Reload configuration** from the command palette).
   - Open **Settings → Extensions → Plugins**, find **Voice Input (Groq Whisper)**, and approve the requested capabilities (`process`, `network`, `secrets`).

---

## Usage & Shortcuts

| Action | Trigger |
| :--- | :--- |
| **Start / Stop dictation** | Click the `28×28` mic button next to Send, or press **`Ctrl + Alt + Space`** |
| **Cancel current recording** | Click again while opening, or press **`Esc`** |
| **Polish current composer draft** | Command Palette → **`AI chỉnh lại câu chữ trong ô nhập`** |

**Button states:**
- **Neutral square (`outline-audio`):** Ready to dictate.
- **Solid red square (`#ef4444` with white `stop` icon):** Recording live—text streams into the composer as you speak.
- **Spinner:** Finalizing Deepgram stream and (if enabled) running Groq LLM polish.

---

## Configuration Reference

All settings are adjustable inside **OpenCode Desktop → Settings → Nhập giọng nói** (or via `.env` / `config.json` for standalone mode):

| Setting | Default | Description |
| :--- | :--- | :--- |
| `stt_provider` | `deepgram` | `deepgram` (Nova-3 WebSocket) or `groq` (Whisper HTTP fallback). |
| `deepgram_model` | `nova-3` | Deepgram streaming model. |
| `language` | `multi` | `multi` (code-switching, e.g., Vietnamese + English), `vi`, or `en`. |
| `keyterms` | IT keyword list | Comma-separated technical terms boosted by Deepgram Nova-3 and referenced by Groq polish. |
| `polish_enabled` | `true` | Runs Groq LLM cleanup after stopping (requires `GROQ_API_KEY`). |
| `polish_model` | `openai/gpt-oss-20b` | `openai/gpt-oss-20b` (fastest) or `openai/gpt-oss-120b`. |
| `model` (Groq Whisper) | `whisper-large-v3` | `whisper-large-v3` or `whisper-large-v3-turbo` (fallback mode only). |
| `live_preview` | `true` | Live draft updates in Groq Whisper fallback mode (Deepgram always streams live). |

---

## Project Structure

```text
opencode-voice-input/
├── opencode-plugin/
│   ├── plugin.toml              # OpenCode GUI plugin manifest (Contract 1.23)
│   ├── package.json             # Subpath export (./gui-experimental)
│   └── init.js                  # Portable UI plugin source (__REPO_DIR__ template)
├── tests/
│   └── test_core.py             # Unit tests (config, audio/AGC, Deepgram, Groq, paster, hotkey)
├── config.py                    # AppConfig dataclass, .env loader, migrations
├── deepgram_stream.py           # Deepgram Nova-3 WebSocket streaming client
├── stream_worker.py             # Persistent warm daemon (--daemon, --polish, --list-devices, --send-enter)
├── recorder.py                  # WASAPI device selection, 48k->16k decimation, streaming AGC
├── polisher.py                  # Groq LLM post-processor with safety fallbacks
├── transcriber.py               # Groq Whisper HTTP fallback client
├── main.py / ui.py / hotkey.py / paster.py  # Standalone Windows floating pill app
├── setup.bat                    # One-click Windows environment + plugin installer
├── install_opencode_plugin.bat  # Renders __REPO_DIR__ and syncs plugin into OpenCode
├── run.bat / run_debug.bat      # Launchers for standalone floating pill mode
├── requirements.txt / pyproject.toml
├── .env.example
└── LICENSE
```

---

## Development & Verification

After editing files in `opencode-plugin/`, re-sync the rendered plugin into OpenCode:

```bat
install_opencode_plugin.bat
```

Run checks and unit tests:

```powershell
# JavaScript syntax check
node --check opencode-plugin\init.js

# Python unit tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# Standalone environment & audio device check
.\.venv\Scripts\python.exe main.py --check
.\.venv\Scripts\python.exe stream_worker.py --list-devices
```

Runtime event timing (without API keys or transcript text) is logged to `daemon.log` in the repo root.

---

## Privacy & Security

- `.env`, `config.json`, `daemon.log`, and `.venv/` are excluded via `.gitignore`.
- API keys entered in OpenCode Settings are saved via OpenCode's OS keyring `Secrets` service (`opencode.plugin.voice-input`).
- Do **not** commit real API keys. If a key is ever accidentally shared or committed, rotate it immediately in the Deepgram or Groq console.
- OpenCode Desktop binds plugin permission approval to the SHA-256 hash of the installed plugin files, so re-running `install_opencode_plugin.bat` will prompt you to re-approve once.

---

## Standalone Mode (Optional)

If you also want system-wide voice dictation outside OpenCode Desktop (e.g., Windows Terminal, VS Code, browser), launch **`run.bat`** (or **`run_debug.bat`** for console logs). It uses the same `.env` / `config.json` configuration with a draggable, non-focus-stealing floating pill and system tray icon.

---

## License

Released under the [MIT License](LICENSE).
