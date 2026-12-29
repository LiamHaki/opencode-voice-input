from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import sys
import threading
import time
from pathlib import Path

import httpx
import numpy as np
import sounddevice as sd

from config import AppConfig, load_config
from deepgram_stream import DeepgramStreamSession, parse_keyterms
from paster import send_enter
from polisher import GroqPolisher
from recorder import (
    CHANNELS,
    DTYPE,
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
from transcriber import GROQ_MODELS_URL, GroqTranscriber, TranscriptionError

PARTIAL_INTERVAL_SEC = 2.0
MIN_PARTIAL_SEC = 1.0
MIN_PARTIAL_NEW_SEC = 0.8
MAX_PARTIAL_SEC = 20.0
LEVEL_EMIT_INTERVAL_SEC = 0.25

_emit_lock = threading.Lock()
_log_lock = threading.Lock()
_DAEMON_LOG_PATH = Path(__file__).resolve().parent / "daemon.log"


def _log_daemon(event: str) -> None:
    """Write a timestamped event line (never containing API keys or user text)."""
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"[{ts}] {event}\n"
    try:
        with _log_lock:
            with _DAEMON_LOG_PATH.open("a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def emit(payload: dict) -> None:
    etype = payload.get("type")
    if etype in ("daemon_ready", "ready", "empty", "cancelled", "final", "error"):
        req_id = payload.get("req_id")
        detail = f" req_id={req_id}" if req_id is not None else ""
        if etype == "error":
            detail += f" msg={str(payload.get('message', ''))[:120]}"
        elif etype == "final":
            detail += f" len={len(str(payload.get('text', '')))}"
        _log_daemon(f"emit {etype}{detail}")
    line = json.dumps(payload, ensure_ascii=False)
    with _emit_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _configure_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")


def _build_config_from_msg(msg: dict) -> AppConfig:
    base = load_config()
    groq_key = str(msg.get("groq_api_key") or msg.get("api_key") or "").strip() or base.api_key
    deepgram_key = str(msg.get("deepgram_api_key") or "").strip() or base.deepgram_api_key
    provider = str(msg.get("provider") or msg.get("stt_provider") or base.stt_provider or "deepgram").strip().lower()
    if provider not in ("deepgram", "groq"):
        provider = "deepgram"

    model = str(msg.get("model") or "").strip() or base.model
    dg_model = str(msg.get("deepgram_model") or "").strip() or base.deepgram_model or "nova-3"
    language = str(msg.get("language") or "").strip() or base.language
    prompt = msg.get("prompt")
    prompt_str = base.prompt if prompt is None else str(prompt).strip()
    if prompt_str.startswith("Xin chào, đây là câu lệnh"):
        prompt_str = ""
    keyterms = msg.get("keyterms")
    keyterms_str = base.keyterms if keyterms is None else str(keyterms).strip()
    live_preview = base.live_preview if "live_preview" not in msg else bool(msg["live_preview"])
    polish_enabled = base.polish_enabled if "polish_enabled" not in msg else bool(msg["polish_enabled"])
    polish_model = str(msg.get("polish_model") or "").strip() or base.polish_model
    if polish_model.startswith("llama-3."):
        polish_model = "openai/gpt-oss-20b"

    device_index = msg.get("device_index", base.device_index)
    if device_index is not None:
        try:
            device_index = int(device_index)
        except (TypeError, ValueError):
            device_index = None

    return AppConfig(
        api_key=groq_key,
        stt_provider=provider,
        deepgram_api_key=deepgram_key,
        deepgram_model=dg_model,
        keyterms=keyterms_str,
        model=model,
        language=language,
        prompt=prompt_str,
        live_preview=live_preview,
        polish_enabled=polish_enabled,
        polish_model=polish_model,
        device_index=device_index,
    )


def _warm_tls_connection(client: httpx.Client, api_key: str) -> None:
    if not api_key:
        return
    try:
        client.get(
            GROQ_MODELS_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=6.0,
        )
    except Exception:
        pass


def _open_input_stream(
    device_index: int | None,
    callback,
    preferred_block_ms: int = 50,
) -> tuple[sd.InputStream, int]:
    """Open lowest-latency WASAPI input stream, falling back to default 16kHz if needed."""
    selected_device, capture_rate = select_best_input_device(device_index)
    blocksize = max(512, int(round(capture_rate * (preferred_block_ms / 1000.0))))

    stream: sd.InputStream | None = None
    try:
        stream = sd.InputStream(
            samplerate=capture_rate,
            channels=CHANNELS,
            dtype=DTYPE,
            device=selected_device,
            blocksize=blocksize,
            callback=callback,
        )
        stream.start()
        return stream, capture_rate
    except Exception:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
        fallback_blocksize = max(512, int(round(SAMPLE_RATE * (preferred_block_ms / 1000.0))))
        stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype=DTYPE,
            device=device_index,
            blocksize=fallback_blocksize,
            callback=callback,
        )
        stream.start()
        return stream, SAMPLE_RATE


class _ActiveRecording:
    """Manages one recording session inside the warm daemon (Deepgram or Groq)."""

    def __init__(self, req_id: int | None, cfg: AppConfig, http_client: httpx.Client) -> None:
        self.req_id = req_id
        self.cfg = cfg
        self.http_client = http_client
        self.stop_event = threading.Event()
        self.cancel_event = threading.Event()
        self.chunks: list[np.ndarray] = []
        self.chunks_lock = threading.Lock()
        self.stream: sd.InputStream | None = None
        self.capture_rate: int = SAMPLE_RATE
        self.start_time: float = time.monotonic()
        self.last_level_emit: float = 0.0
        self.dg_session: DeepgramStreamSession | None = None
        self._agc: StreamingAudioProcessor | None = None
        self._closed = False
        self._close_lock = threading.Lock()
        self._had_dg_error = False

    def _tag(self, payload: dict) -> dict:
        if self.req_id is not None:
            payload["req_id"] = self.req_id
        return payload

    def _emit(self, payload: dict) -> None:
        emit(self._tag(payload))

    def _close_stream(self, abort: bool = False) -> None:
        with self._close_lock:
            stream = self.stream
            self.stream = None
        if stream is not None:
            try:
                if abort:
                    stream.abort()
                else:
                    stream.stop()
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

    def _audio_callback(self, indata: np.ndarray, frames: int, time_info, status) -> None:
        if self.stop_event.is_set() or self.cancel_event.is_set():
            return
        chunk = indata[:, 0].copy() if indata.ndim > 1 else indata.copy()

        if self.dg_session is not None:
            pcm_16k = downsample_to_16k(chunk, self.capture_rate)
            if pcm_16k.size > 0:
                if self._agc is not None:
                    pcm_16k = self._agc.process(pcm_16k)
                self.dg_session.feed_pcm16(pcm_16k.tobytes())
        else:
            with self.chunks_lock:
                self.chunks.append(chunk)

    def start(self) -> bool:
        if self.cfg.stt_provider == "deepgram":
            if not self.cfg.deepgram_api_key:
                self._emit(
                    {
                        "type": "error",
                        "message": "Chưa có Deepgram API key. Vào Settings → Nhập giọng nói để nhập key.",
                    }
                )
                return False

            terms = parse_keyterms(self.cfg.keyterms or self.cfg.prompt)

            def on_dg_partial(text: str) -> None:
                if not self.cancel_event.is_set() and text:
                    self._emit({"type": "partial", "text": text})

            def on_dg_error(msg: str) -> None:
                self._had_dg_error = True
                if not self.cancel_event.is_set():
                    self._emit({"type": "error", "message": msg})

            self._agc = StreamingAudioProcessor()
            self.dg_session = DeepgramStreamSession(
                api_key=self.cfg.deepgram_api_key,
                language=self.cfg.language,
                model=self.cfg.deepgram_model or "nova-3",
                sample_rate=SAMPLE_RATE,
                keyterms=terms,
                on_partial=on_dg_partial,
                on_error=on_dg_error,
            )

            try:
                self.stream, self.capture_rate = _open_input_stream(
                    self.cfg.device_index,
                    self._audio_callback,
                    preferred_block_ms=20,
                )
            except Exception as exc:
                self.dg_session = None
                self._emit({"type": "error", "message": f"Không mở được micro: {exc}"})
                return False

            self.dg_session.start()
            self._emit({"type": "ready"})

            # Warm Groq TLS connection in background if AI polish is enabled
            if self.cfg.polish_enabled and self.cfg.api_key:
                threading.Thread(
                    target=_warm_tls_connection,
                    args=(self.http_client, self.cfg.api_key),
                    daemon=True,
                ).start()
            return True

        # Groq Whisper fallback path
        if not self.cfg.api_key:
            self._emit(
                {
                    "type": "error",
                    "message": "Chưa có Groq API key. Vào Settings → Nhập giọng nói để nhập key miễn phí.",
                }
            )
            return False

        try:
            self.stream, self.capture_rate = _open_input_stream(
                self.cfg.device_index,
                self._audio_callback,
                preferred_block_ms=40,
            )
        except Exception as exc:
            self._emit({"type": "error", "message": f"Không mở được micro: {exc}"})
            return False

        self._emit({"type": "ready"})
        threading.Thread(
            target=_warm_tls_connection,
            args=(self.http_client, self.cfg.api_key),
            daemon=True,
        ).start()

        if self.cfg.live_preview:
            threading.Thread(target=self._groq_partial_worker, daemon=True).start()
        return True

    def _groq_partial_worker(self) -> None:
        transcriber = GroqTranscriber(client=self.http_client)
        partial_cfg = dataclasses.replace(self.cfg, model="whisper-large-v3-turbo")
        min_partial_samples = int(self.capture_rate * MIN_PARTIAL_SEC)
        min_partial_new_samples = int(self.capture_rate * MIN_PARTIAL_NEW_SEC)
        max_partial_samples = int(self.capture_rate * MAX_PARTIAL_SEC)
        last_sample_count = 0
        last_partial_text = ""

        while not self.stop_event.wait(PARTIAL_INTERVAL_SEC):
            if self.cancel_event.is_set() or self.stop_event.is_set():
                return
            with self.chunks_lock:
                if not self.chunks:
                    continue
                snapshot = np.concatenate(self.chunks, axis=0).astype(np.int16, copy=False)

            total_samples = int(snapshot.size)
            if total_samples < min_partial_samples:
                continue
            if total_samples - last_sample_count < min_partial_new_samples:
                continue

            clipped = snapshot[-max_partial_samples:] if total_samples > max_partial_samples else snapshot
            pcm_16k = downsample_to_16k(clipped, self.capture_rate)
            if calculate_rms(pcm_16k) < MIN_RMS:
                continue

            last_sample_count = total_samples
            pcm_16k = normalize_audio_gain(pcm_16k)
            wav_bytes = encode_wav_bytes(pcm_16k, SAMPLE_RATE)

            try:
                partial_text = transcriber.transcribe(wav_bytes, partial_cfg)
            except Exception:
                continue

            if self.stop_event.is_set() or self.cancel_event.is_set():
                return
            if partial_text and partial_text != last_partial_text:
                last_partial_text = partial_text
                self._emit({"type": "partial", "text": partial_text})

    def cancel(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.cancel_event.set()
        self.stop_event.set()
        self._close_stream(abort=True)
        if self.dg_session is not None:
            self.dg_session.cancel()
            self.dg_session = None
        self._emit({"type": "cancelled"})

    def stop_and_finalize(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.stop_event.set()
        self._close_stream(abort=False)

        if self.cancel_event.is_set():
            return

        if self.dg_session is not None:
            session = self.dg_session
            self.dg_session = None
            raw_text = session.finish(timeout=1.2).strip()
            if self.cancel_event.is_set():
                return
            if not raw_text:
                if not self._had_dg_error and not session.error_message:
                    self._emit({"type": "empty", "reason": "Không nghe thấy giọng nói."})
                return

            self._emit({"type": "partial", "text": raw_text})
            final_text = raw_text
            if self.cfg.polish_enabled and self.cfg.api_key:
                self._emit({"type": "status", "stage": "polishing"})
                final_text = GroqPolisher(client=self.http_client).polish(raw_text, self.cfg)
            if not self.cancel_event.is_set():
                self._emit({"type": "final", "raw": raw_text, "text": final_text})
            return

        # Groq Whisper final pass
        with self.chunks_lock:
            recorded_chunks = list(self.chunks)

        if not recorded_chunks:
            self._emit({"type": "empty", "reason": "Không thu được âm thanh nào."})
            return

        raw_samples = np.concatenate(recorded_chunks, axis=0).astype(np.int16, copy=False)
        pcm_16k = downsample_to_16k(raw_samples, self.capture_rate)
        duration_sec = int(pcm_16k.size) / float(SAMPLE_RATE)
        rms = calculate_rms(pcm_16k)
        if duration_sec < MIN_DURATION_SEC:
            self._emit({"type": "empty", "reason": "Ghi âm quá ngắn."})
            return
        if rms < MIN_RMS:
            self._emit({"type": "empty", "reason": "Không nghe thấy giọng nói."})
            return

        self._emit({"type": "status", "stage": "transcribing"})
        pcm_16k = normalize_audio_gain(pcm_16k)
        wav_bytes = encode_wav_bytes(pcm_16k, SAMPLE_RATE)

        try:
            raw_text = GroqTranscriber(client=self.http_client).transcribe(wav_bytes, self.cfg)
        except TranscriptionError as exc:
            self._emit({"type": "error", "message": str(exc)})
            return
        except Exception as exc:
            self._emit({"type": "error", "message": f"Lỗi nhận diện giọng nói: {exc}"})
            return

        if not raw_text:
            self._emit({"type": "empty", "reason": "Không nghe thấy nội dung."})
            return

        self._emit({"type": "partial", "text": raw_text})
        final_text = raw_text
        if self.cfg.polish_enabled and self.cfg.api_key:
            self._emit({"type": "status", "stage": "polishing"})
            final_text = GroqPolisher(client=self.http_client).polish(raw_text, self.cfg)

        if not self.cancel_event.is_set():
            self._emit({"type": "final", "raw": raw_text, "text": final_text})


def handle_list_devices() -> int:
    devices = [{"id": idx, "name": name} for idx, name in list_input_devices()]
    sys.stdout.write(json.dumps(devices, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def handle_polish_once() -> int:
    line = sys.stdin.readline()
    if not line.strip():
        emit({"type": "error", "message": "Không nhận được dữ liệu để chỉnh chữ."})
        return 1
    try:
        msg = json.loads(line)
    except json.JSONDecodeError as exc:
        emit({"type": "error", "message": f"Dữ liệu JSON không hợp lệ: {exc}"})
        return 1

    cfg = _build_config_from_msg(msg)
    cfg.polish_enabled = True
    text = str(msg.get("text") or "").strip()
    if not text:
        emit({"type": "polished", "text": ""})
        return 0
    if not cfg.api_key:
        emit(
            {
                "type": "error",
                "message": "Chưa có Groq API key. Vào Settings → Nhập giọng nói để nhập key miễn phí.",
            }
        )
        return 1

    with httpx.Client(timeout=10.0) as client:
        polished = GroqPolisher(client=client).polish(text, cfg)
    emit({"type": "polished", "text": polished})
    return 0


def handle_daemon() -> int:
    """Persistent warm worker daemon: keeps audio, HTTP/TLS, and WebSocket libs loaded."""
    http_client = httpx.Client(timeout=20.0)
    active_lock = threading.Lock()
    active_ref: list[_ActiveRecording | None] = [None]

    emit({"type": "daemon_ready"})

    try:
        for raw_line in sys.stdin:
            s = raw_line.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except json.JSONDecodeError:
                continue

            cmd = str(msg.get("cmd") or "").lower()
            req_id = msg.get("req_id")

            if cmd == "shutdown":
                _log_daemon("cmd shutdown")
                with active_lock:
                    cur = active_ref[0]
                    active_ref[0] = None
                if cur is not None:
                    cur.cancel()
                return 0

            if cmd == "ping":
                emit({"type": "pong", "req_id": req_id})
                continue

            if cmd == "start":
                _log_daemon(f"cmd start req_id={req_id} provider={msg.get('provider')}")
                with active_lock:
                    prev = active_ref[0]
                    active_ref[0] = None
                if prev is not None:
                    prev.cancel()

                cfg = _build_config_from_msg(msg)
                rec = _ActiveRecording(req_id=req_id, cfg=cfg, http_client=http_client)
                with active_lock:
                    active_ref[0] = rec
                ok = rec.start()
                if not ok:
                    with active_lock:
                        if active_ref[0] is rec:
                            active_ref[0] = None
                continue

            if cmd == "stop":
                _log_daemon(f"cmd stop req_id={req_id}")
                with active_lock:
                    cur = active_ref[0]
                    if cur is not None and (req_id is None or cur.req_id == req_id):
                        active_ref[0] = None
                    else:
                        cur = None
                if cur is not None:
                    threading.Thread(target=cur.stop_and_finalize, daemon=True).start()
                continue

            if cmd == "cancel":
                _log_daemon(f"cmd cancel req_id={req_id}")
                with active_lock:
                    cur = active_ref[0]
                    if cur is not None and (req_id is None or cur.req_id == req_id):
                        active_ref[0] = None
                    else:
                        cur = None
                if cur is not None:
                    cur.cancel()
                continue
    finally:
        with active_lock:
            cur = active_ref[0]
            active_ref[0] = None
        if cur is not None:
            cur.cancel()
        http_client.close()

    return 0


def handle_stream_dictation() -> int:
    """Single-shot streaming dictation mode (reads start command, then stop/cancel)."""
    start_line = sys.stdin.readline()
    if not start_line.strip():
        emit({"type": "error", "message": "Không nhận được lệnh bắt đầu."})
        return 1

    try:
        start_msg = json.loads(start_line)
    except json.JSONDecodeError as exc:
        emit({"type": "error", "message": f"Lệnh bắt đầu không hợp lệ: {exc}"})
        return 1

    cfg = _build_config_from_msg(start_msg)
    req_id = start_msg.get("req_id")
    http_client = httpx.Client(timeout=20.0)
    rec = _ActiveRecording(req_id=req_id, cfg=cfg, http_client=http_client)
    try:
        if not rec.start():
            return 1

        for raw_line in sys.stdin:
            s = raw_line.strip()
            if not s:
                continue
            try:
                cmd_msg = json.loads(s)
            except json.JSONDecodeError:
                continue
            cmd = str(cmd_msg.get("cmd") or "").lower()
            if cmd == "stop":
                rec.stop_and_finalize()
                return 0
            if cmd == "cancel":
                rec.cancel()
                return 0

        rec.cancel()
        return 0
    finally:
        http_client.close()


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Streaming STT worker for OpenCode GUI plugin")
    parser.add_argument("--list-devices", action="store_true", help="Print audio input devices JSON")
    parser.add_argument("--polish", action="store_true", help="Polish one text payload from stdin")
    parser.add_argument("--send-enter", action="store_true", help="Briefly wait and send Enter key")
    parser.add_argument("--daemon", action="store_true", help="Run persistent warm worker daemon")
    args = parser.parse_args()

    if args.list_devices:
        return handle_list_devices()
    if args.polish:
        return handle_polish_once()
    if args.send_enter:
        time.sleep(0.06)
        send_enter()
        return 0
    if args.daemon:
        return handle_daemon()
    return handle_stream_dictation()


if __name__ == "__main__":
    raise SystemExit(main())
