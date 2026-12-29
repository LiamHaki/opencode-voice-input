from __future__ import annotations

import ctypes
import sys
import threading
import tkinter as tk
import webbrowser
from ctypes import wintypes
from tkinter import ttk
from typing import Callable

from PIL import Image, ImageDraw

from config import (
    HOTKEY_OPTIONS,
    LANGUAGE_OPTIONS,
    MODEL_OPTIONS,
    PASTE_MODE_OPTIONS,
    AppConfig,
)
from paster import copy_to_clipboard
from recorder import list_input_devices

# Win32 window style constants for non-focus-stealing overlay
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.GetParent.argtypes = (wintypes.HWND,)
    _user32.GetParent.restype = wintypes.HWND
    _user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
    _user32.GetWindowLongW.restype = wintypes.LONG
    _user32.SetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.LONG)
    _user32.SetWindowLongW.restype = wintypes.LONG
    _user32.SetWindowPos.argtypes = (
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    )
    _user32.SetWindowPos.restype = wintypes.BOOL
else:
    _user32 = None

# Palette
BG_DARK = "#18181b"
BG_CARD = "#202024"
BG_INPUT = "#27272a"
BORDER = "#3f3f46"
TEXT_PRIMARY = "#f4f4f5"
TEXT_MUTED = "#a1a1aa"
ACCENT_RED = "#ef4444"
ACCENT_GREEN = "#22c55e"
ACCENT_AMBER = "#f59e0b"
ACCENT_CYAN = "#38bdf8"


def apply_noactivate_style(window: tk.Misc) -> None:
    """Apply WS_EX_NOACTIVATE and WS_EX_TOOLWINDOW so the pill never steals focus."""
    if sys.platform != "win32" or _user32 is None:
        return
    try:
        window.update_idletasks()
        child_hwnd = window.winfo_id()
        hwnd = _user32.GetParent(child_hwnd) or child_hwnd
        style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        new_style = style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
        _user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
    except Exception:
        pass


def hotkey_label(hotkey: str) -> str:
    for code, label in HOTKEY_OPTIONS:
        if code == hotkey:
            return label.replace(" + ", "+")
    return hotkey


def create_tray_image(state: str = "idle") -> Image.Image:
    """Draw a clean 64x64 system tray microphone icon."""
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    bg_color = {
        "idle": (63, 63, 70, 255),
        "recording": (239, 68, 68, 255),
        "transcribing": (56, 189, 248, 255),
        "error": (185, 28, 28, 255),
    }.get(state, (63, 63, 70, 255))

    ring_color = {
        "idle": (113, 113, 122, 255),
        "recording": (254, 202, 202, 255),
        "transcribing": (186, 230, 253, 255),
        "error": (252, 165, 165, 255),
    }.get(state, (113, 113, 122, 255))

    draw.ellipse((4, 4, 60, 60), fill=bg_color, outline=ring_color, width=3)

    # White mic silhouette
    fg = (255, 255, 255, 255)
    draw.rounded_rectangle((25, 15, 39, 36), radius=7, fill=fg)
    draw.arc((19, 23, 45, 43), start=0, end=180, fill=fg, width=3)
    draw.line((32, 43, 32, 49), fill=fg, width=3)
    draw.line((25, 49, 39, 49), fill=fg, width=3)

    return img


