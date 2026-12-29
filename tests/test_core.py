from __future__ import annotations

import ctypes
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
import wave
from pathlib import Path
from unittest import mock

import httpx
import numpy as np
import pyperclip

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import AppConfig, load_config, save_config
from deepgram_stream import (
    TranscriptAccumulator,
    build_deepgram_ws_url,
    parse_keyterms,
)
from hotkey import HotkeyMatcher
from paster import INPUT, copy_to_clipboard
from polisher import GroqPolisher, _strip_wrapping_quotes
from recorder import (
    MIN_DURATION_SEC,
    MIN_RMS,
    SAMPLE_RATE,
    StreamingAudioProcessor,
    calculate_rms,
    downsample_to_16k,
    encode_wav_bytes,
    list_input_devices,
    normalize_audio_gain,
    select_best_input_device,
)
from transcriber import GroqTranscriber, TranscriptionError


class TestConfig(unittest.TestCase):
    def test_defaults_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            env_path = Path(tmp) / ".env"

            with mock.patch.dict(os.environ, {}, clear=True):
                default_cfg = load_config(config_path=cfg_path, env_path=env_path)
            self.assertEqual(default_cfg.model, "whisper-large-v3")
            self.assertEqual(default_cfg.stt_provider, "deepgram")
            self.assertEqual(default_cfg.polish_model, "openai/gpt-oss-20b")
            self.assertEqual(default_cfg.language, "multi")
            self.assertEqual(default_cfg.hotkey, "ctrl+alt+space")
            self.assertEqual(default_cfg.mode, "toggle")
            self.assertEqual(default_cfg.paste_mode, "ctrl+v")
            self.assertFalse(default_cfg.auto_enter)

            default_cfg.api_key = "gsk_test_123"
            default_cfg.hotkey = "f8"
            default_cfg.auto_enter = True
            default_cfg.overlay_x = 120
            default_cfg.overlay_y = 640
            save_config(default_cfg, config_path=cfg_path)

            loaded = load_config(config_path=cfg_path, env_path=env_path)
            self.assertEqual(loaded.api_key, "gsk_test_123")
            self.assertEqual(loaded.hotkey, "f8")
            self.assertTrue(loaded.auto_enter)
            self.assertEqual(loaded.overlay_x, 120)
            self.assertEqual(loaded.overlay_y, 640)

    def test_legacy_polish_model_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            env_path = Path(tmp) / ".env"
            cfg_path.write_text(
                json.dumps({"polish_model": "llama-3.3-70b-versatile"}),
                encoding="utf-8",
            )
            cfg = load_config(config_path=cfg_path, env_path=env_path)
            self.assertEqual(cfg.polish_model, "openai/gpt-oss-20b")

    def test_env_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "GROQ_API_KEY=gsk_from_dotenv\nDEEPGRAM_API_KEY=dg_from_dotenv\n",
                encoding="utf-8-sig",
            )

            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = load_config(config_path=cfg_path, env_path=env_path)
            self.assertEqual(cfg.api_key, "gsk_from_dotenv")
            self.assertEqual(cfg.deepgram_api_key, "dg_from_dotenv")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            env_path = Path(tmp) / ".env"
            with mock.patch.dict(
                os.environ,
                {"GROQ_API_KEY": "gsk_from_env", "DEEPGRAM_API_KEY": "dg_from_env"},
                clear=True,
            ):
                cfg = load_config(config_path=cfg_path, env_path=env_path)
            self.assertEqual(cfg.api_key, "gsk_from_env")
            self.assertEqual(cfg.deepgram_api_key, "dg_from_env")


