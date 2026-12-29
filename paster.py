from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes

import pyperclip

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002

VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_RETURN = 0x0D
VK_INSERT = 0x2D
VK_V = 0x56

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_union",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_union", _INPUT_UNION),
    ]


EXPECTED_INPUT_SIZE = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
assert ctypes.sizeof(INPUT) == EXPECTED_INPUT_SIZE, (
    f"Unexpected sizeof(INPUT): {ctypes.sizeof(INPUT)} != {EXPECTED_INPUT_SIZE}"
)

_IS_WINDOWS = sys.platform == "win32"
if _IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    _user32.SendInput.restype = wintypes.UINT
    _user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    _user32.GetAsyncKeyState.restype = wintypes.SHORT
else:
    _user32 = None


def copy_to_clipboard(text: str, retries: int = 3, delay: float = 0.03) -> None:
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            pyperclip.copy(text)
            return
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(delay)
    if last_exc is not None:
        raise last_exc


def wait_modifiers_released(timeout: float = 0.35) -> None:
    if not _IS_WINDOWS or _user32 is None:
        return
    deadline = time.monotonic() + timeout
    modifiers = (VK_CONTROL, VK_SHIFT, VK_MENU)
    while time.monotonic() < deadline:
        if not any(_user32.GetAsyncKeyState(vk) & 0x8000 for vk in modifiers):
            return
        time.sleep(0.015)


def _make_key_input(vk_code: int, key_up: bool = False) -> INPUT:
    flags = KEYEVENTF_KEYUP if key_up else 0
    return INPUT(
        type=INPUT_KEYBOARD,
        ki=KEYBDINPUT(wVk=vk_code, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0),
    )


def _send_inputs(items: list[INPUT]) -> int:
    if not _IS_WINDOWS or _user32 is None or not items:
        return 0
    arr = (INPUT * len(items))(*items)
    return int(_user32.SendInput(len(items), arr, ctypes.sizeof(INPUT)))


def send_chord(vk_keys: list[int]) -> None:
    if not vk_keys or not _IS_WINDOWS:
        return
    presses = [_make_key_input(vk, key_up=False) for vk in vk_keys]
    releases = [_make_key_input(vk, key_up=True) for vk in reversed(vk_keys)]
    _send_inputs(presses)
    time.sleep(0.015)
    _send_inputs(releases)


def send_enter() -> None:
    send_chord([VK_RETURN])


def paste_text(
    text: str,
    paste_mode: str = "ctrl+v",
    auto_enter: bool = False,
) -> None:
    if not text:
        return

    copy_to_clipboard(text)

    if paste_mode == "clipboard_only":
        return

    wait_modifiers_released(timeout=0.35)
    time.sleep(0.04)

    if paste_mode == "ctrl+shift+v":
        send_chord([VK_CONTROL, VK_SHIFT, VK_V])
    elif paste_mode == "shift+insert":
        send_chord([VK_SHIFT, VK_INSERT])
    else:
        send_chord([VK_CONTROL, VK_V])

    if auto_enter:
        time.sleep(0.08)
        send_enter()
