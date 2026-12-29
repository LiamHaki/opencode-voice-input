from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from dotenv import dotenv_values

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_ENV_PATH = BASE_DIR / ".env"

STT_PROVIDER_OPTIONS = [
    ("deepgram", "Deepgram Nova-3 Realtime (WebSocket siêu nhanh, khuyên dùng)"),
    ("groq", "Groq Whisper (HTTP miễn phí dự phòng)"),
]

MODEL_OPTIONS = [
    ("whisper-large-v3", "whisper-large-v3 (Tiếng Việt chuẩn nhất, khuyên dùng)"),
    ("whisper-large-v3-turbo", "whisper-large-v3-turbo (Siêu nhanh)"),
]

POLISH_MODEL_OPTIONS = [
    ("openai/gpt-oss-20b", "GPT-OSS 20B (Siêu nhanh, chỉnh chữ chuẩn, miễn phí)"),
    ("openai/gpt-oss-120b", "GPT-OSS 120B (Chỉnh chữ kỹ nhất, miễn phí)"),
]

_LEGACY_POLISH_MODELS = {
    "llama-3.3-70b-versatile": "openai/gpt-oss-20b",
    "llama-3.1-8b-instant": "openai/gpt-oss-20b",
}

LANGUAGE_OPTIONS = [
    ("multi", "Song ngữ Việt + Anh (multi, khuyên dùng)"),
    ("vi", "Thuần Tiếng Việt (vi)"),
    ("auto", "Tự động phát hiện (auto)"),
    ("en", "Tiếng Anh (en)"),
]

HOTKEY_OPTIONS = [
    ("ctrl+alt+space", "Ctrl + Alt + Space"),
    ("f8", "F8"),
    ("f9", "F9"),
    ("right_alt", "Right Alt (Alt phải)"),
    ("ctrl+shift+space", "Ctrl + Shift + Space"),
]

PASTE_MODE_OPTIONS = [
    ("ctrl+v", "Ctrl + V (Mặc định)"),
    ("ctrl+shift+v", "Ctrl + Shift + V (Terminal Linux/SSH)"),
    ("shift+insert", "Shift + Insert"),
    ("clipboard_only", "Chỉ copy vào Clipboard"),
]

DEFAULT_PROMPT = ""


DEFAULT_KEYTERMS = (
    "OpenCode, speech2text, API, Git, commit, branch, React, TypeScript, "
    "Python, Deepgram, Groq, Claude Code, AntiGravity, backend, frontend, bug, refactor, terminal"
)


@dataclass
class AppConfig:
    api_key: str = ""
    stt_provider: str = "deepgram"  # "deepgram" | "groq"
    deepgram_api_key: str = ""
    deepgram_model: str = "nova-3"
    keyterms: str = DEFAULT_KEYTERMS
    model: str = "whisper-large-v3"
    language: str = "multi"
    prompt: str = DEFAULT_PROMPT
    hotkey: str = "ctrl+alt+space"
    mode: str = "toggle"  # "toggle" | "push_to_talk"
    paste_mode: str = "ctrl+v"  # "ctrl+v" | "ctrl+shift+v" | "shift+insert" | "clipboard_only"
    auto_enter: bool = False
    beep_enabled: bool = True
    device_index: int | None = None
    overlay_visible: bool = True
    overlay_x: int | None = None
    overlay_y: int | None = None
    live_preview: bool = True
    polish_enabled: bool = True
    polish_model: str = "openai/gpt-oss-20b"


_VALID_FIELD_NAMES = {f.name for f in fields(AppConfig)}
_VALID_PROVIDERS = {k for k, _ in STT_PROVIDER_OPTIONS}
_VALID_MODELS = {k for k, _ in MODEL_OPTIONS}
_VALID_POLISH_MODELS = {k for k, _ in POLISH_MODEL_OPTIONS}
_VALID_LANGUAGES = {k for k, _ in LANGUAGE_OPTIONS}
_VALID_HOTKEYS = {k for k, _ in HOTKEY_OPTIONS}
_VALID_MODES = {"toggle", "push_to_talk"}
_VALID_PASTE_MODES = {k for k, _ in PASTE_MODE_OPTIONS}


def _sanitize_config(cfg: AppConfig) -> AppConfig:
    if cfg.stt_provider not in _VALID_PROVIDERS:
        cfg.stt_provider = AppConfig.stt_provider
    if cfg.model not in _VALID_MODELS:
        cfg.model = AppConfig.model
    if cfg.polish_model in _LEGACY_POLISH_MODELS:
        cfg.polish_model = _LEGACY_POLISH_MODELS[cfg.polish_model]
    if cfg.polish_model not in _VALID_POLISH_MODELS:
        cfg.polish_model = AppConfig.polish_model
    if cfg.language not in _VALID_LANGUAGES:
        cfg.language = AppConfig.language
    if cfg.hotkey not in _VALID_HOTKEYS:
        cfg.hotkey = AppConfig.hotkey
    if cfg.mode not in _VALID_MODES:
        cfg.mode = AppConfig.mode
    if cfg.paste_mode not in _VALID_PASTE_MODES:
        cfg.paste_mode = AppConfig.paste_mode
    cfg.api_key = (cfg.api_key or "").strip()
    cfg.deepgram_api_key = (cfg.deepgram_api_key or "").strip()
    cfg.deepgram_model = (cfg.deepgram_model or "nova-3").strip() or "nova-3"
    cfg.keyterms = (cfg.keyterms or "").strip()
    cfg.prompt = (cfg.prompt or "").strip()
    return cfg


def load_config(
    config_path: Path | None = None,
    env_path: Path | None = None,
) -> AppConfig:
    cfg_path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    e_path = Path(env_path) if env_path is not None else DEFAULT_ENV_PATH

    raw: dict = {}
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = {k: v for k, v in loaded.items() if k in _VALID_FIELD_NAMES}
        except (OSError, json.JSONDecodeError):
            raw = {}

    cfg = AppConfig(**raw)

    env_values: dict[str, str | None] = {}
    if e_path.exists():
        try:
            env_values = dotenv_values(e_path, encoding="utf-8-sig")
        except OSError:
            env_values = {}

    if not cfg.api_key.strip():
        env_key = (env_values.get("GROQ_API_KEY") or "").strip()
        if not env_key:
            env_key = (os.environ.get("GROQ_API_KEY") or "").strip()
        if env_key:
            cfg.api_key = env_key

    if not cfg.deepgram_api_key.strip():
        dg_key = (env_values.get("DEEPGRAM_API_KEY") or "").strip()
        if not dg_key:
            dg_key = (os.environ.get("DEEPGRAM_API_KEY") or "").strip()
        if dg_key:
            cfg.deepgram_api_key = dg_key

    return _sanitize_config(cfg)


def save_config(config: AppConfig, config_path: Path | None = None) -> None:
    cfg_path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    _sanitize_config(config)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(cfg_path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(asdict(config), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp_path, cfg_path)