class TestRecorder(unittest.TestCase):
    def test_encode_wav_bytes(self) -> None:
        t = np.linspace(0, 0.5, int(SAMPLE_RATE * 0.5), endpoint=False)
        samples = (np.sin(2 * np.pi * 440 * t) * 5000).astype(np.int16)
        wav_bytes = encode_wav_bytes(samples, SAMPLE_RATE)

        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), SAMPLE_RATE)
            self.assertEqual(wf.getnframes(), samples.size)

    def test_silence_and_short_thresholds(self) -> None:
        silent = np.zeros(SAMPLE_RATE, dtype=np.int16)
        loud = np.full(SAMPLE_RATE, 1500, dtype=np.int16)
        self.assertLess(calculate_rms(silent), MIN_RMS)
        self.assertGreater(calculate_rms(loud), MIN_RMS)
        self.assertGreater(MIN_DURATION_SEC, 0.0)

    def test_list_input_devices(self) -> None:
        devices = list_input_devices()
        self.assertIsInstance(devices, list)
        for idx, name in devices:
            self.assertIsInstance(idx, int)
            self.assertIsInstance(name, str)

    def test_downsample_and_gain_normalization(self) -> None:
        t = np.linspace(0, 0.5, int(48000 * 0.5), endpoint=False)
        sig_48k = (np.sin(2 * np.pi * 440 * t) * 400).astype(np.int16)
        sig_16k = downsample_to_16k(sig_48k, 48000)
        self.assertEqual(sig_16k.size, 8000)
        self.assertEqual(sig_16k.dtype, np.int16)

        # Quiet speech should be boosted without clipping
        boosted = normalize_audio_gain(sig_16k, target_rms=2800.0, max_gain=8.0)
        self.assertGreater(calculate_rms(boosted), calculate_rms(sig_16k) * 2.0)
        self.assertLessEqual(int(np.max(np.abs(boosted))), 30000)

        # Silence must not be amplified
        silent = np.zeros(16000, dtype=np.int16)
        self.assertEqual(calculate_rms(normalize_audio_gain(silent)), 0.0)

        # Device selector returns valid tuple
        dev_idx, rate = select_best_input_device(None)
        self.assertTrue(dev_idx is None or isinstance(dev_idx, int))
        self.assertGreaterEqual(rate, 8000)

    def test_streaming_audio_processor_agc_and_dc_removal(self) -> None:
        agc = StreamingAudioProcessor()
        t = np.linspace(0, 0.02, 320, endpoint=False)
        # Quiet 220Hz sine with a large DC offset (+1200)
        quiet_dc = (1200 + np.sin(2 * np.pi * 220 * t) * 260).astype(np.int16)
        out = quiet_dc
        for _ in range(12):
            out = agc.process(quiet_dc)
        self.assertEqual(out.dtype, np.int16)
        self.assertLess(abs(float(np.mean(out))), 10.0)  # DC offset removed
        self.assertGreater(calculate_rms(out), 800.0)     # Quiet voice boosted
        self.assertLessEqual(int(np.max(np.abs(out))), 30000)

        # Silence stays quiet
        agc_silence = StreamingAudioProcessor()
        silent = np.zeros(320, dtype=np.int16)
        self.assertEqual(calculate_rms(agc_silence.process(silent)), 0.0)


class TestTranscriber(unittest.TestCase):
    def _make_client(self, handler) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_transcribe_success_vietnamese_and_english(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["auth"] = request.headers.get("Authorization")
            captured["url"] = str(request.url)
            return httpx.Response(
                200,
                json={"text": "Refactor giúp mình API login trong OpenCode nhé"},
            )

        with self._make_client(handler) as client:
            tr = GroqTranscriber(client=client)
            cfg = AppConfig(api_key="gsk_valid")
            text = tr.transcribe(b"RIFFfakewav", cfg)

        self.assertEqual(text, "Refactor giúp mình API login trong OpenCode nhé")
        self.assertEqual(captured["auth"], "Bearer gsk_valid")
        self.assertIn("audio/transcriptions", captured["url"])

    def test_missing_api_key(self) -> None:
        tr = GroqTranscriber()
        cfg = AppConfig(api_key="")
        with self.assertRaises(TranscriptionError) as ctx:
            tr.transcribe(b"RIFFfakewav", cfg)
        self.assertIn("API key", str(ctx.exception))

    def test_http_401_and_429(self) -> None:
        def handler_401(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})

        with self._make_client(handler_401) as client:
            tr = GroqTranscriber(client=client)
            with self.assertRaises(TranscriptionError) as ctx:
                tr.transcribe(b"RIFFfakewav", AppConfig(api_key="gsk_bad"))
            self.assertIn("401", str(ctx.exception))

        def handler_429(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, json={"error": {"message": "Rate limit reached"}})

        with self._make_client(handler_429) as client:
            tr = GroqTranscriber(client=client)
            with self.assertRaises(TranscriptionError) as ctx:
                tr.transcribe(b"RIFFfakewav", AppConfig(api_key="gsk_limit"))
            self.assertIn("429", str(ctx.exception))

    def test_test_api_key(self) -> None:
        def handler_ok(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": []})

        def handler_fail(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {"message": "Unauthorized"}})

        with self._make_client(handler_ok) as client:
            ok, msg = GroqTranscriber(client=client).test_api_key("gsk_ok")
            self.assertTrue(ok)
            self.assertIn("hợp lệ", msg)

        with self._make_client(handler_fail) as client:
            ok, msg = GroqTranscriber(client=client).test_api_key("gsk_bad")
            self.assertFalse(ok)
            self.assertIn("401", msg)


