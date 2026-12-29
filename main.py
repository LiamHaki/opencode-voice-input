from __future__ import annotations

import argparse
import ctypes
import queue
import sys
import threading
import tkinter as tk
from collections import deque
from typing import Callable

import pystray

from config import AppConfig, load_config, save_config
from hotkey import GlobalHotkeyManager
from paster import INPUT, copy_to_clipboard, paste_text
from recorder import AudioRecorder, list_input_devices
from transcriber import GroqTranscriber, TranscriptionError
from ui import OverlayWindow, SettingsDialog, create_tray_image

if sys.platform == "win32":
    import winsound
else:
    winsound = None


def play_beep(freq: int, duration_ms: int, enabled: bool) -> None:
    if not enabled or winsound is None:
        return

    def _run() -> None:
        try:
            winsound.Beep(freq, duration_ms)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


class Speech2TextApp:
    def __init__(self) -> None:
        self.config: AppConfig = load_config()
        self.recorder = AudioRecorder()
        self.transcriber = GroqTranscriber()
        self.history: deque[str] = deque(maxlen=10)
        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._state_lock = threading.Lock()
        self._state = "idle"  # idle | recording | transcribing
        self._reset_timer_id: str | None = None
        self._settings_dialog: SettingsDialog | None = None
        self._quitting = False

        # Hidden root window; UI lives in OverlayWindow and SettingsDialog
        self.root = tk.Tk()
        self.root.withdraw()

        self.overlay = OverlayWindow(
            root=self.root,
            config=self.config,
            on_toggle=self.toggle_recording,
            on_cancel=self.cancel_recording,
            on_open_settings=self.open_settings,
            on_position_changed=self._on_overlay_moved,
        )

        self.hotkeys = GlobalHotkeyManager(
            hotkey=self.config.hotkey,
            mode=self.config.mode,
            on_toggle=self.toggle_recording,
            on_ptt_start=self.start_recording,
            on_ptt_stop=self.stop_and_transcribe,
            on_cancel=self.cancel_recording,
            is_recording=self.is_recording,
        )

        self._tray_icons = {
            "idle": create_tray_image("idle"),
            "recording": create_tray_image("recording"),
            "transcribing": create_tray_image("transcribing"),
            "error": create_tray_image("error"),
        }
        self._tray = self._build_tray()

    def _build_tray(self) -> pystray.Icon:
        menu = pystray.Menu(
            pystray.MenuItem(
                "Bắt đầu / Dừng ghi âm",
                lambda _icon, _item: self._ui_queue.put(("toggle", None)),
                default=True,
            ),
            pystray.MenuItem(
                "Hiện / Ẩn thanh nổi",
                lambda _icon, _item: self._ui_queue.put(("toggle_overlay", None)),
            ),
            pystray.MenuItem(
                "Cài đặt...",
                lambda _icon, _item: self._ui_queue.put(("open_settings", None)),
            ),
            pystray.MenuItem(
                "Copy lại câu gần nhất",
                lambda _icon, _item: self._ui_queue.put(("copy_last", None)),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Thoát",
                lambda _icon, _item: self._ui_queue.put(("quit", None)),
            ),
        )
        return pystray.Icon(
            "speech2text-opencode",
            self._tray_icons["idle"],
            "Speech2Text cho OpenCode",
            menu,
        )

    def _set_tray_state(self, state: str) -> None:
        img = self._tray_icons.get(state, self._tray_icons["idle"])
        try:
            self._tray.icon = img
        except Exception:
            pass

    def is_recording(self) -> bool:
        with self._state_lock:
            return self._state == "recording"

    def toggle_recording(self) -> None:
        with self._state_lock:
            state = self._state
        if state == "idle":
            self.start_recording()
        elif state == "recording":
            self.stop_and_transcribe()

    def start_recording(self) -> None:
        with self._state_lock:
            if self._state != "idle":
                return
            self._state = "recording"

        if not self.config.api_key.strip():
            with self._state_lock:
                self._state = "idle"
            self._ui_queue.put(("error", "Chưa có Groq API key!"))
            self._ui_queue.put(("open_settings", None))
            return

        try:
            self.recorder.start(
                device_index=self.config.device_index,
                on_level=lambda lvl, elapsed: self._ui_queue.put(("level", (lvl, elapsed))),
            )
        except Exception as exc:
            with self._state_lock:
                self._state = "idle"
            self._ui_queue.put(("error", f"Lỗi micro: {exc}"))
            return

        play_beep(880, 70, self.config.beep_enabled)
        self._ui_queue.put(("state", ("recording", "")))

    def cancel_recording(self) -> None:
        with self._state_lock:
            if self._state != "recording":
                return
            self._state = "idle"

        self.recorder.cancel()
        play_beep(440, 90, self.config.beep_enabled)
        self._ui_queue.put(("state", ("idle", "")))

    def stop_and_transcribe(self) -> None:
        with self._state_lock:
            if self._state != "recording":
                return
            self._state = "transcribing"

        play_beep(660, 70, self.config.beep_enabled)
        self._ui_queue.put(("state", ("transcribing", "")))

        threading.Thread(target=self._transcribe_worker, daemon=True).start()

    def _transcribe_worker(self) -> None:
        try:
            result = self.recorder.stop()
            if result.is_too_short:
                self._ui_queue.put(("idle_after_short", "Ghi âm quá ngắn"))
                return
            if result.is_silent:
                self._ui_queue.put(("idle_after_short", "Không nghe thấy giọng nói"))
                return

            text = self.transcriber.transcribe(result.wav_bytes, self.config)
            if not text:
                self._ui_queue.put(("idle_after_short", "Không có nội dung"))
                return

            self.history.appendleft(text)
            paste_text(
                text=text,
                paste_mode=self.config.paste_mode,
                auto_enter=self.config.auto_enter,
            )
            self._ui_queue.put(("done", text))
        except TranscriptionError as exc:
            self._ui_queue.put(("error", str(exc)))
        except Exception as exc:
            self._ui_queue.put(("error", f"Lỗi xử lý: {exc}"))
        finally:
            with self._state_lock:
                self._state = "idle"

    def _cancel_reset_timer(self) -> None:
        if self._reset_timer_id is not None:
            try:
                self.root.after_cancel(self._reset_timer_id)
            except Exception:
                pass
            self._reset_timer_id = None

    def _schedule_idle_reset(self, delay_ms: int = 2500) -> None:
        self._cancel_reset_timer()

        def _reset() -> None:
            self._reset_timer_id = None
            with self._state_lock:
                current = self._state
            if current == "idle":
                self.overlay.set_state("idle")
                self._set_tray_state("idle")

        self._reset_timer_id = self.root.after(delay_ms, _reset)

    def _process_queue(self) -> None:
        if self._quitting:
            return
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break

            if kind == "state":
                state, msg = payload  # type: ignore[misc]
                self._cancel_reset_timer()
                self.overlay.set_state(state, msg)
                self._set_tray_state(state)
            elif kind == "level":
                lvl, elapsed = payload  # type: ignore[misc]
                self.overlay.set_level(lvl, elapsed)
            elif kind == "done":
                self.overlay.set_state("done", str(payload))
                self._set_tray_state("idle")
                self._schedule_idle_reset(2500)
            elif kind == "idle_after_short":
                self.overlay.set_state("idle")
                self._set_tray_state("idle")
            elif kind == "error":
                self.overlay.set_state("error", str(payload))
                self._set_tray_state("error")
                self._schedule_idle_reset(4000)
            elif kind == "toggle":
                self.toggle_recording()
            elif kind == "toggle_overlay":
                self._toggle_overlay()
            elif kind == "open_settings":
                self.open_settings()
            elif kind == "copy_last":
                self._copy_last()
            elif kind == "callback":
                fn: Callable[[], None] = payload  # type: ignore[assignment]
                fn()
            elif kind == "quit":
                self.quit()
                return

        self.root.after(30, self._process_queue)

    def _toggle_overlay(self) -> None:
        new_visible = not self.overlay.is_visible()
        self.config.overlay_visible = new_visible
        self.overlay.set_visible(new_visible)
        try:
            save_config(self.config)
        except OSError:
            pass

    def _on_overlay_moved(self, x: int, y: int) -> None:
        self.config.overlay_x = x
        self.config.overlay_y = y
        try:
            save_config(self.config)
        except OSError:
            pass

    def _copy_last(self) -> None:
        if not self.history:
            self.overlay.set_state("error", "Chưa có câu nào để copy")
            self._schedule_idle_reset(2500)
            return
        try:
            copy_to_clipboard(self.history[0])
            self.overlay.set_state("done", f"Copy: {self.history[0]}")
            self._schedule_idle_reset(2500)
        except Exception as exc:
            self.overlay.set_state("error", f"Lỗi copy: {exc}")
            self._schedule_idle_reset(3000)

    def _test_key_async(self, key: str, callback: Callable[[bool, str], None]) -> None:
        ok, msg = self.transcriber.test_api_key(key)
        self._ui_queue.put(("callback", lambda: callback(ok, msg)))

    def _on_settings_saved(self, updated: AppConfig) -> None:
        self.config = updated
        save_config(self.config)
        self.hotkeys.update_config(self.config.hotkey, self.config.mode)
        self.overlay.refresh_config(self.config)
        self.overlay.set_state("done", "Đã lưu cài đặt")
        self._schedule_idle_reset(2000)

    def open_settings(self) -> None:
        if self._settings_dialog is not None:
            try:
                self._settings_dialog.win.lift()
                self._settings_dialog.win.focus_force()
                return
            except Exception:
                self._settings_dialog = None

        self._settings_dialog = SettingsDialog(
            root=self.root,
            config=self.config,
            history=list(self.history),
            on_save=self._on_settings_saved,
            on_test_key=self._test_key_async,
            on_close=lambda: setattr(self, "_settings_dialog", None),
        )

    def run(self) -> None:
        self.hotkeys.start()
        threading.Thread(target=self._tray.run, daemon=True).start()
        self.root.after(30, self._process_queue)

        if not self.config.api_key.strip():
            self.root.after(200, self.open_settings)

        self.root.mainloop()

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._cancel_reset_timer()
        try:
            self.hotkeys.stop()
        except Exception:
            pass
        try:
            self.recorder.cancel()
        except Exception:
            pass
        try:
            self._tray.stop()
        except Exception:
            pass
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass


def run_self_check() -> int:
    print(f"Python: {sys.version.split()[0]}")
    print(f"Platform: {sys.platform}")
    print(f"Tkinter: {tk.TkVersion}")
    cfg = load_config()
    print(
        f"Config: model={cfg.model}, lang={cfg.language}, hotkey={cfg.hotkey}, "
        f"mode={cfg.mode}, paste={cfg.paste_mode}, api_key_set={bool(cfg.api_key)}"
    )
    print(f"Win32 INPUT sizeof: {ctypes.sizeof(INPUT)} bytes")
    devices = list_input_devices()
    print(f"Audio input devices: {len(devices)}")
    for idx, name in devices[:10]:
        print(f"  [{idx}] {name}")
    print("CHECK OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Speech2Text voice dictation tool for OpenCode")
    parser.add_argument("--check", action="store_true", help="Run environment smoke check and exit")
    args = parser.parse_args()

    if args.check:
        return run_self_check()

    app = Speech2TextApp()
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
