from __future__ import annotations

import httpx

from config import AppConfig

GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"

_HALLUCINATION_EXACT = {
    ".",
    "..",
    "...",
    "…",
    "you",
    "thank you",
    "thank you.",
    "thanks for watching",
    "thanks for watching.",
    "thank you for watching",
    "thank you for watching.",
    "cảm ơn các bạn đã theo dõi",
    "cảm ơn các bạn đã theo dõi.",
    "hãy subscribe cho kênh",
    "hãy subscribe cho kênh.",
    "hãy đăng ký kênh",
    "hãy đăng ký kênh.",
}


class TranscriptionError(Exception):
    """User-facing transcription error with Vietnamese message."""


def _clean_transcript(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    if cleaned.lower() in _HALLUCINATION_EXACT:
        return ""
    return cleaned


def _format_http_error(response: httpx.Response) -> str:
    status = response.status_code
    detail = ""
    try:
        payload = response.json()
        err = payload.get("error")
        if isinstance(err, dict):
            detail = str(err.get("message", "")).strip()
        elif isinstance(err, str):
            detail = err.strip()
    except Exception:
        detail = response.text.strip()[:160]

    if status == 401:
        return "API key Groq không hợp lệ hoặc đã hết hạn (401). Vào Cài đặt để kiểm tra lại."
    if status == 429:
        return "Đã chạm giới hạn tạm thời của Groq Free Tier (429). Vui lòng đợi một chút rồi thử lại."
    if status >= 500:
        return f"Máy chủ Groq đang gặp sự cố ({status}). Vui lòng thử lại sau."
    if detail:
        return f"Lỗi Groq API ({status}): {detail}"
    return f"Lỗi Groq API ({status})."


class GroqTranscriber:
    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client

    def transcribe(self, wav_bytes: bytes, config: AppConfig) -> str:
        api_key = (config.api_key or "").strip()
        if not api_key:
            raise TranscriptionError(
                "Chưa có Groq API key. Vào Cài đặt để nhập key miễn phí từ console.groq.com/keys."
            )
        if not wav_bytes:
            return ""

        data: dict[str, str] = {
            "model": config.model or "whisper-large-v3-turbo",
            "response_format": "json",
            "temperature": "0",
        }
        language = (config.language or "").strip().lower()
        if language and language not in ("auto", "multi"):
            data["language"] = language
        prompt = (config.prompt or "").strip()
        if prompt:
            data["prompt"] = prompt

        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        headers = {"Authorization": f"Bearer {api_key}"}

        try:
            if self._client is not None:
                response = self._client.post(
                    GROQ_TRANSCRIPTION_URL,
                    headers=headers,
                    data=data,
                    files=files,
                    timeout=30.0,
                )
            else:
                with httpx.Client(timeout=30.0) as client:
                    response = client.post(
                        GROQ_TRANSCRIPTION_URL,
                        headers=headers,
                        data=data,
                        files=files,
                    )
        except httpx.TimeoutException as exc:
            raise TranscriptionError("Kết nối tới Groq quá thời gian chờ (timeout). Thử lại nhé.") from exc
        except httpx.RequestError as exc:
            raise TranscriptionError(f"Không thể kết nối mạng tới Groq: {exc}") from exc

        if response.status_code != 200:
            raise TranscriptionError(_format_http_error(response))

        try:
            payload = response.json()
        except Exception as exc:
            raise TranscriptionError("Phản hồi từ Groq không hợp lệ (không phải JSON).") from exc

        return _clean_transcript(str(payload.get("text", "")))

    def test_api_key(self, api_key: str) -> tuple[bool, str]:
        key = (api_key or "").strip()
        if not key:
            return False, "Vui lòng nhập API key trước khi kiểm tra."

        headers = {"Authorization": f"Bearer {key}"}
        try:
            if self._client is not None:
                response = self._client.get(GROQ_MODELS_URL, headers=headers, timeout=10.0)
            else:
                with httpx.Client(timeout=10.0) as client:
                    response = client.get(GROQ_MODELS_URL, headers=headers)
        except httpx.TimeoutException:
            return False, "Hết thời gian chờ khi kết nối tới Groq."
        except httpx.RequestError as exc:
            return False, f"Lỗi kết nối mạng: {exc}"

        if response.status_code == 200:
            return True, "API key hợp lệ! Sẵn sàng sử dụng."
        if response.status_code == 401:
            return False, "API key không hợp lệ (401)."
        if response.status_code == 429:
            return False, "Tài khoản đang bị giới hạn tạm thời (429)."
        return False, f"Không thể xác thực key (HTTP {response.status_code})."
