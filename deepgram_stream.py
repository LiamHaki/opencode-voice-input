from __future__ import annotations

import json
import queue
import re
import socket
import threading
import time
from typing import Callable
from urllib.parse import urlencode

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

DEEPGRAM_WS_ENDPOINT = "wss://api.deepgram.com/v1/listen"
KEEPALIVE_INTERVAL_SEC = 6.0


def parse_keyterms(raw: str, max_terms: int = 25, max_len: int = 40) -> list[str]:
    """Parse comma/newline-separated keyterms into clean unique plain phrases."""
    if not raw:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for part in re.split(r"[,\n;]+", raw):
        term = part.strip()
        if not term or len(term) > max_len:
            continue
        low = term.lower()
        if low in seen:
            continue
        seen.add(low)
        result.append(term)
        if len(result) >= max_terms:
            break
    return result


def build_deepgram_ws_url(
    language: str = "vi",
    model: str = "nova-3",
    sample_rate: int = 16000,
    keyterms: list[str] | None = None,
) -> str:
    """Build Deepgram Nova-3 WebSocket streaming URL with safe query encoding."""
    lang = (language or "multi").strip().lower()
    if lang in ("auto", "multi"):
        dg_lang = "multi"
    elif lang in ("vi", "en"):
        dg_lang = lang
    else:
        dg_lang = lang

    params: list[tuple[str, str]] = [
        ("model", model or "nova-3"),
        ("language", dg_lang),
        ("encoding", "linear16"),
        ("sample_rate", str(int(sample_rate))),
        ("channels", "1"),
        ("interim_results", "true"),
        ("smart_format", "true"),
        ("punctuate", "true"),
        ("endpointing", "200"),
    ]
    if keyterms:
        for term in keyterms[:25]:
            clean = term.strip()
            if clean:
                params.append(("keyterm", clean))

    return f"{DEEPGRAM_WS_ENDPOINT}?{urlencode(params, doseq=True)}"


class TranscriptAccumulator:
    """Pure state accumulator for Deepgram streaming Results messages."""

    def __init__(self) -> None:
        self.committed: list[str] = []
        self.interim: str = ""
        self._last_emitted: str = ""

    def _combined(self) -> str:
        parts = list(self.committed)
        if self.interim:
            parts.append(self.interim)
        return " ".join(parts).strip()

    def update(self, payload: dict) -> str | None:
        if not isinstance(payload, dict):
            return None
        if payload.get("type") != "Results":
            return None

        channel = payload.get("channel")
        if not isinstance(channel, dict):
            return None
        alts = channel.get("alternatives")
        if not isinstance(alts, list) or not alts:
            return None
        first = alts[0]
        if not isinstance(first, dict):
            return None

        transcript = str(first.get("transcript") or "").strip()
        is_final = bool(payload.get("is_final"))

        if is_final:
            if transcript:
                self.committed.append(transcript)
            self.interim = ""
        else:
            self.interim = transcript

        combined = self._combined()
        if combined != self._last_emitted:
            self._last_emitted = combined
            return combined
        return None

    def final_text(self) -> str:
        return self._combined()