class OverlayWindow:
    """Compact draggable floating pill that never steals focus from OpenCode."""

    def __init__(
        self,
        root: tk.Tk,
        config: AppConfig,
        on_toggle: Callable[[], None],
        on_cancel: Callable[[], None],
        on_open_settings: Callable[[], None],
        on_position_changed: Callable[[int, int], None],
    ) -> None:
        self._root = root
        self._config = config
        self._on_toggle = on_toggle
        self._on_cancel = on_cancel
        self._on_open_settings = on_open_settings
        self._on_position_changed = on_position_changed

        self._drag_origin_x = 0
        self._drag_origin_y = 0
        self._win_origin_x = 0
        self._win_origin_y = 0
        self._drag_moved = False
        self._state = "idle"

        self.win = tk.Toplevel(root)
        self.win.title("Speech2Text Overlay")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=BORDER)

        self._outer = tk.Frame(self.win, bg=BG_DARK, padx=10, pady=6)
        self._outer.pack(fill="both", expand=True, padx=1, pady=1)

        # Status dot / mic button
        self._dot = tk.Canvas(
            self._outer, width=12, height=12, bg=BG_DARK, highlightthickness=0, cursor="hand2"
        )
        self._dot_id = self._dot.create_oval(2, 2, 10, 10, fill=ACCENT_CYAN, outline="")
        self._dot.pack(side="left", padx=(0, 6))

        # Main label
        self._label = tk.Label(
            self._outer,
            text=self._idle_text(),
            bg=BG_DARK,
            fg=TEXT_PRIMARY,
            font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        )
        self._label.pack(side="left")

        # Live level meter (shown only while recording)
        self._meter = tk.Canvas(
            self._outer, width=56, height=10, bg="#27272a", highlightthickness=0
        )
        self._meter_bar = self._meter.create_rectangle(0, 0, 0, 10, fill=ACCENT_RED, outline="")

        # Timer label (shown only while recording)
        self._timer = tk.Label(
            self._outer,
            text="0:00",
            bg=BG_DARK,
            fg=TEXT_MUTED,
            font=("Consolas", 9),
        )

        # Cancel button (shown only while recording)
        self._cancel_btn = tk.Label(
            self._outer,
            text="✕",
            bg=BG_DARK,
            fg=TEXT_MUTED,
            font=("Segoe UI", 9, "bold"),
            padx=5,
            cursor="hand2",
        )
        self._cancel_btn.bind("<Button-1>", lambda _e: self._on_cancel())
        self._cancel_btn.bind("<Enter>", lambda _e: self._cancel_btn.configure(fg=ACCENT_RED))
        self._cancel_btn.bind("<Leave>", lambda _e: self._cancel_btn.configure(fg=TEXT_MUTED))

        # Settings button (shown in idle/done/error)
        self._settings_btn = tk.Label(
            self._outer,
            text="⚙",
            bg=BG_DARK,
            fg=TEXT_MUTED,
            font=("Segoe UI", 10),
            padx=5,
            cursor="hand2",
        )
        self._settings_btn.pack(side="left", padx=(6, 0))
        self._settings_btn.bind("<Button-1>", lambda _e: self._on_open_settings())
        self._settings_btn.bind("<Enter>", lambda _e: self._settings_btn.configure(fg=TEXT_PRIMARY))
        self._settings_btn.bind("<Leave>", lambda _e: self._settings_btn.configure(fg=TEXT_MUTED))

        # Bind drag + click on background/dot/label
        for widget in (self._outer, self._dot, self._label):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._on_drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)

        self._restore_position()
        apply_noactivate_style(self.win)
        if not config.overlay_visible:
            self.win.withdraw()

    def _idle_text(self) -> str:
        return f"Mic • {hotkey_label(self._config.hotkey)}"

    def _restore_position(self) -> None:
        self.win.update_idletasks()
        w = max(self.win.winfo_reqwidth(), 160)
        h = max(self.win.winfo_reqheight(), 30)
        sw = self.win.winfo_screenwidth()
        sh = self.win.winfo_screenheight()

        if self._config.overlay_x is not None and self._config.overlay_y is not None:
            x = min(max(0, int(self._config.overlay_x)), max(0, sw - w))
            y = min(max(0, int(self._config.overlay_y)), max(0, sh - h))
        else:
            x = (sw - w) // 2
            y = max(0, sh - h - 64)
        self.win.geometry(f"+{x}+{y}")

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_origin_x = event.x_root
        self._drag_origin_y = event.y_root
        self._win_origin_x = self.win.winfo_x()
        self._win_origin_y = self.win.winfo_y()
        self._drag_moved = False

    def _on_drag(self, event: tk.Event) -> None:
        dx = event.x_root - self._drag_origin_x
        dy = event.y_root - self._drag_origin_y
        if abs(dx) > 4 or abs(dy) > 4:
            self._drag_moved = True
        if self._drag_moved:
            nx = self._win_origin_x + dx
            ny = self._win_origin_y + dy
            self.win.geometry(f"+{nx}+{ny}")

    def _end_drag(self, _event: tk.Event) -> None:
        if self._drag_moved:
            self._on_position_changed(self.win.winfo_x(), self.win.winfo_y())
        else:
            if self._state in ("idle", "recording", "done", "error"):
                self._on_toggle()

    def set_visible(self, visible: bool) -> None:
        if visible:
            self.win.deiconify()
            self.win.attributes("-topmost", True)
            apply_noactivate_style(self.win)
        else:
            self.win.withdraw()

    def is_visible(self) -> bool:
        return bool(self.win.winfo_viewable())

    def refresh_config(self, config: AppConfig) -> None:
        self._config = config
        if self._state == "idle":
            self.set_state("idle")

    def set_level(self, level: float, elapsed_sec: float) -> None:
        if self._state != "recording":
            return
        clamped = max(0.0, min(1.0, level))
        width = int(clamped * 56)
        self._meter.coords(self._meter_bar, 0, 0, width, 10)
        secs = max(0, int(elapsed_sec))
        self._timer.configure(text=f"{secs // 60}:{secs % 60:02d}")

    def set_state(self, state: str, message: str = "") -> None:
        self._state = state

        # Reset conditional widgets
        self._meter.pack_forget()
        self._timer.pack_forget()
        self._cancel_btn.pack_forget()
        self._settings_btn.pack_forget()

        if state == "recording":
            self.win.configure(bg=ACCENT_RED)
            self._dot.itemconfig(self._dot_id, fill=ACCENT_RED)
            self._label.configure(text="Đang nghe", fg=TEXT_PRIMARY)
            self._meter.coords(self._meter_bar, 0, 0, 4, 10)
            self._meter.pack(side="left", padx=(8, 6))
            self._timer.configure(text="0:00")
            self._timer.pack(side="left", padx=(0, 4))
            self._cancel_btn.pack(side="left")
        elif state == "transcribing":
            self.win.configure(bg=ACCENT_CYAN)
            self._dot.itemconfig(self._dot_id, fill=ACCENT_AMBER)
            self._label.configure(text="Đang xử lý...", fg=ACCENT_CYAN)
        elif state == "done":
            self.win.configure(bg=ACCENT_GREEN)
            self._dot.itemconfig(self._dot_id, fill=ACCENT_GREEN)
            preview = message.replace("\n", " ").strip()
            if len(preview) > 28:
                preview = preview[:27] + "…"
            self._label.configure(text=f"✓ {preview}" if preview else "✓ Xong", fg=ACCENT_GREEN)
            self._settings_btn.pack(side="left", padx=(6, 0))
        elif state == "error":
            self.win.configure(bg=ACCENT_RED)
            self._dot.itemconfig(self._dot_id, fill=ACCENT_RED)
            short = message.strip()
            if len(short) > 40:
                short = short[:39] + "…"
            self._label.configure(text=short or "Có lỗi xảy ra", fg="#fca5a5")
            self._settings_btn.pack(side="left", padx=(6, 0))
        else:
            self.win.configure(bg=BORDER)
            self._dot.itemconfig(self._dot_id, fill=ACCENT_CYAN)
            self._label.configure(text=self._idle_text(), fg=TEXT_PRIMARY)
            self._settings_btn.pack(side="left", padx=(6, 0))

        self.win.update_idletasks()


