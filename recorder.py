from __future__ import annotations

import io
import threading
import time
import wave
from dataclasses import dataclass
from typing import Callable

import numpy as np
import sounddevice as sd

SAMPLE_RATE = 16000
CHANNELS = 1
DTYPE = "int16"
MIN_DURATION_SEC = 0.35
MIN_RMS = 80.0


@dataclass
class RecordingResult:
    wav_bytes: bytes
    duration_sec: float
    rms: float
    sample_count: int
    is_too_short: bool
    is_silent: bool

    @property
    def is_usable(self) -> bool:
        return not self.is_too_short and not self.is_silent and len(self.wav_bytes) > 0


def list_input_devices() -> list[tuple[int, str]]:
    """Return available Windows audio input devices as (index, name) pairs."""
    devices: list[tuple[int, str]] = []
    for idx, dev in enumerate(sd.query_devices()):
        if dev.get("max_input_channels", 0) > 0:
            name = str(dev.get("name", f"Microphone {idx}")).strip()
            devices.append((idx, name))
    return devices


def select_best_input_device(device_index: int | None = None) -> tuple[int | None, int]:
    """Pick the lowest-latency input device (preferring Windows WASAPI) and native sample rate."""
    try:
        if device_index is not None:
            info = sd.query_devices(device_index)
            rate = int(round(float(info.get("default_samplerate") or SAMPLE_RATE)))
            return device_index, rate if rate >= 8000 else SAMPLE_RATE

        hostapis = sd.query_hostapis()
        for api in hostapis:
            if "WASAPI" in str(api.get("name", "")).upper():
                default_idx = int(api.get("default_input_device", -1))
                if default_idx >= 0:
                    info = sd.query_devices(default_idx)
                    if info.get("max_input_channels", 0) > 0:
                        rate = int(round(float(info.get("default_samplerate") or SAMPLE_RATE)))
                        return default_idx, rate if rate >= 8000 else SAMPLE_RATE
    except Exception:
        pass
    return device_index, SAMPLE_RATE