class DeepgramStreamSession:
    """Real-time Deepgram Nova-3 WebSocket streaming session with pre-connect PCM buffering."""

    def __init__(
        self,
        api_key: str,
        language: str = "vi",
        model: str = "nova-3",
        sample_rate: int = 16000,
        keyterms: list[str] | None = None,
        on_partial: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._language = language
        self._model = model
        self._sample_rate = sample_rate
        self._keyterms = list(keyterms) if keyterms else []
        self._on_partial = on_partial
        self._on_error = on_error

        self._accumulator = TranscriptAccumulator()
        self._audio_queue: queue.Queue[bytes | None] = queue.Queue(maxsize=400)
        self._cancel_event = threading.Event()
        self._finish_event = threading.Event()
        self._finalized_event = threading.Event()
        self._closed_event = threading.Event()
        self._connected_event = threading.Event()
        self._ws_lock = threading.Lock()
        self._ws = None
        self._worker_thread: threading.Thread | None = None
        self._error_message: str | None = None

    @property
    def error_message(self) -> str | None:
        return self._error_message

    def start(self) -> None:
        if self._worker_thread is not None:
            return
        self._worker_thread = threading.Thread(target=self._run, daemon=True)
        self._worker_thread.start()

    def feed_pcm16(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes or self._cancel_event.is_set() or self._finish_event.is_set():
            return
        try:
            self._audio_queue.put_nowait(pcm_bytes)
        except queue.Full:
            # Drop oldest frame to keep latency low if network stalls briefly
            try:
                self._audio_queue.get_nowait()
                self._audio_queue.put_nowait(pcm_bytes)
            except (queue.Empty, queue.Full):
                pass

    def finish(self, timeout: float = 2.0) -> str:
        self._finish_event.set()
        try:
            self._audio_queue.put_nowait(None)
        except queue.Full:
            pass

        if self._worker_thread is not None:
            self._worker_thread.join(timeout=timeout)
        self._close_ws()
        return self._accumulator.final_text()

    def cancel(self) -> None:
        self._cancel_event.set()
        self._finish_event.set()
        try:
            self._audio_queue.put_nowait(None)
        except queue.Full:
            pass
        self._close_ws()

    def _report_error(self, message: str) -> None:
        self._error_message = message
        if self._on_error is not None and not self._cancel_event.is_set():
            try:
                self._on_error(message)
            except Exception:
                pass

    def _close_ws(self) -> None:
        with self._ws_lock:
            ws = self._ws
            self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _connect_ws(self):
        headers = {"Authorization": f"Token {self._api_key}"}
        url_with_kt = build_deepgram_ws_url(
            language=self._language,
            model=self._model,
            sample_rate=self._sample_rate,
            keyterms=self._keyterms,
        )
        try:
            return connect(
                url_with_kt,
                additional_headers=headers,
                open_timeout=8.0,
                close_timeout=2.0,
                max_size=2 * 1024 * 1024,
            )
        except InvalidStatus as exc:
            status_code = getattr(exc.response, "status_code", None)
            if status_code == 400 and self._keyterms:
                # Retry once without keyterm in case model/language rejects keyterm prompting
                fallback_url = build_deepgram_ws_url(
                    language=self._language,
                    model=self._model,
                    sample_rate=self._sample_rate,
                    keyterms=None,
                )
                return connect(
                    fallback_url,
                    additional_headers=headers,
                    open_timeout=8.0,
                    close_timeout=2.0,
                    max_size=2 * 1024 * 1024,
                )
            raise

    def _run(self) -> None:
        if not self._api_key:
            self._report_error("Chưa có Deepgram API key.")
            self._closed_event.set()
            return

        try:
            ws = self._connect_ws()
        except InvalidStatus as exc:
            code = getattr(exc.response, "status_code", "?")
            if code in (401, 403):
                self._report_error(f"Deepgram API key không hợp lệ ({code}).")
            else:
                self._report_error(f"Không kết nối được Deepgram WebSocket (HTTP {code}).")
            self._closed_event.set()
            return
        except Exception as exc:
            self._report_error(f"Lỗi kết nối Deepgram: {exc}")
            self._closed_event.set()
            return

        if self._cancel_event.is_set():
            try:
                ws.close()
            except Exception:
                pass
            self._closed_event.set()
            return

        with self._ws_lock:
            self._ws = ws
        # Disable Nagle buffering so small 20ms PCM frames flush immediately
        try:
            sock = getattr(ws, "socket", None)
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        self._connected_event.set()

        recv_done = threading.Event()

        def receiver() -> None:
            try:
                for message in ws:
                    if self._cancel_event.is_set():
                        break
                    if not isinstance(message, str):
                        continue
                    try:
                        payload = json.loads(message)
                    except json.JSONDecodeError:
                        continue
                    if payload.get("type") == "Error":
                        err_text = str(payload.get("description") or payload.get("message") or "Deepgram error")
                        self._report_error(err_text)
                        continue
                    updated = self._accumulator.update(payload)
                    if updated is not None and self._on_partial is not None and not self._cancel_event.is_set():
                        try:
                            self._on_partial(updated)
                        except Exception:
                            pass
                    if payload.get("type") == "Results" and payload.get("from_finalize") is True:
                        self._finalized_event.set()
            except ConnectionClosed:
                pass
            except Exception:
                pass
            finally:
                recv_done.set()

        recv_thread = threading.Thread(target=receiver, daemon=True)
        recv_thread.start()

        last_send = time.monotonic()
        try:
            while not self._cancel_event.is_set():
                try:
                    item = self._audio_queue.get(timeout=0.5)
                except queue.Empty:
                    if self._finish_event.is_set():
                        break
                    if time.monotonic() - last_send >= KEEPALIVE_INTERVAL_SEC:
                        try:
                            ws.send(json.dumps({"type": "KeepAlive"}))
                            last_send = time.monotonic()
                        except Exception:
                            break
                    continue

                if item is None:
                    break
                try:
                    ws.send(item)
                    last_send = time.monotonic()
                except ConnectionClosed:
                    break
                except Exception:
                    break

            if not self._cancel_event.is_set():
                # Drain any remaining buffered PCM frames before Finalize/CloseStream
                while True:
                    try:
                        extra = self._audio_queue.get_nowait()
                    except queue.Empty:
                        break
                    if extra is None:
                        continue
                    try:
                        ws.send(extra)
                    except Exception:
                        break

                try:
                    ws.send(json.dumps({"type": "Finalize"}))
                    ws.send(json.dumps({"type": "CloseStream"}))
                except Exception:
                    pass
                # Return immediately once Deepgram acknowledges Finalize (don't wait for Metadata/TCP teardown)
                self._finalized_event.wait(timeout=0.9)
        finally:
            self._close_ws()
            recv_thread.join(timeout=0.5)
            self._closed_event.set()