class TestPaster(unittest.TestCase):
    def test_input_struct_size(self) -> None:
        expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        self.assertEqual(ctypes.sizeof(INPUT), expected)

    def test_clipboard_unicode_roundtrip_and_restore(self) -> None:
        original = None
        try:
            original = pyperclip.paste()
        except Exception:
            original = None

        sample = "Xin chào OpenCode! Kiểm tra Tiếng Việt có dấu: ă â đ ê ô ơ ư"
        try:
            copy_to_clipboard(sample)
            self.assertEqual(pyperclip.paste(), sample)
        finally:
            if original is not None:
                try:
                    pyperclip.copy(original)
                except Exception:
                    pass


class TestHotkeyMatcher(unittest.TestCase):
    def test_toggle_and_repeat_debounce(self) -> None:
        m = HotkeyMatcher(hotkey="ctrl+alt+space", mode="toggle")
        self.assertIsNone(m.on_key_down("ctrl"))
        self.assertIsNone(m.on_key_down("alt"))
        self.assertEqual(m.on_key_down("space"), "toggle")
        # OS key repeat while held must not double-fire
        self.assertIsNone(m.on_key_down("space"))
        self.assertIsNone(m.on_key_up("space"))
        self.assertEqual(m.on_key_down("space"), "toggle")

    def test_push_to_talk(self) -> None:
        m = HotkeyMatcher(hotkey="ctrl+alt+space", mode="push_to_talk")
        self.assertIsNone(m.on_key_down("ctrl"))
        self.assertIsNone(m.on_key_down("alt"))
        self.assertEqual(m.on_key_down("space"), "ptt_start")
        self.assertIsNone(m.on_key_down("space"))
        self.assertEqual(m.on_key_up("space"), "ptt_stop")
        self.assertIsNone(m.on_key_up("alt"))
        self.assertIsNone(m.on_key_up("ctrl"))

    def test_f8_and_right_alt(self) -> None:
        m_f8 = HotkeyMatcher(hotkey="f8", mode="toggle")
        self.assertEqual(m_f8.on_key_down("f8"), "toggle")
        self.assertIsNone(m_f8.on_key_down("f8"))
        self.assertIsNone(m_f8.on_key_up("f8"))

        m_ralt = HotkeyMatcher(hotkey="right_alt", mode="push_to_talk")
        self.assertIsNone(m_ralt.on_key_down("alt"))  # Left Alt must NOT trigger right_alt
        self.assertEqual(m_ralt.on_key_down("right_alt"), "ptt_start")
        self.assertEqual(m_ralt.on_key_up("right_alt"), "ptt_stop")

    def test_esc_cancels_only_when_recording(self) -> None:
        recording = False
        m = HotkeyMatcher(hotkey="f8", mode="toggle", is_recording=lambda: recording)
        self.assertIsNone(m.on_key_down("esc"))
        recording = True
        self.assertEqual(m.on_key_down("esc"), "cancel")


