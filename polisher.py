from __future__ import annotations

import re

import httpx

from config import AppConfig
from deepgram_stream import parse_keyterms

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_POLISH_MODEL = "openai/gpt-oss-20b"

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_LEGACY_PROMPT_LEAK = "xin chào, đây là câu lệnh"


def _build_system_prompt(terms: list[str]) -> str:
    vocab = f" Thuật ngữ tham chiếu: {', '.join(terms)}." if terms else ""
    return (
        "Chỉ sửa chính tả, dấu tiếng Việt, dấu câu, viết hoa và tên thuật ngữ IT cho bản chép giọng nói dưới đây. "
        "Giữ nguyên ngôi xưng (tôi, mình, bạn) và giọng văn gốc — TUYỆT ĐỐI KHÔNG đổi thành 'Bạn muốn biết...'. "
        "Bỏ từ đệm thừa (à, ờ, ừm). Không tóm tắt, không trả lời, không thêm lời mở đầu/tiêu đề hay dấu ngoặc kép. "
        "Chỉ xuất duy nhất câu đã chỉnh."
        + vocab
    )


def _strip_wrapping_quotes(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        inner = s[1:-1].strip()
        if inner:
            return inner
    return s


class GroqPolisher:
    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client

    def polish(self, raw_text: str, config: AppConfig) -> str:
        raw = (raw_text or "").strip()
        api_key = (config.api_key or "").strip()
        if not raw or not api_key or not config.polish_enabled:
            return raw

        model = (config.polish_model or DEFAULT_POLISH_MODEL).strip()
        if model.startswith("llama-3."):
            model = DEFAULT_POLISH_MODEL

        raw_terms = config.keyterms or ""
        if not raw_terms and config.prompt and _LEGACY_PROMPT_LEAK not in config.prompt.lower():
            raw_terms = config.prompt
        terms = parse_keyterms(raw_terms, max_terms=20)

        payload: dict = {
            "model": model,
            "temperature": 0.1,
            "max_completion_tokens": min(512, max(128, len(raw) * 2)),
            "messages": [
                {"role": "system", "content": _build_system_prompt(terms)},
                {"role": "user", "content": raw},
            ],
        }
        if model.startswith("openai/gpt-oss-"):
            payload["reasoning_effort"] = "low"
            payload["reasoning_format"] = "parsed"

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        try:
            if self._client is not None:
                response = self._client.post(
                    GROQ_CHAT_URL,
                    headers=headers,
                    json=payload,
                    timeout=6.0,
                )
            else:
                with httpx.Client(timeout=6.0) as client:
                    response = client.post(
                        GROQ_CHAT_URL,
                        headers=headers,
                        json=payload,
                    )
        except Exception:
            return raw

        if response.status_code != 200:
            return raw

        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                return raw
            content = _THINK_TAG_RE.sub("", content)
            cleaned = _strip_wrapping_quotes(content)
        except Exception:
            return raw

        if not cleaned:
            return raw

        if _LEGACY_PROMPT_LEAK in cleaned.lower() and _LEGACY_PROMPT_LEAK not in raw.lower():
            return raw

        max_allowed_len = max(int(len(raw) * 2.5), len(raw) + 120)
        if len(cleaned) > max_allowed_len:
            return raw

        return cleaned
