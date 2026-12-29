from __future__ import annotations

import threading
from typing import Callable

from pynput import keyboard

# Windows virtual-key codes
_VK_MAP = {
    0x1B: "esc",       # VK_ESCAPE
    0x20: "space",     # VK_SPACE
    0x77: "f8",        # VK_F8
    0x78: "f9",        # VK_F9
    0x10: "shift",     # VK_SHIFT
    0xA0: "shift",     # VK_LSHIFT
    0xA1: "shift",     # VK_RSHIFT
    0x11: "ctrl",      # VK_CONTROL
    0xA2: "ctrl",      # VK_LCONTROL
    0xA3: "ctrl",      # VK_RCONTROL
    0x12: "alt",       # VK_MENU
    0xA4: "alt",       # VK_LMENU
    0xA5: "right_alt", # VK_RMENU
}

_MODIFIER_ALIASES = {
    "alt": ("alt", "right_alt"),
}


def parse_hotkey_spec(hotkey: str) -> tuple[str, ...]:
    parts = [p.strip().lower() for p in (hotkey or "").split("+") if p.strip()]
    return tuple(parts) if parts else ("ctrl", "alt", "space")


def normalize_pynput_key(key) -> str | None:
    """Normalize a pynput Key or KeyCode to a canonical key name."""
    if key is None:
        return None

    # Special Key enum checks first
    if key in (keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r):
        return "ctrl"
    if key in (keyboard.Key.shift, keyboard.Key.shift_l, keyboard.Key.shift_r):
        return "shift"
    if key in (keyboard.Key.alt_r, keyboard.Key.alt_gr):
        return "right_alt"
    if key in (keyboard.Key.alt, keyboard.Key.alt_l):
        return "alt"
    if key == keyboard.Key.space:
        return "space"
    if key == keyboard.Key.f8:
        return "f8"
    if key == keyboard.Key.f9:
        return "f9"
    if key == keyboard.Key.esc:
        return "esc"

    vk = getattr(key, "vk", None)
    if vk in _VK_MAP:
        return _VK_MAP[vk]

    return None


class HotkeyMatcher:
    """Pure, testable state machine for toggle, push-to-talk, and Esc cancel."""

    def __init__(
        self,
        hotkey: str = "ctrl+alt+space",
        mode: str = "toggle",
        is_recording: Callable[[], bool] | None = None,
    ) -> None:
        self._hotkey_spec: tuple[str, ...] = parse_hotkey_spec(hotkey)
        self._mode: str = mode if mode in ("toggle", "push_to_talk") else "toggle"
        self._is_recording = is_recording or (lambda: False)
        self._pressed: set[str] = set()
        self._combo_active = False

    def configure(self, hotkey: str, mode: str) -> None:
        self._hotkey_spec = parse_hotkey_spec(hotkey)
        self._mode = mode if mode in ("toggle", "push_to_talk") else "toggle"
        self._pressed.clear()
        self._combo_active = False

    def _matches(self) -> bool:
        for required in self._hotkey_spec:
            accepted = _MODIFIER_ALIASES.get(required, (required,))
            if not any(name in self._pressed for name in accepted):
                return False
        return True

    def on_key_down(self, key_name: str | None) -> str | None:
        if not key_name:
            return None

        if key_name == "esc" and self._is_recording():
            return "cancel"

        self._pressed.add(key_name)

        if self._matches():
            if self._combo_active:
                return None  # Ignore OS key-repeat while held
            self._combo_active = True
            return "ptt_start" if self._mode == "push_to_talk" else "toggle"

        return None

    def on_key_up(self, key_name: str | None) -> str | None:
        if not key_name:
            return None

        self._pressed.discard(key_name)
        if key_name == "right_alt":
            self._pressed.discard("alt")

        if self._combo_active and not self._matches():
            self._combo_active = False
            if self._mode == "push_to_talk":
                return "ptt_stop"

        return None


class GlobalHotkeyManager:
    """Global Windows keyboard hook listener backed by pynput."""

    def __init__(
        self,
        hotkey: str,
        mode: str,
        on_toggle: Callable[[], None],
        on_ptt_start: Callable[[], None],
        on_ptt_stop: Callable[[], None],
        on_cancel: Callable[[], None],
        is_recording: Callable[[], bool],
    ) -> None:
        self._lock = threading.Lock()
        self._matcher = HotkeyMatcher(hotkey=hotkey, mode=mode, is_recording=is_recording)
        self._on_toggle = on_toggle
        self._on_ptt_start = on_ptt_start
        self._on_ptt_stop = on_ptt_stop
        self._on_cancel = on_cancel
        self._listener: keyboard.Listener | None = None

    def start(self) -> None:
        with self._lock:
            if self._listener is not None:
                return
            self._listener = keyboard.Listener(
                on_press=self._handle_press,
                on_release=self._handle_release,
            )
            self._listener.start()

    def stop(self) -> None:
        with self._lock:
            listener = self._listener
            self._listener = None
        if listener is not None:
            listener.stop()

    def update_config(self, hotkey: str, mode: str) -> None:
        with self._lock:
            self._matcher.configure(hotkey, mode)

    def _dispatch(self, action: str | None) -> None:
        if action == "toggle":
            self._on_toggle()
        elif action == "ptt_start":
            self._on_ptt_start()
        elif action == "ptt_stop":
            self._on_ptt_stop()
        elif action == "cancel":
            self._on_cancel()

    def _handle_press(self, key) -> None:
        name = normalize_pynput_key(key)
        if not name:
            return
        with self._lock:
            action = self._matcher.on_key_down(name)
        if action:
            self._dispatch(action)

    def _handle_release(self, key) -> None:
        name = normalize_pynput_key(key)
        if not name:
            return
        with self._lock:
            action = self._matcher.on_key_up(name)
        if action:
            self._dispatch(action)