class SettingsDialog:
    """Normal focusable Settings & History dialog."""

    def __init__(
        self,
        root: tk.Tk,
        config: AppConfig,
        history: list[str],
        on_save: Callable[[AppConfig], None],
        on_test_key: Callable[[str, Callable[[bool, str], None]], None],
        on_close: Callable[[], None],
    ) -> None:
        self._config = config
        self._history = list(history)
        self._on_save = on_save
        self._on_test_key = on_test_key
        self._on_close = on_close
        self._show_key = False

        self.win = tk.Toplevel(root)
        self.win.title("Cài đặt — Speech2Text cho OpenCode")
        self.win.configure(bg=BG_DARK)
        self.win.resizable(False, False)
        self.win.protocol("WM_DELETE_WINDOW", self._close)

        self._style = ttk.Style(self.win)
        try:
            self._style.theme_use("clam")
        except Exception:
            pass
        self._style.configure("Dark.TCombobox", fieldbackground=BG_INPUT, background=BG_INPUT, foreground=TEXT_PRIMARY)

        container = tk.Frame(self.win, bg=BG_DARK, padx=16, pady=14)
        container.pack(fill="both", expand=True)

        # Header
        tk.Label(
            container,
            text="Speech2Text cho OpenCode (Groq Whisper Free)",
            bg=BG_DARK,
            fg=TEXT_PRIMARY,
            font=("Segoe UI", 12, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 8))

        # --- Groq API Key Section ---
        api_frame = tk.LabelFrame(
            container,
            text=" Groq API Key ",
            bg=BG_CARD,
            fg=ACCENT_CYAN,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=8,
            bd=1,
            relief="solid",
            highlightbackground=BORDER,
        )
        api_frame.pack(fill="x", pady=(0, 10))

        key_row = tk.Frame(api_frame, bg=BG_CARD)
        key_row.pack(fill="x")

        self._api_key_var = tk.StringVar(value=config.api_key)
        self._api_entry = tk.Entry(
            key_row,
            textvariable=self._api_key_var,
            show="•",
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            insertbackground=TEXT_PRIMARY,
            relief="flat",
            font=("Consolas", 9),
        )
        self._api_entry.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 6))

        self._toggle_btn = tk.Button(
            key_row,
            text="Hiện",
            width=6,
            command=self._toggle_key_visibility,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            activebackground=BORDER,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            cursor="hand2",
        )
        self._toggle_btn.pack(side="left", padx=(0, 6))

        self._test_btn = tk.Button(
            key_row,
            text="Kiểm tra Key",
            width=12,
            command=self._run_key_test,
            bg="#0284c7",
            fg="#ffffff",
            activebackground="#0369a1",
            activeforeground="#ffffff",
            relief="flat",
            cursor="hand2",
        )
        self._test_btn.pack(side="left")

        hint_row = tk.Frame(api_frame, bg=BG_CARD)
        hint_row.pack(fill="x", pady=(6, 0))
        tk.Label(
            hint_row,
            text="Lấy API key miễn phí (không cần thẻ):",
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Segoe UI", 8),
        ).pack(side="left")
        link = tk.Label(
            hint_row,
            text="https://console.groq.com/keys",
            bg=BG_CARD,
            fg=ACCENT_CYAN,
            font=("Segoe UI", 8, "underline"),
            cursor="hand2",
        )
        link.pack(side="left", padx=(4, 0))
        link.bind("<Button-1>", lambda _e: webbrowser.open("https://console.groq.com/keys"))

        self._key_status = tk.Label(
            api_frame,
            text="",
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Segoe UI", 8),
            anchor="w",
        )
        self._key_status.pack(fill="x", pady=(4, 0))

        # --- Recognition & Audio Section ---
        rec_frame = tk.LabelFrame(
            container,
            text=" Nhận diện giọng nói & Micro ",
            bg=BG_CARD,
            fg=ACCENT_CYAN,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=8,
            bd=1,
            relief="solid",
        )
        rec_frame.pack(fill="x", pady=(0, 10))
        rec_frame.columnconfigure(1, weight=1)

        # Model
        tk.Label(rec_frame, text="Model:", bg=BG_CARD, fg=TEXT_PRIMARY, font=("Segoe UI", 9)).grid(
            row=0, column=0, sticky="w", pady=3, padx=(0, 8)
        )
        self._model_labels = {k: label for k, label in MODEL_OPTIONS}
        self._model_by_label = {label: k for k, label in MODEL_OPTIONS}
        self._model_var = tk.StringVar(value=self._model_labels.get(config.model, MODEL_OPTIONS[0][1]))
        ttk.Combobox(
            rec_frame,
            textvariable=self._model_var,
            values=[l for _, l in MODEL_OPTIONS],
            state="readonly",
            width=44,
        ).grid(row=0, column=1, sticky="ew", pady=3)

        # Language
        tk.Label(rec_frame, text="Ngôn ngữ:", bg=BG_CARD, fg=TEXT_PRIMARY, font=("Segoe UI", 9)).grid(
            row=1, column=0, sticky="w", pady=3, padx=(0, 8)
        )
        self._lang_labels = {k: label for k, label in LANGUAGE_OPTIONS}
        self._lang_by_label = {label: k for k, label in LANGUAGE_OPTIONS}
        self._lang_var = tk.StringVar(value=self._lang_labels.get(config.language, LANGUAGE_OPTIONS[0][1]))
        ttk.Combobox(
            rec_frame,
            textvariable=self._lang_var,
            values=[l for _, l in LANGUAGE_OPTIONS],
            state="readonly",
        ).grid(row=1, column=1, sticky="ew", pady=3)

        # Microphone
        tk.Label(rec_frame, text="Microphone:", bg=BG_CARD, fg=TEXT_PRIMARY, font=("Segoe UI", 9)).grid(
            row=2, column=0, sticky="w", pady=3, padx=(0, 8)
        )
        self._device_by_label: dict[str, int | None] = {"Mặc định hệ thống": None}
        selected_dev_label = "Mặc định hệ thống"
        try:
            devices = list_input_devices()
        except Exception:
            devices = []
        for idx, name in devices:
            label = f"[{idx}] {name}"
            self._device_by_label[label] = idx
            if config.device_index == idx:
                selected_dev_label = label
        self._device_var = tk.StringVar(value=selected_dev_label)
        ttk.Combobox(
            rec_frame,
            textvariable=self._device_var,
            values=list(self._device_by_label.keys()),
            state="readonly",
        ).grid(row=2, column=1, sticky="ew", pady=3)

        # Prompt hints
        tk.Label(rec_frame, text="Từ khóa gợi ý:", bg=BG_CARD, fg=TEXT_PRIMARY, font=("Segoe UI", 9)).grid(
            row=3, column=0, sticky="w", pady=3, padx=(0, 8)
        )
        self._prompt_var = tk.StringVar(value=config.prompt)
        tk.Entry(
            rec_frame,
            textvariable=self._prompt_var,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            insertbackground=TEXT_PRIMARY,
            relief="flat",
            font=("Segoe UI", 9),
        ).grid(row=3, column=1, sticky="ew", pady=3, ipady=3)

        # --- Hotkey & Paste Section ---
        hk_frame = tk.LabelFrame(
            container,
            text=" Phím tắt & Dán vào OpenCode ",
            bg=BG_CARD,
            fg=ACCENT_CYAN,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=8,
            bd=1,
            relief="solid",
        )
        hk_frame.pack(fill="x", pady=(0, 10))
        hk_frame.columnconfigure(1, weight=1)

        tk.Label(hk_frame, text="Phím tắt:", bg=BG_CARD, fg=TEXT_PRIMARY, font=("Segoe UI", 9)).grid(
            row=0, column=0, sticky="w", pady=3, padx=(0, 8)
        )
        self._hotkey_labels = {k: label for k, label in HOTKEY_OPTIONS}
        self._hotkey_by_label = {label: k for k, label in HOTKEY_OPTIONS}
        self._hotkey_var = tk.StringVar(value=self._hotkey_labels.get(config.hotkey, HOTKEY_OPTIONS[0][1]))
        ttk.Combobox(
            hk_frame,
            textvariable=self._hotkey_var,
            values=[l for _, l in HOTKEY_OPTIONS],
            state="readonly",
        ).grid(row=0, column=1, sticky="ew", pady=3)

        tk.Label(hk_frame, text="Chế độ:", bg=BG_CARD, fg=TEXT_PRIMARY, font=("Segoe UI", 9)).grid(
            row=1, column=0, sticky="w", pady=3, padx=(0, 8)
        )
        mode_row = tk.Frame(hk_frame, bg=BG_CARD)
        mode_row.grid(row=1, column=1, sticky="w", pady=3)
        self._mode_var = tk.StringVar(value=config.mode)
        tk.Radiobutton(
            mode_row,
            text="Nhấn bật/tắt (Toggle)",
            variable=self._mode_var,
            value="toggle",
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
        ).pack(side="left", padx=(0, 14))
        tk.Radiobutton(
            mode_row,
            text="Giữ để nói (Push-to-Talk)",
            variable=self._mode_var,
            value="push_to_talk",
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
        ).pack(side="left")

        tk.Label(hk_frame, text="Cách dán:", bg=BG_CARD, fg=TEXT_PRIMARY, font=("Segoe UI", 9)).grid(
            row=2, column=0, sticky="w", pady=3, padx=(0, 8)
        )
        self._paste_labels = {k: label for k, label in PASTE_MODE_OPTIONS}
        self._paste_by_label = {label: k for k, label in PASTE_MODE_OPTIONS}
        self._paste_var = tk.StringVar(value=self._paste_labels.get(config.paste_mode, PASTE_MODE_OPTIONS[0][1]))
        ttk.Combobox(
            hk_frame,
            textvariable=self._paste_var,
            values=[l for _, l in PASTE_MODE_OPTIONS],
            state="readonly",
        ).grid(row=2, column=1, sticky="ew", pady=3)

        opts_row = tk.Frame(hk_frame, bg=BG_CARD)
        opts_row.grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self._auto_enter_var = tk.BooleanVar(value=config.auto_enter)
        tk.Checkbutton(
            opts_row,
            text="Tự động nhấn Enter sau khi dán",
            variable=self._auto_enter_var,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
        ).pack(side="left", padx=(0, 16))

        self._beep_var = tk.BooleanVar(value=config.beep_enabled)
        tk.Checkbutton(
            opts_row,
            text="Phát tiếng bíp khi ghi âm",
            variable=self._beep_var,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
        ).pack(side="left")

        # --- History Section ---
        hist_frame = tk.LabelFrame(
            container,
            text=" Lịch sử 10 câu gần nhất (nhấn đúp để copy) ",
            bg=BG_CARD,
            fg=ACCENT_CYAN,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=8,
            bd=1,
            relief="solid",
        )
        hist_frame.pack(fill="both", expand=True, pady=(0, 12))

        self._history_list = tk.Listbox(
            hist_frame,
            height=5,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            selectbackground="#0284c7",
            relief="flat",
            font=("Segoe UI", 9),
        )
        self._history_list.pack(side="left", fill="both", expand=True)
        self._history_list.bind("<Double-Button-1>", lambda _e: self._copy_selected_history())

        scroll = tk.Scrollbar(hist_frame, command=self._history_list.yview)
        scroll.pack(side="left", fill="y")
        self._history_list.configure(yscrollcommand=scroll.set)

        if self._history:
            for item in self._history:
                self._history_list.insert(tk.END, item.replace("\n", " "))
        else:
            self._history_list.insert(tk.END, "(Chưa có lịch sử ghi âm)")

        copy_btn = tk.Button(
            hist_frame,
            text="Copy",
            width=7,
            command=self._copy_selected_history,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            activebackground=BORDER,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            cursor="hand2",
        )
        copy_btn.pack(side="left", padx=(6, 0), anchor="n")

        # --- Footer buttons ---
        btn_row = tk.Frame(container, bg=BG_DARK)
        btn_row.pack(fill="x")

        tk.Button(
            btn_row,
            text="Đóng",
            width=10,
            command=self._close,
            bg=BG_INPUT,
            fg=TEXT_PRIMARY,
            activebackground=BORDER,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            pady=5,
            cursor="hand2",
        ).pack(side="right")

        tk.Button(
            btn_row,
            text="Lưu cài đặt",
            width=14,
            command=self._save,
            bg=ACCENT_GREEN,
            fg="#052e16",
            activebackground="#16a34a",
            activeforeground="#052e16",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            pady=5,
            cursor="hand2",
        ).pack(side="right", padx=(0, 8))

        self._center()
        self.win.lift()
        self.win.focus_force()
        self._api_entry.focus_set()

    def _center(self) -> None:
        self.win.update_idletasks()
        w = self.win.winfo_reqwidth()
        h = self.win.winfo_reqheight()
        sw = self.win.winfo_screenwidth()
        sh = self.win.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2)
        self.win.geometry(f"+{x}+{y}")

    def _toggle_key_visibility(self) -> None:
        self._show_key = not self._show_key
        self._api_entry.configure(show="" if self._show_key else "•")
        self._toggle_btn.configure(text="Ẩn" if self._show_key else "Hiện")

    def _run_key_test(self) -> None:
        key = self._api_key_var.get().strip()
        self._test_btn.configure(state="disabled", text="Đang kiểm tra...")
        self._key_status.configure(text="Đang kiểm tra kết nối tới Groq...", fg=ACCENT_CYAN)

        def on_result(ok: bool, msg: str) -> None:
            self._test_btn.configure(state="normal", text="Kiểm tra Key")
            self._key_status.configure(text=msg, fg=ACCENT_GREEN if ok else ACCENT_RED)

        threading.Thread(
            target=self._on_test_key,
            args=(key, on_result),
            daemon=True,
        ).start()

    def _copy_selected_history(self) -> None:
        sel = self._history_list.curselection()
        if not sel or not self._history:
            return
        idx = sel[0]
        if 0 <= idx < len(self._history):
            try:
                copy_to_clipboard(self._history[idx])
                self._key_status.configure(text="Đã copy mục lịch sử vào Clipboard!", fg=ACCENT_GREEN)
            except Exception as exc:
                self._key_status.configure(text=f"Không copy được: {exc}", fg=ACCENT_RED)

    def _save(self) -> None:
        updated = AppConfig(
            api_key=self._api_key_var.get().strip(),
            model=self._model_by_label.get(self._model_var.get(), self._config.model),
            language=self._lang_by_label.get(self._lang_var.get(), self._config.language),
            prompt=self._prompt_var.get().strip(),
            hotkey=self._hotkey_by_label.get(self._hotkey_var.get(), self._config.hotkey),
            mode=self._mode_var.get(),
            paste_mode=self._paste_by_label.get(self._paste_var.get(), self._config.paste_mode),
            auto_enter=bool(self._auto_enter_var.get()),
            beep_enabled=bool(self._beep_var.get()),
            device_index=self._device_by_label.get(self._device_var.get(), None),
            overlay_visible=self._config.overlay_visible,
            overlay_x=self._config.overlay_x,
            overlay_y=self._config.overlay_y,
        )
        self._on_save(updated)
        self._close()

    def _close(self) -> None:
        try:
            self.win.destroy()
        finally:
            self._on_close()