def downsample_to_16k(samples: np.ndarray, src_rate: int) -> np.ndarray:
    """Cleanly downsample mono PCM int16 audio from src_rate to 16000 Hz."""
    arr = np.asarray(samples, dtype=np.int16)
    if arr.ndim > 1:
        arr = arr[:, 0]
    if arr.size == 0 or src_rate == SAMPLE_RATE:
        return np.ascontiguousarray(arr)

    if src_rate == SAMPLE_RATE * 3:  # 48000 Hz -> exact 3:1 block-average decimation
        usable = (arr.size // 3) * 3
        if usable == 0:
            return np.zeros(0, dtype=np.int16)
        decimated = arr[:usable].reshape(-1, 3).astype(np.float32).mean(axis=1)
        return np.clip(np.rint(decimated), -32768, 32767).astype(np.int16)

    if src_rate <= 0:
        return np.ascontiguousarray(arr)

    out_len = max(1, int(round(arr.size * (SAMPLE_RATE / float(src_rate)))))
    x_old = np.linspace(0.0, 1.0, num=arr.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
    interp = np.interp(x_new, x_old, arr.astype(np.float32))
    return np.clip(np.rint(interp), -32768, 32767).astype(np.int16)


def normalize_audio_gain(
    samples: np.ndarray,
    target_rms: float = 2800.0,
    max_gain: float = 8.0,
) -> np.ndarray:
    """Boost quiet microphone recordings safely without amplifying silence or clipping."""
    arr = np.asarray(samples, dtype=np.int16)
    if arr.size == 0:
        return arr
    rms = calculate_rms(arr)
    if rms < MIN_RMS or rms >= target_rms:
        return arr
    peak = float(np.max(np.abs(arr.astype(np.int32))))
    if peak <= 0.0:
        return arr
    gain = min(max_gain, target_rms / rms, 30000.0 / peak)
    if gain <= 1.05:
        return arr
    boosted = arr.astype(np.float32) * gain
    return np.clip(np.rint(boosted), -32768, 32767).astype(np.int16)


class StreamingAudioProcessor:
    """Per-frame DC offset removal and smooth AGC for quiet microphones."""

    def __init__(
        self,
        target_rms: float = 3800.0,
        noise_gate_rms: float = 85.0,
        max_gain: float = 12.0,
        attack: float = 0.35,
        release: float = 0.06,
    ) -> None:
        self.target_rms = target_rms
        self.noise_gate_rms = noise_gate_rms
        self.max_gain = max_gain
        self.attack = attack
        self.release = release
        self._gain = 1.0

    def process(self, samples: np.ndarray) -> np.ndarray:
        arr = np.asarray(samples, dtype=np.float32)
        if arr.ndim > 1:
            arr = arr[:, 0]
        if arr.size == 0:
            return np.zeros(0, dtype=np.int16)

        # Remove DC offset
        arr = arr - float(np.mean(arr))
        rms = float(np.sqrt(np.mean(arr * arr)))

        if rms >= self.noise_gate_rms:
            desired_gain = min(self.max_gain, self.target_rms / max(rms, 1.0))
            rate = self.attack if desired_gain < self._gain else self.release
            self._gain += (desired_gain - self._gain) * rate
        else:
            # Gently relax gain toward 1.0 during silence so background noise stays quiet
            self._gain += (1.0 - self._gain) * self.release

        boosted = arr * self._gain
        peak = float(np.max(np.abs(boosted)))
        if peak > 30000.0:
            boosted = boosted * (30000.0 / peak)
            self._gain = max(1.0, self._gain * (30000.0 / peak))

        return np.clip(np.rint(boosted), -32768, 32767).astype(np.int16)


def calculate_rms(samples: np.ndarray) -> float:
    if samples.size == 0:
        return 0.0
    data = samples.astype(np.float64, copy=False)
    return float(np.sqrt(np.mean(data * data)))


def encode_wav_bytes(samples: np.ndarray, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Encode 1D/2D int16 PCM numpy samples into in-memory mono 16-bit WAV bytes."""
    arr = np.asarray(samples, dtype=np.int16)
    if arr.ndim > 1:
        arr = arr[:, 0]
    arr = np.ascontiguousarray(arr)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(2)  # 16-bit PCM
        wf.setframerate(sample_rate)
        wf.writeframes(arr.tobytes())
    return buf.getvalue()


class AudioRecorder:
    """Thread-safe microphone recorder outputting 16kHz mono WAV bytes."""

    def __init__(self, sample_rate: int = SAMPLE_RATE, channels: int = CHANNELS) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self._lock = threading.Lock()
        self._stream: sd.InputStream | None = None
        self._chunks: list[np.ndarray] = []
        self._start_time: float = 0.0
        self._on_level: Callable[[float, float], None] | None = None
        self._recording = False

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._recording

    def start(
        self,
        device_index: int | None = None,
        on_level: Callable[[float, float], None] | None = None,
    ) -> None:
        with self._lock:
            if self._recording:
                return
            self._chunks = []
            self._on_level = on_level
            self._start_time = time.monotonic()

            stream = sd.InputStream(
                samplerate=self.sample_rate,
                channels=self.channels,
                dtype=DTYPE,
                device=device_index,
                blocksize=1024,
                callback=self._audio_callback,
            )
            self._stream = stream
            self._recording = True

        try:
            stream.start()
        except Exception:
            with self._lock:
                self._recording = False
                self._stream = None
                self._chunks = []
            raise

    def _audio_callback(self, indata: np.ndarray, frames: int, time_info, status) -> None:
        chunk = indata[:, 0].copy() if indata.ndim > 1 else indata.copy()
        with self._lock:
            if not self._recording:
                return
            self._chunks.append(chunk)
            callback = self._on_level
            elapsed = time.monotonic() - self._start_time

        if callback is not None:
            rms = calculate_rms(chunk)
            normalized = min(1.0, rms / 3500.0)
            try:
                callback(normalized, elapsed)
            except Exception:
                pass

    def stop(self) -> RecordingResult:
        with self._lock:
            stream = self._stream
            self._stream = None
            self._recording = False
            chunks = self._chunks
            self._chunks = []
            self._on_level = None

        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()

        if not chunks:
            return RecordingResult(
                wav_bytes=b"",
                duration_sec=0.0,
                rms=0.0,
                sample_count=0,
                is_too_short=True,
                is_silent=True,
            )

        samples = np.concatenate(chunks, axis=0).astype(np.int16, copy=False)
        sample_count = int(samples.size)
        duration_sec = sample_count / float(self.sample_rate)
        rms = calculate_rms(samples)
        is_too_short = duration_sec < MIN_DURATION_SEC
        is_silent = rms < MIN_RMS
        wav_bytes = b"" if (is_too_short or is_silent) else encode_wav_bytes(samples, self.sample_rate)

        return RecordingResult(
            wav_bytes=wav_bytes,
            duration_sec=duration_sec,
            rms=rms,
            sample_count=sample_count,
            is_too_short=is_too_short,
            is_silent=is_silent,
        )

    def cancel(self) -> None:
        with self._lock:
            stream = self._stream
            self._stream = None
            self._recording = False
            self._chunks = []
            self._on_level = None

        if stream is not None:
            try:
                stream.abort()
            except Exception:
                pass
            finally:
                stream.close()