class TestPolisher(unittest.TestCase):
    def _make_client(self, handler) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_polish_success_and_quote_stripping(self) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["auth"] = request.headers.get("Authorization")
            captured["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": '<think>clean up</think>"Kiểm tra giúp mình lỗi ở tool speech2text trong OpenCode nhé."'
                            }
                        }
                    ]
                },
            )

        cfg = AppConfig(api_key="gsk_valid", polish_enabled=True, polish_model="llama-3.3-70b-versatile")
        with self._make_client(handler) as client:
            result = GroqPolisher(client=client).polish(
                "à kiểm tra giúp mình lỗi ở tool Speed 2 text trong Open Code nhé",
                cfg,
            )

        self.assertEqual(result, "Kiểm tra giúp mình lỗi ở tool speech2text trong OpenCode nhé.")
        self.assertEqual(captured["auth"], "Bearer gsk_valid")
        self.assertEqual(captured["body"]["model"], "openai/gpt-oss-20b")
        self.assertEqual(captured["body"]["reasoning_effort"], "low")
        self.assertEqual(captured["body"]["reasoning_format"], "parsed")
        self.assertEqual(_strip_wrapping_quotes('"xin chào"'), "xin chào")

    def test_polish_fallbacks(self) -> None:
        raw = "kiểm tra file auth giúp mình"

        # Disabled -> returns raw immediately
        disabled_cfg = AppConfig(api_key="gsk_valid", polish_enabled=False)
        self.assertEqual(GroqPolisher().polish(raw, disabled_cfg), raw)

        # Missing API key -> returns raw immediately
        no_key_cfg = AppConfig(api_key="", polish_enabled=True)
        self.assertEqual(GroqPolisher().polish(raw, no_key_cfg), raw)

        # HTTP error -> returns raw
        cfg = AppConfig(api_key="gsk_valid", polish_enabled=True)
        with self._make_client(lambda _r: httpx.Response(500, text="boom")) as client:
            self.assertEqual(GroqPolisher(client=client).polish(raw, cfg), raw)

        # Timeout -> returns raw
        def timeout_handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timeout", request=req)

        with self._make_client(timeout_handler) as client:
            self.assertEqual(GroqPolisher(client=client).polish(raw, cfg), raw)

        # Empty output -> returns raw
        with self._make_client(
            lambda _r: httpx.Response(200, json={"choices": [{"message": {"content": "   "}}]})
        ) as client:
            self.assertEqual(GroqPolisher(client=client).polish(raw, cfg), raw)

        # Suspiciously inflated output -> returns raw
        huge = "đây là lời giải thích dài dòng " * 20
        with self._make_client(
            lambda _r: httpx.Response(200, json={"choices": [{"message": {"content": huge}}]})
        ) as client:
            self.assertEqual(GroqPolisher(client=client).polish(raw, cfg), raw)

    def test_polish_ignores_legacy_sentence_prompt_and_guards_leak(self) -> None:
        captured: dict = {}

        def capture_handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Kiểm tra file auth giúp mình."}}]},
            )

        cfg = AppConfig(
            api_key="gsk_valid",
            polish_enabled=True,
            keyterms="",
            prompt="Xin chào, đây là câu lệnh lập trình bằng tiếng Việt cho OpenCode",
        )
        with self._make_client(capture_handler) as client:
            res = GroqPolisher(client=client).polish("kiểm tra file auth giúp mình", cfg)
        self.assertEqual(res, "Kiểm tra file auth giúp mình.")
        sys_msg = captured["body"]["messages"][0]["content"]
        self.assertNotIn("Xin chào, đây là câu lệnh", sys_msg)

        # If model hallucinates the legacy intro sentence anyway, fall back to raw
        leaked = "Xin chào, đây là câu lệnh lập trình bằng tiếng Việt cho OpenCode: kiểm tra file auth"
        with self._make_client(
            lambda _r: httpx.Response(200, json={"choices": [{"message": {"content": leaked}}]})
        ) as client:
            res_leak = GroqPolisher(client=client).polish("kiểm tra file auth giúp mình", cfg)
        self.assertEqual(res_leak, "kiểm tra file auth giúp mình")


class TestStreamWorkerAndPlugin(unittest.TestCase):
    def test_stream_worker_list_devices_cli(self) -> None:
        worker_path = ROOT_DIR / "stream_worker.py"
        proc = subprocess.run(
            [sys.executable, str(worker_path), "--list-devices"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=10,
        )
        data = json.loads(proc.stdout)
        self.assertIsInstance(data, list)
        for item in data:
            self.assertIn("id", item)
            self.assertIn("name", item)

    def test_stream_worker_polish_empty_text(self) -> None:
        worker_path = ROOT_DIR / "stream_worker.py"
        proc = subprocess.run(
            [sys.executable, str(worker_path), "--polish"],
            input=json.dumps({"api_key": "gsk_dummy", "text": "   "}) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=10,
        )
        msg = json.loads(proc.stdout.strip())
        self.assertEqual(msg, {"type": "polished", "text": ""})

    def test_plugin_manifest_valid(self) -> None:
        plugin_dir = ROOT_DIR / "opencode-plugin"
        manifest_path = plugin_dir / "plugin.toml"
        self.assertTrue(manifest_path.exists())

        with manifest_path.open("rb") as f:
            manifest = tomllib.load(f)

        for required in ("id", "name", "version", "contract"):
            self.assertIn(required, manifest)
            self.assertTrue(str(manifest[required]).strip())

        self.assertEqual(manifest["id"], "voice-input")
        self.assertEqual(manifest["capabilities"], ["process", "network", "secrets"])
        entry_file = plugin_dir / manifest["entry"]
        self.assertTrue(entry_file.exists())

        pkg_json = json.loads((plugin_dir / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(pkg_json["exports"]["./gui-experimental"], "./plugin.toml")

    def test_deepgram_url_and_keyterms(self) -> None:
        terms = parse_keyterms("OpenCode, API, opencode, Git; React\nPython")
        self.assertEqual(terms, ["OpenCode", "API", "Git", "React", "Python"])

        url_vi = build_deepgram_ws_url("vi", "nova-3", 16000, ["OpenCode", "speech2text"])
        self.assertIn("model=nova-3", url_vi)
        self.assertIn("language=vi", url_vi)
        self.assertIn("encoding=linear16", url_vi)
        self.assertIn("interim_results=true", url_vi)
        self.assertIn("keyterm=OpenCode", url_vi)
        self.assertIn("keyterm=speech2text", url_vi)

        url_auto = build_deepgram_ws_url("auto", "nova-3", 16000)
        self.assertIn("language=multi", url_auto)
        url_multi = build_deepgram_ws_url("multi", "nova-3", 16000)
        self.assertIn("language=multi", url_multi)
        self.assertIn("endpointing=200", url_multi)

    def test_transcript_accumulator(self) -> None:
        acc = TranscriptAccumulator()
        self.assertEqual(
            acc.update(
                {
                    "type": "Results",
                    "is_final": False,
                    "channel": {"alternatives": [{"transcript": "xin"}]},
                }
            ),
            "xin",
        )
        # Duplicate update emits None
        self.assertIsNone(
            acc.update(
                {
                    "type": "Results",
                    "is_final": False,
                    "channel": {"alternatives": [{"transcript": "xin"}]},
                }
            )
        )
        # Final segment locks in and clears interim
        self.assertEqual(
            acc.update(
                {
                    "type": "Results",
                    "is_final": True,
                    "channel": {"alternatives": [{"transcript": "Xin chào OpenCode."}]},
                }
            ),
            "Xin chào OpenCode.",
        )
        # Next interim appends after locked segment
        self.assertEqual(
            acc.update(
                {
                    "type": "Results",
                    "is_final": False,
                    "channel": {"alternatives": [{"transcript": "kiểm tra"}]},
                }
            ),
            "Xin chào OpenCode. kiểm tra",
        )
        self.assertEqual(acc.final_text(), "Xin chào OpenCode. kiểm tra")


if __name__ == "__main__":
    unittest.main()
