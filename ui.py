"""Modern, resizable, screen-share-invisible PC UI for Voice Answer.

Designed to stay completely hidden from Teams/Zoom/Meet screen sharing via
WDA_EXCLUDEFROMCAPTURE (applied while withdrawn before first paint, backed by
a WinEvent popup hook and a 100 ms backstop poll). Uses a sleek custom header
(drag to move, double-click to cycle size) and arrow-cursor corner/edge resize
grips so OS resize chrome never flashes during a call.
"""

import ctypes
import json
import os
import threading
import tkinter as tk
from ctypes import wintypes
from tkinter import messagebox

import config
from capture_guard import (
    DXVA_AVAILABLE,
    apply_affinity_to_hwnd,
    exclude_widget_from_capture,
    get_all_process_windows,
    hide_from_taskbar,
)
from config import log
from llm import check_connections
from state import STATE
from stt import STT_LABELS

# Wired by main.py before launching the UI.
CONTROLLER = None
KEYS = None
ASK_WINDOW_CB = None

# ---- High-Contrast Tinted Glass palette (legible over white & dark apps) ---- #
BG = "#04060a"
BORDER = "#334155"
HEADER_BG = "#06090f"
CARD = "#070a10"
SURFACE = "#101724"
SURFACE_HOVER = "#1c273b"
CODE_BG = "#020306"
CODE_FG = "#67e8f9"
TEXT = "#ffffff"
MUTED = "#e2e8f0"
FAINT = "#cbd5e1"
ACCENT = "#a78bfa"
ACCENT_DARK = "#6d28d9"
GREEN = "#4ade80"
GREEN_BG = "#082916"
RED = "#f87171"
RED_BG = "#330e14"
BLUE = "#38bdf8"
BLUE_BG = "#092133"
AMBER = "#fbbf24"
AMBER_BG = "#332208"

FONT_UI = "Segoe UI"
FONT_MONO = "Consolas"

SIZE_PRESETS = [
    ("Compact", 400, 560),
    ("Standard", 460, 680),
    ("Wide", 640, 760),
]
ALPHA_PRESETS = [0.78, 0.58, 0.42, 0.95]
MIN_ALPHA, MAX_ALPHA = 0.25, 1.0
MIN_W, MIN_H = 380, 480

_STATE_FILE = config.WINDOW_STATE_FILE
_ALL_DROPDOWNS = []


def close_all_dropdown_popups():
    for dd in list(_ALL_DROPDOWNS):
        try:
            dd.close()
        except Exception:  # noqa: BLE001
            pass


def _load_window_state():
    try:
        if os.path.exists(_STATE_FILE):
            with open(_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_window_state(data):
    try:
        with open(_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:  # noqa: BLE001
        pass


class HiddenDropdown(tk.Frame):
    """Dark dropdown whose popup is our own Toplevel with capture exclusion
    applied BEFORE it is mapped — zero exposure in screen sharing."""

    _MAX_VISIBLE = 10
    _ROW_H = 26

    def __init__(self, parent, variable, values, command=None, bg=CARD):
        super().__init__(parent, bg=bg)
        self._variable = variable
        self._command = command
        self._popup = None
        self._values = list(values)
        self._btn = tk.Button(
            self,
            text="",
            font=(FONT_UI, 8),
            bg=SURFACE,
            fg=TEXT,
            activebackground=SURFACE_HOVER,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            anchor="w",
            cursor="arrow",
            padx=6,
            pady=2,
            command=self._toggle,
        )
        self._btn.pack(side="left", fill="x", expand=True)
        self._btn.bind("<Enter>", lambda _e: self._btn.config(bg=SURFACE_HOVER))
        self._btn.bind("<Leave>", lambda _e: self._btn.config(bg=SURFACE))
        _ALL_DROPDOWNS.append(self)
        self._sync()
        try:
            variable.trace_add("write", lambda *_: self._sync())
        except Exception:  # noqa: BLE001
            pass

    def set_options(self, values):
        self.close()
        self._values = list(values)
        if self._values and self._variable.get() not in self._values:
            self._variable.set(self._values[0])
        self._sync()

    def close(self):
        if self._popup is not None:
            popup, self._popup = self._popup, None
            try:
                popup.grab_release()
            except Exception:  # noqa: BLE001
                pass
            try:
                popup.destroy()
            except Exception:  # noqa: BLE001
                pass

    def _sync(self):
        val = self._variable.get() or ""
        short = val if len(val) <= 20 else val[:19] + "…"
        self._btn.config(text=f"{short}  ▾")

    def _toggle(self):
        if self._popup is not None:
            self.close()
        else:
            self._open()

    def _open(self):
        if not self._values:
            return
        close_all_dropdown_popups()
        top = self.winfo_toplevel()
        popup = tk.Toplevel(top)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.config(bg=BORDER, padx=1, pady=1)
        try:
            popup.transient(top)
            popup.attributes("-topmost", True)
            popup.attributes("-toolwindow", True)
        except Exception:  # noqa: BLE001
            pass
        self._popup = popup

        inner = tk.Frame(popup, bg=CARD)
        inner.pack(fill="both", expand=True)

        many = len(self._values) > self._MAX_VISIBLE
        canvas = None
        if many:
            scroll = tk.Scrollbar(
                inner,
                orient="vertical",
                bg=SURFACE,
                troughcolor=CARD,
                activebackground=ACCENT,
                highlightthickness=0,
                bd=0,
                width=8,
            )
            canvas = tk.Canvas(
                inner,
                bg=CARD,
                bd=0,
                highlightthickness=0,
                yscrollcommand=scroll.set,
            )
            scroll.config(command=canvas.yview)
            canvas.pack(side="left", fill="both", expand=True)
            scroll.pack(side="right", fill="y")
            body = tk.Frame(canvas, bg=CARD)
            body_win = canvas.create_window((0, 0), window=body, anchor="nw")
        else:
            body = tk.Frame(inner, bg=CARD)
            body.pack(fill="both", expand=True)
            body_win = None

        current = self._variable.get()
        for val in self._values:
            is_cur = val == current
            btn = tk.Button(
                body,
                text=val,
                font=(FONT_UI, 8),
                bg=ACCENT_DARK if is_cur else CARD,
                fg="white" if is_cur else TEXT,
                activebackground=ACCENT,
                activeforeground="white",
                relief="flat",
                bd=0,
                highlightthickness=0,
                anchor="w",
                cursor="arrow",
                padx=10,
                pady=4,
                command=lambda v=val: self._select(v),
            )
            btn.pack(fill="x")
            if not is_cur:
                btn.bind("<Enter>", lambda _e, b=btn: b.config(bg=SURFACE_HOVER))
                btn.bind("<Leave>", lambda _e, b=btn: b.config(bg=CARD))

        popup.update_idletasks()
        width = max(body.winfo_reqwidth() + 18, self._btn.winfo_width(), 170)
        height = (
            min(self._MAX_VISIBLE, len(self._values)) * self._ROW_H + 8
            if many
            else body.winfo_reqheight() + 4
        )
        x = self._btn.winfo_rootx()
        y = self._btn.winfo_rooty() + self._btn.winfo_height() + 2
        sw, sh = popup.winfo_screenwidth(), popup.winfo_screenheight()
        if y + height > sh - 8:
            y = max(8, self._btn.winfo_rooty() - height - 2)
        if x + width > sw - 8:
            x = sw - width - 8
        popup.geometry(f"{width}x{height}+{x}+{y}")

        # Apply capture exclusion and matching translucency BEFORE showing.
        try:
            parent_alpha = float(top.attributes("-alpha"))
            popup.attributes("-alpha", max(0.65, parent_alpha))
        except (tk.TclError, ValueError):
            pass
        # Hide from taskbar AND screen-share BEFORE showing the popup.
        hide_from_taskbar(popup)
        exclude_widget_from_capture(popup, recursive=False)

        if many and canvas is not None:
            canvas.config(scrollregion=canvas.bbox("all"))
            canvas.itemconfig(body_win, width=width - 12)

        popup.deiconify()
        popup.lift()
        try:
            popup.grab_set()
        except Exception:  # noqa: BLE001
            pass
        popup.focus_force()
        popup.update_idletasks()

        popup.bind("<Escape>", lambda _e: self.close())
        popup.bind("<Button-1>", self._on_popup_click)
        if many and canvas is not None:
            canvas.bind(
                "<MouseWheel>",
                lambda e: canvas.yview_scroll(-int(e.delta / 120), "units"),
            )

    def _on_popup_click(self, event):
        popup = self._popup
        if popup is None or not popup.winfo_exists():
            return
        try:
            px, py = popup.winfo_rootx(), popup.winfo_rooty()
            pw, ph = popup.winfo_width(), popup.winfo_height()
        except Exception:  # noqa: BLE001
            return
        if not (px <= event.x_root < px + pw and py <= event.y_root < py + ph):
            self.close()

    def _select(self, value):
        self._variable.set(value)
        if self._command is not None:
            try:
                self._command(value)
            except Exception:  # noqa: BLE001
                pass
        self.close()


class VoiceAnswerWindow:
    """Redesigned, sleek, resizable PC window hidden from screen-share calls."""

    def __init__(self, phone_url=""):
        self.phone_url = phone_url
        self._wstate = _load_window_state()
        self._preset_idx = int(self._wstate.get("preset_idx", 1)) % len(SIZE_PRESETS)
        self._alpha = max(
            MIN_ALPHA, min(MAX_ALPHA, float(self._wstate.get("alpha", ALPHA_PRESETS[0])))
        )
        self._settings_open = bool(self._wstate.get("settings_open_v2", False))
        self._history_open = bool(self._wstate.get("history_open", False))
        self._font_size = int(self._wstate.get("font_size", 15))
        self._drag = None
        self._grip = None
        self._streaming = False
        self._in_code = False
        self._last_answer = None
        self._wheel_accum = 0
        self._hist_sig = None

        self.root = tk.Tk(className=config.WINDOW_CLASS)
        # Start withdrawn so WDA_EXCLUDEFROMCAPTURE is applied BEFORE first paint.
        self.root.withdraw()
        self.root.title(config.WINDOW_TITLE)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-toolwindow", True)
        except tk.TclError:
            pass
        self.root.configure(bg=BORDER, cursor="arrow")

        # Restore saved geometry (clamped to screen bounds).
        w = max(MIN_W, int(self._wstate.get("w", SIZE_PRESETS[1][1])))
        h = max(MIN_H, int(self._wstate.get("h", SIZE_PRESETS[1][2])))
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x = int(self._wstate.get("x", max(20, sw - w - 28)))
        y = int(self._wstate.get("y", max(24, (sh - h) // 2)))
        x = max(0, min(x, sw - 120))
        y = max(0, min(y, sh - 80))
        self.root.geometry(f"{w}x{h}+{x}+{y}")

        # Outer 1px hairline border frame.
        self._shell = tk.Frame(self.root, bg=BG, cursor="arrow")
        self._shell.pack(fill="both", expand=True, padx=1, pady=1)

        self._build_header()
        self._accent_bar = tk.Frame(self._shell, bg=ACCENT, height=2)
        self._accent_bar.pack(fill="x")

        self._body = tk.Frame(self._shell, bg=BG)
        self._body.pack(fill="both", expand=True, padx=8, pady=(5, 4))

        self._build_config_strip()
        self._build_settings_drawer()
        self._build_actions()
        self._build_ask_bar()
        self._build_qa_card()
        self._build_history_drawer()
        self._build_footer()
        self._build_resize_grips()

        # Apply visibility of collapsible drawers.
        if not self._settings_open:
            self._settings_card.pack_forget()
        if not self._history_open:
            self._history_frame.pack_forget()

        # Apply polythene translucency + hide from taskbar + capture exclusion BEFORE first paint!
        self.root.update_idletasks()
        self._apply_alpha()
        hide_from_taskbar(self.root)
        exclude_widget_from_capture(self.root, recursive=True)
        self.root.deiconify()
        self.root.lift()
        self.root.update_idletasks()
        self._apply_alpha()
        hide_from_taskbar(self.root)
        exclude_widget_from_capture(self.root, recursive=True)

        self.root.after(100, self._affinity_loop)
        self.root.after(200, self._refresh)

        if ASK_WINDOW_CB is not None:
            ASK_WINDOW_CB(self)

        self.root.protocol("WM_DELETE_WINDOW", self.quit)

    # ---- UI builders ------------------------------------------------------ #

    def _hover(self, widget, normal_bg, hover_bg):
        widget.bind("<Enter>", lambda _e: widget.config(bg=hover_bg) if widget.cget("state") != "disabled" else None)
        widget.bind("<Leave>", lambda _e: widget.config(bg=normal_bg) if widget.cget("state") != "disabled" else None)

    def _make_btn(self, parent, text, cmd, bg=SURFACE, fg=TEXT, hover=SURFACE_HOVER,
                  font_size=8, bold=True, padx=8, pady=5, border=None):
        weight = "bold" if bold else "normal"
        b = tk.Button(
            parent,
            text=text,
            command=cmd,
            font=(FONT_UI, font_size, weight),
            bg=bg,
            fg=fg,
            activebackground=hover,
            activeforeground=fg,
            disabledforeground=FAINT,
            relief="flat",
            bd=0,
            highlightthickness=1 if border else 0,
            highlightbackground=border or bg,
            cursor="arrow",
            padx=padx,
            pady=pady,
        )
        if hover and hover != bg:
            self._hover(b, bg, hover)
        return b

    def _build_header(self):
        hdr = tk.Frame(self._shell, bg=HEADER_BG, height=32, cursor="arrow")
        hdr.pack(fill="x")
        hdr.pack_propagate(False)
        hdr.bind("<Button-1>", self._start_move)
        hdr.bind("<B1-Motion>", self._do_move)
        hdr.bind("<ButtonRelease-1>", self._end_move)
        hdr.bind("<Double-Button-1>", lambda _e: self.cycle_size())
        hdr.bind("<MouseWheel>", self._on_alpha_wheel)

        # Drawn mic logo emblem.
        logo = tk.Canvas(hdr, width=18, height=18, bg=HEADER_BG,
                         highlightthickness=0, cursor="arrow")
        logo.pack(side="left", padx=(9, 6))
        logo.create_oval(1, 1, 17, 17, fill=ACCENT_DARK, outline=ACCENT, width=1)
        logo.create_rectangle(7.5, 4, 10.5, 9.5, fill="white", outline="")
        logo.create_arc(5, 5.5, 13, 13, start=180, extent=180, style="arc",
                        outline="white", width=1.4)
        logo.create_line(9, 13, 9, 14.8, fill="white", width=1.4)
        logo.bind("<Button-1>", self._start_move)
        logo.bind("<B1-Motion>", self._do_move)

        title = tk.Label(hdr, text="Voice Answer", fg=TEXT, bg=HEADER_BG,
                         font=(FONT_UI, 9, "bold"), cursor="arrow")
        title.pack(side="left")
        title.bind("<Button-1>", self._start_move)
        title.bind("<B1-Motion>", self._do_move)
        title.bind("<Double-Button-1>", lambda _e: self.cycle_size())

        # Right-side chrome buttons.
        close_btn = self._make_btn(
            hdr, "×", self.quit, bg=HEADER_BG, fg=MUTED, hover=RED,
            font_size=10, bold=False, padx=7, pady=0
        )
        close_btn.pack(side="right", padx=(0, 4))
        close_btn.bind("<Enter>", lambda _e: close_btn.config(bg=RED, fg="white"))
        close_btn.bind("<Leave>", lambda _e: close_btn.config(bg=HEADER_BG, fg=MUTED))

        hide_btn = self._make_btn(
            hdr, "—", self.toggle_minimize, bg=HEADER_BG, fg=MUTED,
            hover=SURFACE_HOVER, font_size=8, bold=True, padx=6, pady=0
        )
        hide_btn.pack(side="right", padx=1)

        self._alpha_btn = self._make_btn(
            hdr, f"{int(round(self._alpha * 100))}%", self.cycle_alpha,
            bg=HEADER_BG, fg=MUTED, hover=SURFACE_HOVER,
            font_size=7, bold=True, padx=4, pady=0
        )
        self._alpha_btn.pack(side="right", padx=1)

        self._size_btn = self._make_btn(
            hdr, "⤢", self.cycle_size, bg=HEADER_BG, fg=MUTED,
            hover=SURFACE_HOVER, font_size=8, bold=False, padx=6, pady=0
        )
        self._size_btn.pack(side="right", padx=1)

        self._cfg_btn = self._make_btn(
            hdr, "⚙", self._toggle_settings, bg=HEADER_BG,
            fg=ACCENT if self._settings_open else MUTED,
            hover=SURFACE_HOVER, font_size=8, bold=False, padx=6, pady=0
        )
        self._cfg_btn.pack(side="right", padx=(2, 2))

        # Status pill.
        self._pill = tk.Frame(hdr, bg=SURFACE, highlightthickness=1,
                              highlightbackground=BORDER)
        self._pill.pack(side="right", padx=(4, 4))
        self._pill_dot = tk.Label(self._pill, text="●", fg=GREEN, bg=SURFACE,
                                  font=(FONT_UI, 6))
        self._pill_dot.pack(side="left", padx=(6, 3), pady=1)
        self._pill_lbl = tk.Label(self._pill, text="IDLE", fg=TEXT, bg=SURFACE,
                                  font=(FONT_UI, 7, "bold"))
        self._pill_lbl.pack(side="left", padx=(0, 6), pady=1)

    def _build_config_strip(self):
        """One-line live summary strip; click anywhere to expand/collapse config."""
        self._cfg_strip = tk.Frame(
            self._body, bg=CARD, highlightthickness=1,
            highlightbackground=BORDER, cursor="arrow"
        )
        self._cfg_strip.pack(fill="x", pady=(0, 4))
        init_summary = " · ".join(
            x for x in (
                CONTROLLER.role,
                CONTROLLER.topic,
                (CONTROLLER.answer_mode or "").replace(" Interview", ""),
                ("race" if "race" in (CONTROLLER.provider or "").lower() else CONTROLLER.provider)
                if CONTROLLER.engine == "online" else CONTROLLER.engine,
                CONTROLLER.stt_provider,
            ) if x
        )
        self._cfg_summary = tk.Label(
            self._cfg_strip, text=init_summary, fg=MUTED, bg=CARD,
            font=(FONT_UI, 7), anchor="w", padx=7, pady=3, cursor="arrow"
        )
        self._cfg_summary.pack(side="left", fill="x", expand=True)
        self._cfg_chev = tk.Label(
            self._cfg_strip, text="▾" if self._settings_open else "▸",
            fg=ACCENT if self._settings_open else FAINT,
            bg=CARD, font=(FONT_UI, 7), padx=7, cursor="arrow"
        )
        self._cfg_chev.pack(side="right")
        for w in (self._cfg_strip, self._cfg_summary, self._cfg_chev):
            w.bind("<Button-1>", lambda _e: self._toggle_settings())
            w.bind("<Enter>", lambda _e: (
                self._cfg_strip.config(bg=SURFACE),
                self._cfg_summary.config(bg=SURFACE, fg=TEXT),
                self._cfg_chev.config(bg=SURFACE),
            ))
            w.bind("<Leave>", lambda _e: (
                self._cfg_strip.config(bg=CARD),
                self._cfg_summary.config(bg=CARD, fg=MUTED),
                self._cfg_chev.config(bg=CARD),
            ))

    def _build_settings_drawer(self):
        self._settings_card = tk.Frame(
            self._body, bg=CARD, highlightthickness=1,
            highlightbackground=BORDER, padx=6, pady=4
        )
        self._settings_card.pack(fill="x", pady=(0, 4))

        grid = tk.Frame(self._settings_card, bg=CARD)
        grid.pack(fill="x")
        grid.columnconfigure(0, weight=1, uniform="col")
        grid.columnconfigure(1, weight=1, uniform="col")

        self.role_var = tk.StringVar(value=CONTROLLER.role)
        self.topic_var = tk.StringVar(value=CONTROLLER.topic)
        self.amode_var = tk.StringVar(value=CONTROLLER.answer_mode)
        self.engine_var = tk.StringVar(value=CONTROLLER.engine)
        self.whisper_var = tk.StringVar(
            value=self._wlabel(CONTROLLER.whisper_device)
        )
        self.stt_var = tk.StringVar(
            value=self._stt_label(CONTROLLER.stt_provider)
        )

        self._grid_dd(grid, 0, 0, "Role", self.role_var,
                      config.ROLE_NAMES, CONTROLLER.set_role)
        topics = config.ROLES.get(CONTROLLER.role, config.TOPIC_NAMES)
        self.topic_dd = self._grid_dd(
            grid, 0, 1, "Topic", self.topic_var, topics, CONTROLLER.set_topic
        )
        self._built_topics = "|".join(topics)

        self._grid_dd(grid, 1, 0, "Mode", self.amode_var,
                      config.ANSWER_MODE_NAMES, CONTROLLER.set_answer_mode)
        self._grid_dd(grid, 1, 1, "Eng", self.engine_var,
                      config.ENGINE_NAMES, CONTROLLER.set_engine)

        self.provider_var = None
        next_row = 2
        if len(config.PROVIDER_CHOICES) > 1:
            self.provider_var = tk.StringVar(value=CONTROLLER.provider)
            self._grid_dd(grid, 2, 0, "LLM", self.provider_var,
                          config.PROVIDER_CHOICES, CONTROLLER.set_provider)
            self._grid_dd(grid, 2, 1, "Dev", self.whisper_var,
                          ["Auto", "GPU", "CPU"], self._set_whisper)
            next_row = 3
        else:
            self._grid_dd(grid, 2, 0, "Dev", self.whisper_var,
                          ["Auto", "GPU", "CPU"], self._set_whisper)

        avail_stt = config.stt_available_providers()
        col_stt = 0 if next_row == 3 else 1
        self.stt_dd = self._grid_dd(
            grid, next_row, col_stt, "STT", self.stt_var,
            [self._stt_label(p) for p in avail_stt], self._set_stt
        )
        self._built_stt = "|".join(avail_stt)

        self.monitor_var = None
        if config.MONITOR_COUNT > 1:
            self.monitor_var = tk.StringVar(
                value=self._mon_label(CONTROLLER.screenshot_monitor)
            )
            labels = [f"Screen {i}" for i in range(1, config.MONITOR_COUNT + 1)] + ["All screens"]
            self._grid_dd(grid, next_row, 1, "Scr", self.monitor_var,
                          labels, self._set_monitor)

        # Ultra-compact utility strip inside settings drawer.
        util = tk.Frame(self._settings_card, bg=CARD)
        util.pack(fill="x", pady=(3, 0))
        self._make_btn(
            util, "Check", self._check_clicked, bg=SURFACE, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, bold=True, padx=6, pady=1,
            border=BORDER
        ).pack(side="left", padx=(0, 4))

        self.mouse_var = tk.BooleanVar(value=CONTROLLER.mouse_control)
        tk.Checkbutton(
            util,
            text="Mouse mute",
            variable=self.mouse_var,
            command=self._toggle_mouse,
            font=(FONT_UI, 7),
            bg=CARD,
            fg=MUTED,
            selectcolor=SURFACE,
            activebackground=CARD,
            activeforeground=TEXT,
            highlightthickness=0,
            bd=0,
            cursor="arrow",
        ).pack(side="left")

        if self.phone_url:
            short = self.phone_url.replace("http://", "")
            self._url_btn = self._make_btn(
                util, f"LAN: {short}", self._copy_url,
                bg=CARD, fg=FAINT, hover=SURFACE, font_size=7, bold=False,
                padx=4, pady=1
            )
            self._url_btn.pack(side="right")

    def _grid_dd(self, parent, row, col, label, var, values, cmd):
        """Compact inline label-left dropdown row (saves ~50% height)."""
        cell = tk.Frame(parent, bg=CARD)
        px = (0, 3) if col == 0 else (3, 0)
        cell.grid(row=row, column=col, sticky="ew", padx=px, pady=1)
        tk.Label(cell, text=label, width=4, fg=FAINT, bg=CARD,
                 font=(FONT_UI, 7, "bold"), anchor="w").pack(side="left")
        dd = HiddenDropdown(cell, var, values, cmd, bg=CARD)
        dd.pack(side="left", fill="x", expand=True)
        return dd

    def _build_actions(self):
        # Single unified compact toolbar row (saves an entire row of height).
        row = tk.Frame(self._body, bg=BG)
        row.pack(fill="x", pady=(0, 4))
        self._actions_anchor = row

        self.voice_btn = self._make_btn(
            row, "● Voice", CONTROLLER.toggle, bg=SURFACE, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, padx=5, pady=4, border=BORDER
        )
        self.kb_btn = self._make_btn(
            row, "Type", self._kb_clicked, bg=SURFACE, fg=TEXT,
            hover=SURFACE_HOVER, font_size=7, padx=5, pady=4, border=BORDER
        )
        self.auto_btn = self._make_btn(
            row, "◎ Auto", CONTROLLER.toggle_auto_detect, bg=SURFACE, fg=TEXT,
            hover=SURFACE_HOVER, font_size=7, padx=5, pady=4, border=BORDER
        )
        self.live_btn = self._make_btn(
            row, "◉ Live", CONTROLLER.toggle_live, bg=SURFACE, fg=TEXT,
            hover=SURFACE_HOVER, font_size=7, padx=5, pady=4, border=BORDER
        )
        self.mute_btn = self._make_btn(
            row, "Mute", CONTROLLER.toggle_muted, bg=SURFACE, fg=TEXT,
            hover=SURFACE_HOVER, font_size=7, padx=5, pady=4, border=BORDER
        )
        self.shot_btn = self._make_btn(
            row, "OCR", self._shot_clicked, bg=CARD, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, padx=4, pady=4, border=BORDER
        )
        shot_btn = self.shot_btn
        reask_btn = self._make_btn(
            row, "Re", lambda: threading.Thread(target=CONTROLLER.reask, daemon=True).start(),
            bg=CARD, fg=MUTED, hover=SURFACE_HOVER, font_size=7, padx=4, pady=4, border=BORDER
        )
        ex_btn = self._make_btn(
            row, "Ex", lambda: self._elaborate("example"), bg=CARD, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, padx=4, pady=4, border=BORDER
        )
        more_btn = self._make_btn(
            row, "+", lambda: self._elaborate("explain"), bg=CARD, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, padx=4, pady=4, border=BORDER
        )
        simp_btn = self._make_btn(
            row, "Simp", lambda: self._elaborate("simpler"), bg=CARD, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, padx=4, pady=4, border=BORDER
        )

        # Primary buttons get slightly more width; secondary chips stay tight.
        for i, b in enumerate((self.voice_btn, self.kb_btn, self.auto_btn, self.live_btn, self.mute_btn)):
            b.pack(side="left", expand=True, fill="x", padx=(0 if i == 0 else 3, 0))
        for b in (shot_btn, reask_btn, ex_btn, more_btn, simp_btn):
            b.pack(side="left", padx=(3, 0))

    def _build_ask_bar(self):
        bar = tk.Frame(self._body, bg=BG)
        bar.pack(fill="x", pady=(0, 5))

        self._ask_wrap = tk.Frame(bar, bg=SURFACE, highlightthickness=1,
                                  highlightbackground=BORDER)
        self._ask_wrap.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self.ask_var = tk.StringVar()
        self.ask_entry = tk.Entry(
            self._ask_wrap,
            textvariable=self.ask_var,
            font=(FONT_UI, 9),
            bg=SURFACE,
            fg=TEXT,
            insertbackground="#c4b5fd",
            insertwidth=2,
            relief="flat",
            highlightthickness=0,
            takefocus=True,
            cursor="xterm",
        )
        self.ask_entry.pack(fill="x", padx=7, pady=3)
        self.ask_entry.bind("<Button-1>", self._activate_ask_entry)
        self._ask_wrap.bind("<Button-1>", self._activate_ask_entry)
        self.ask_entry.bind("<Return>", lambda _e: self._do_ask(False))
        self.ask_entry.bind(
            "<FocusIn>",
            lambda _e: self._ask_wrap.config(highlightbackground=ACCENT),
        )
        self.ask_entry.bind(
            "<FocusOut>",
            lambda _e: self._ask_wrap.config(highlightbackground=BORDER),
        )

        self._make_btn(
            bar, "Ask", lambda: self._do_ask(False),
            bg=ACCENT_DARK, fg="white", hover=ACCENT,
            font_size=7, padx=10, pady=4
        ).pack(side="left", padx=(0, 3))
        self._make_btn(
            bar, "New", lambda: self._do_ask(True),
            bg=RED_BG, fg="#fca5a5", hover=RED,
            font_size=7, padx=8, pady=4, border="#4f2027"
        ).pack(side="left")

    def _build_qa_card(self):
        """Hero Question + Answer card occupying the vast majority of the window."""
        card = tk.Frame(self._body, bg=CARD, highlightthickness=1,
                        highlightbackground=BORDER)
        card.pack(fill="both", expand=True)

        # ---- Question section (top of hero card) ---- #
        q_wrap = tk.Frame(card, bg="#0b101b")
        q_wrap.pack(fill="x")
        tk.Frame(q_wrap, bg=ACCENT, width=3).pack(side="left", fill="y")
        q_inner = tk.Frame(q_wrap, bg="#0b101b", padx=8, pady=6)
        q_inner.pack(side="left", fill="x", expand=True)
        tk.Label(q_inner, text="Q", fg=ACCENT, bg="#0b101b",
                 font=(FONT_UI, 9, "bold")).pack(side="left", anchor="n", padx=(0, 6))
        self.transcript_lbl = tk.Label(
            q_inner,
            text="Ready — hold Right Ctrl to talk or Caps Lock to type.",
            fg=TEXT,
            bg="#0b101b",
            font=(FONT_UI, 9, "bold"),
            anchor="w",
            justify="left",
            wraplength=390,
        )
        self.transcript_lbl.pack(side="left", fill="x", expand=True)
        q_inner.bind(
            "<Configure>",
            lambda e: self.transcript_lbl.config(wraplength=max(200, e.width - 36)),
        )

        # ---- Answer header bar ---- #
        tk.Frame(card, bg=BORDER, height=1).pack(fill="x")
        head = tk.Frame(card, bg=CARD, height=25)
        head.pack(fill="x")
        head.pack_propagate(False)
        tk.Label(head, text="ANSWER", fg=FAINT, bg=CARD,
                 font=(FONT_UI, 7, "bold")).pack(side="left", padx=(10, 6))
        self.meta_lbl = tk.Label(head, text="", fg=FAINT, bg=CARD,
                                 font=(FONT_UI, 7))
        self.meta_lbl.pack(side="left")

        self._copy_btn = self._make_btn(
            head, "Copy", self._copy_answer, bg=SURFACE, fg="#c4b5fd",
            hover=ACCENT_DARK, font_size=7, padx=7, pady=1, border=BORDER
        )
        self._copy_btn.pack(side="right", padx=(2, 5))
        self._make_btn(
            head, "A+", self._font_plus, bg=CARD, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, padx=4, pady=1
        ).pack(side="right")
        self._make_btn(
            head, "A-", self._font_minus, bg=CARD, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, padx=4, pady=1
        ).pack(side="right")

        # Separate Prev/Next + background-hold toggle & navigation controls.
        self._nav_next_btn = self._make_btn(
            head, "▶", CONTROLLER.nav_next, bg=CARD, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, padx=4, pady=1
        )
        self._nav_next_btn.pack(side="right", padx=(1, 3))
        self._nav_lbl = tk.Label(head, text="", fg=FAINT, bg=CARD,
                                 font=(FONT_UI, 7, "bold"))
        self._nav_lbl.pack(side="right", padx=2)
        self._nav_prev_btn = self._make_btn(
            head, "◀", CONTROLLER.nav_prev, bg=CARD, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, padx=4, pady=1
        )
        self._nav_prev_btn.pack(side="right", padx=(2, 1))
        self._nav_btn = self._make_btn(
            head, "Nav", CONTROLLER.toggle_auto_nav, bg=SURFACE, fg=MUTED,
            hover=SURFACE_HOVER, font_size=7, padx=5, pady=1, border=BORDER
        )
        self._nav_btn.pack(side="right", padx=(2, 2))

        # ---- Answer text (expands to fill window!) ---- #
        body = tk.Frame(card, bg=CARD)
        body.pack(fill="both", expand=True, padx=(10, 3), pady=(2, 8))

        self._ans_scroll = tk.Scrollbar(
            body, orient="vertical", bg=SURFACE, troughcolor=CARD,
            activebackground=ACCENT, relief="flat", bd=0, width=7,
            highlightthickness=0
        )
        self._ans_scroll.pack(side="right", fill="y", padx=(3, 0))

        self.answer_txt = tk.Text(
            body,
            wrap="word",
            bg=CARD,
            fg=TEXT,
            font=(FONT_UI, self._font_size),
            relief="flat",
            highlightthickness=0,
            padx=2,
            pady=2,
            spacing1=1,
            spacing3=3,
            state="disabled",
            yscrollcommand=self._ans_scroll.set,
            cursor="arrow",
            selectbackground=ACCENT_DARK,
        )
        self.answer_txt.pack(side="left", fill="both", expand=True)
        self._ans_scroll.config(command=self.answer_txt.yview)
        self.answer_txt.tag_configure("muted", foreground=MUTED)
        self._apply_fonts()

        self.answer_txt.bind("<MouseWheel>", self._wheel)
        self._ans_scroll.bind("<MouseWheel>", self._wheel)
        self._set_answer_text(
            "Waiting for a question…\nHold Right Ctrl to talk, hold Caps Lock to type, or use the Ask bar above.",
            muted=True,
        )

    def _build_history_drawer(self):
        bar = tk.Frame(self._body, bg=BG)
        bar.pack(fill="x", pady=(3, 0))
        self._hist_toggle = self._make_btn(
            bar, "▸ History (0)", self._toggle_history,
            bg=BG, fg=MUTED, hover=CARD, font_size=7, bold=True, padx=3, pady=1
        )
        self._hist_toggle.pack(side="left")
        self._make_btn(
            bar, "Clear", self._clear_history,
            bg=BG, fg=FAINT, hover=CARD, font_size=7, bold=False, padx=5, pady=1
        ).pack(side="right")

        self._history_frame = tk.Frame(
            self._body, bg=CARD, highlightthickness=1, highlightbackground=BORDER
        )
        self._history_anchor = bar
        self._history_frame.pack(fill="x", pady=(2, 0))
        self.history_list = tk.Text(
            self._history_frame,
            height=4,
            wrap="word",
            bg=CARD,
            fg=MUTED,
            font=(FONT_UI, 8),
            relief="flat",
            highlightthickness=0,
            padx=7,
            pady=4,
            cursor="arrow",
            state="disabled",
        )
        self.history_list.pack(fill="x")
        self.history_list.tag_configure("q", foreground="#ddd6fe",
                                        font=(FONT_UI, 8, "bold"))
        self.history_list.tag_configure("a", foreground=MUTED)

    def _build_footer(self):
        ft = tk.Frame(self._shell, bg=HEADER_BG, height=18)
        ft.pack(fill="x", side="bottom")
        ft.pack_propagate(False)
        tk.Label(
            ft,
            text="RCtrl: talk · 2×RCtrl: ask · Caps: type · Ctrl+Alt+W: show",
            fg=FAINT,
            bg=HEADER_BG,
            font=(FONT_UI, 6),
        ).pack(side="left", padx=8)
        tk.Label(ft, text="◢", fg=BORDER, bg=HEADER_BG,
                 font=(FONT_UI, 6)).pack(side="right", padx=(0, 3))

    def _build_resize_grips(self):
        """Corner and edge grips keeping cursor='arrow' (no OS resize pointer)."""
        grips = [
            ("se", {"relx": 1.0, "rely": 1.0, "anchor": "se", "width": 14, "height": 14}),
            ("sw", {"x": 0, "rely": 1.0, "anchor": "sw", "width": 12, "height": 12}),
            ("ne", {"relx": 1.0, "y": 0, "anchor": "ne", "width": 12, "height": 12}),
            ("nw", {"x": 0, "y": 0, "anchor": "nw", "width": 12, "height": 12}),
            ("e", {"relx": 1.0, "y": 14, "anchor": "ne", "width": 5, "relheight": 0.94}),
            ("w", {"x": 0, "y": 14, "anchor": "nw", "width": 5, "relheight": 0.94}),
            ("s", {"x": 14, "rely": 1.0, "anchor": "sw", "relwidth": 0.92, "height": 5}),
        ]
        for corner, spec in grips:
            w = spec.pop("width", None)
            h = spec.pop("height", None)
            frame = tk.Frame(self.root, bg=BORDER, cursor="arrow",
                             width=w or 1, height=h or 1)
            frame.place(**spec)
            frame.bind("<Button-1>", lambda e, c=corner: self._grip_press(e, c))
            frame.bind("<B1-Motion>", self._grip_drag)
            frame.bind("<ButtonRelease-1>", self._grip_release)

    # ---- Move & resize ---------------------------------------------------- #

    def _start_move(self, event):
        self._drag = (event.x_root - self.root.winfo_x(),
                      event.y_root - self.root.winfo_y())

    def _do_move(self, event):
        if self._drag is None:
            return
        nx = event.x_root - self._drag[0]
        ny = event.y_root - self._drag[1]
        self.root.geometry(f"+{nx}+{ny}")

    def _end_move(self, _event):
        self._drag = None
        self._persist_geometry()

    def _grip_press(self, event, corner):
        self._grip = {
            "corner": corner,
            "sx": event.x_root,
            "sy": event.y_root,
            "w": self.root.winfo_width(),
            "h": self.root.winfo_height(),
            "x": self.root.winfo_x(),
            "y": self.root.winfo_y(),
        }

    def _grip_drag(self, event):
        g = self._grip
        if not g:
            return
        dx = event.x_root - g["sx"]
        dy = event.y_root - g["sy"]
        w, h, x, y = g["w"], g["h"], g["x"], g["y"]
        c = g["corner"]
        if c in ("se", "ne", "e"):
            w = max(MIN_W, g["w"] + dx)
        elif c in ("sw", "nw", "w"):
            w = max(MIN_W, g["w"] - dx)
            x = g["x"] + (g["w"] - w)
        if c in ("se", "sw", "s"):
            h = max(MIN_H, g["h"] + dy)
        elif c in ("ne", "nw"):
            h = max(MIN_H, g["h"] - dy)
            y = g["y"] + (g["h"] - h)
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.root.update_idletasks()

    def _grip_release(self, _event):
        self._grip = None
        self._persist_geometry()

    def cycle_size(self):
        self._preset_idx = (self._preset_idx + 1) % len(SIZE_PRESETS)
        _name, pw, ph = SIZE_PRESETS[self._preset_idx]
        x, y = self.root.winfo_x(), self.root.winfo_y()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x = max(0, min(x, sw - pw))
        y = max(0, min(y, sh - ph))
        self.root.geometry(f"{pw}x{ph}+{x}+{y}")
        self._persist_geometry()

    def _persist_geometry(self):
        try:
            self._wstate.update({
                "w": self.root.winfo_width(),
                "h": self.root.winfo_height(),
                "x": self.root.winfo_x(),
                "y": self.root.winfo_y(),
                "preset_idx": self._preset_idx,
                "alpha": round(self._alpha, 2),
                "settings_open_v2": self._settings_open,
                "history_open": self._history_open,
                "font_size": self._font_size,
            })
            _save_window_state(self._wstate)
        except Exception:  # noqa: BLE001
            pass

    def _apply_alpha(self):
        try:
            self.root.attributes("-alpha", round(self._alpha, 2))
        except tk.TclError:
            pass
        if hasattr(self, "_alpha_btn"):
            self._alpha_btn.config(text=f"{int(round(self._alpha * 100))}%")

    def cycle_alpha(self):
        """Cycle through polythene translucency presets (78% -> 58% -> 42% -> 95%)."""
        cur = round(self._alpha, 2)
        nxt = ALPHA_PRESETS[0]
        for i, val in enumerate(ALPHA_PRESETS):
            if abs(cur - val) < 0.04:
                nxt = ALPHA_PRESETS[(i + 1) % len(ALPHA_PRESETS)]
                break
        self._alpha = nxt
        self._apply_alpha()
        self._persist_geometry()

    def _on_alpha_wheel(self, event):
        """Scroll wheel over the header adjusts translucency smoothly (+-5%)."""
        step = 0.05 if event.delta > 0 else -0.05
        self._alpha = max(MIN_ALPHA, min(MAX_ALPHA, self._alpha + step))
        self._apply_alpha()
        self._persist_geometry()

    # ---- Actions & callbacks ---------------------------------------------- #

    def enable(self):
        CONTROLLER.ready = True

    def _win32_activate(self):
        """Force OS foreground activation for overrideredirect(True) window on
        Windows so tk.Entry receives real keyboard focus and keystrokes."""
        try:
            from capture_guard import get_root_hwnd
            root_hwnd = get_root_hwnd(self.root)
            if root_hwnd:
                user32 = ctypes.windll.user32
                kernel32 = ctypes.windll.kernel32
                fg_hwnd = user32.GetForegroundWindow()
                cur_tid = kernel32.GetCurrentThreadId()
                fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
                attached = False
                if fg_tid and fg_tid != cur_tid:
                    attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
                try:
                    user32.SetForegroundWindow(wintypes.HWND(root_hwnd))
                    user32.SetActiveWindow(wintypes.HWND(root_hwnd))
                finally:
                    if attached:
                        user32.AttachThreadInput(cur_tid, fg_tid, False)
        except Exception:  # noqa: BLE001
            pass

    def _activate_ask_entry(self, event=None):
        """Ensure clicking Ask box activates the borderless Tk window on Windows."""
        self._win32_activate()
        try:
            self.root.focus_force()
            self.ask_entry.focus_force()
            if event is not None and event.widget is self.ask_entry:
                idx = self.ask_entry.index(f"@{event.x}")
                self.root.after_idle(lambda: (
                    self.ask_entry.focus_set(),
                    self.ask_entry.icursor(idx),
                ))
                return "break"
            self.root.after_idle(lambda: (
                self.ask_entry.focus_set(),
                self.ask_entry.icursor("end"),
            ))
        except Exception:  # noqa: BLE001
            pass

    def focus_ask(self):
        try:
            if self.root.state() == "withdrawn":
                self.toggle_minimize()
            self._win32_activate()
            self.root.focus_force()
            self.ask_entry.focus_force()
            self.ask_entry.icursor("end")
        except Exception:  # noqa: BLE001
            pass

    def toggle_minimize(self):
        try:
            if self.root.state() == "withdrawn":
                exclude_widget_from_capture(self.root, recursive=True)
                self.root.deiconify()
                hwnd = int(self.root.winfo_id())
                if hwnd:
                    ctypes.windll.user32.ShowWindow(wintypes.HWND(hwnd), 5)
                self.root.lift()
                STATE.update(gui_minimized=False)
            else:
                close_all_dropdown_popups()
                self.root.withdraw()
                STATE.update(gui_minimized=True)
        except Exception:  # noqa: BLE001
            pass

    def _toggle_settings(self):
        self._settings_open = not self._settings_open
        close_all_dropdown_popups()
        if self._settings_open:
            self._settings_card.pack(fill="x", pady=(0, 4), before=self._actions_anchor)
            self._cfg_btn.config(fg=ACCENT)
            self._cfg_chev.config(text="▾", fg=ACCENT)
        else:
            self._settings_card.pack_forget()
            self._cfg_btn.config(fg=MUTED)
            self._cfg_chev.config(text="▸", fg=FAINT)
        self._persist_geometry()

    def _toggle_history(self):
        self._history_open = not self._history_open
        if self._history_open:
            self._history_frame.pack(fill="x", pady=(3, 0), after=self._history_anchor)
        else:
            self._history_frame.pack_forget()
        self._update_history_label(len(STATE.snapshot().get("history", [])))
        self._persist_geometry()

    def _update_history_label(self, count):
        arrow = "▾" if self._history_open else "▸"
        self._hist_toggle.config(text=f"{arrow}  History ({count})")

    def _do_ask(self, fresh):
        text = self.ask_var.get().strip()
        if not text:
            return
        self.ask_var.set("")
        threading.Thread(
            target=CONTROLLER.answer_text, args=(text, fresh), daemon=True
        ).start()

    def _elaborate(self, kind):
        threading.Thread(
            target=lambda: CONTROLLER.elaborate(kind), daemon=True
        ).start()

    def _kb_clicked(self):
        if CONTROLLER.mode == "text":
            KEYS.stop_text_mode(send=True)
        else:
            KEYS.start_text_mode()

    def _shot_clicked(self):
        if CONTROLLER.ready and not CONTROLLER.busy:
            threading.Thread(target=CONTROLLER.answer_screenshot, daemon=True).start()

    def _check_clicked(self):
        def run():
            res = check_connections()
            STATE.update(answer=res)
        threading.Thread(target=run, daemon=True).start()

    def _toggle_mouse(self):
        want = bool(self.mouse_var.get())
        if not CONTROLLER.set_mouse_control(want):
            self.mouse_var.set(False)
            messagebox.showwarning(
                "Mouse mute", "Install the 'mouse' package to use mouse control."
            )

    def _copy_answer(self):
        txt = self.answer_txt.get("1.0", "end-1c")
        if txt.strip():
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)
            self._copy_btn.config(text="Copied!", fg=GREEN)
            self.root.after(1400, lambda: self._copy_btn.config(text="Copy", fg="#c4b5fd"))

    def _copy_url(self):
        if not self.phone_url:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.phone_url)
        orig = self._url_btn.cget("text")
        self._url_btn.config(text="Copied URL!", fg=GREEN)
        self.root.after(1400, lambda: self._url_btn.config(text=orig, fg=FAINT))

    def _clear_history(self):
        STATE.clear_history()
        CONTROLLER.context = []
        self._hist_sig = None

    def _font_plus(self):
        self._font_size = min(28, self._font_size + 1)
        self._apply_fonts()
        self._persist_geometry()

    def _font_minus(self):
        self._font_size = max(10, self._font_size - 1)
        self._apply_fonts()
        self._persist_geometry()

    def _apply_fonts(self):
        self.answer_txt.config(font=(FONT_UI, self._font_size, "bold"))
        self.answer_txt.tag_configure(
            "code",
            font=(FONT_MONO, max(9, self._font_size - 2), "bold"),
            background=CODE_BG,
            foreground=CODE_FG,
            lmargin1=10,
            lmargin2=10,
            rmargin=10,
            spacing1=3,
            spacing3=3,
        )

    @staticmethod
    def _wlabel(mode):
        return {"auto": "Auto", "cuda": "GPU", "cpu": "CPU"}.get(mode, "Auto")

    def _set_whisper(self, label):
        inv = {"Auto": "auto", "GPU": "cuda", "CPU": "cpu"}
        CONTROLLER.set_whisper_device(inv.get(label, "auto"))

    @staticmethod
    def _stt_label(name):
        return STT_LABELS.get(name, name)

    def _set_stt(self, label):
        inv = {v: k for k, v in STT_LABELS.items()}
        CONTROLLER.set_stt_provider(inv.get(label, "local"))

    @staticmethod
    def _mon_label(idx):
        return "All screens" if idx == 0 else f"Screen {idx}"

    def _set_monitor(self, label):
        if label.startswith("All"):
            CONTROLLER.set_screenshot_monitor(0)
        else:
            CONTROLLER.set_screenshot_monitor(int(label.split()[-1]))

    def _wheel(self, event):
        self._wheel_accum += event.delta
        steps = int(self._wheel_accum / 120)
        if steps:
            self._wheel_accum -= steps * 120
            self.answer_txt.yview_scroll(-steps, "units")

    # ---- Answer rendering ------------------------------------------------- #

    def _set_answer_text(self, text, muted=False):
        if text == self._last_answer:
            return
        try:
            top = self.answer_txt.index("@0,0")
        except tk.TclError:
            top = "1.0"
        self.answer_txt.config(state="normal")
        if muted:
            self.answer_txt.delete("1.0", "end")
            self.answer_txt.insert("1.0", text, "muted")
            self._in_code = False
        elif self._last_answer and text.startswith(self._last_answer):
            self._insert_stream_delta(text[len(self._last_answer):])
        else:
            self.answer_txt.delete("1.0", "end")
            self._insert_full(text)
        self.answer_txt.config(state="disabled")
        self._last_answer = text
        if self._streaming:
            self.answer_txt.yview(top)
        else:
            self.answer_txt.yview_moveto(0)

    def _insert_full(self, text):
        self._in_code = False
        parts = text.split("```")
        for i, part in enumerate(parts):
            if not part:
                continue
            if i % 2 == 1:
                # Strip optional language tag on first line of code fence.
                nl = part.find("\n")
                clean = part[nl + 1:] if (nl != -1 and nl < 18 and " " not in part[:nl]) else part
                self.answer_txt.insert("end", "\n" + clean.rstrip() + "\n", "code")
            else:
                self.answer_txt.insert("end", part)
        self._in_code = (len(parts) - 1) % 2 == 1

    def _insert_stream_delta(self, delta):
        parts = delta.split("```")
        for i, part in enumerate(parts):
            if not part:
                continue
            if (self._in_code + i) % 2 == 1:
                self.answer_txt.insert("end", part, "code")
            else:
                self.answer_txt.insert("end", part)
        self._in_code = (self._in_code + len(parts) - 1) % 2

    # ---- Capture exclusion backstop --------------------------------------- #

    def _affinity_loop(self):
        if DXVA_AVAILABLE:
            exclude_widget_from_capture(self.root, recursive=True)
            for hwnd in get_all_process_windows():
                apply_affinity_to_hwnd(hwnd)
        self.root.after(100, self._affinity_loop)

    # ---- State polling ---------------------------------------------------- #

    def _refresh(self):
        snap = STATE.snapshot()
        mode = snap.get("mode", "idle")
        status = snap.get("status", "idle")
        muted = snap.get("muted", False)

        if status == "processing":
            self._streaming = True
        elif self._streaming:
            self._streaming = False
            # Re-render once when streaming ends so code-fence language tags
            # (e.g. ```sql) are stripped cleanly and styling is crisp.
            self._last_answer = None
            ans_now = snap.get("answer", "")
            if ans_now:
                self._set_answer_text(ans_now, muted=False)
            self.answer_txt.after(0, lambda: self.answer_txt.yview_moveto(0))

        # Status pill + accent strip color.
        auto_hearing = bool(snap.get("auto_hearing", False))
        if muted:
            p_txt, p_fg, p_bg = "MUTED", RED, RED_BG
        elif status == "reading":
            p_txt, p_fg, p_bg = "SCANNING", AMBER, AMBER_BG
        elif mode == "auto":
            if status == "processing":
                p_txt, p_fg, p_bg = "AUTO · ANS", AMBER, AMBER_BG
            elif auto_hearing:
                p_txt, p_fg, p_bg = "AUTO · HEAR", GREEN, GREEN_BG
            else:
                p_txt, p_fg, p_bg = "AUTO", BLUE, BLUE_BG
        elif mode == "live":
            p_txt = "LIVE · ANS" if status == "processing" else "LIVE"
            p_fg, p_bg = RED, RED_BG
        elif mode == "voice" or status == "recording":
            p_txt, p_fg, p_bg = "VOICE", RED, RED_BG
        elif mode == "text":
            p_txt, p_fg, p_bg = "TYPING", BLUE, BLUE_BG
        elif status == "processing":
            p_txt, p_fg, p_bg = "THINKING", AMBER, AMBER_BG
        elif CONTROLLER.ready:
            p_txt, p_fg, p_bg = "READY", GREEN, GREEN_BG
        else:
            p_txt, p_fg, p_bg = "LOADING", MUTED, SURFACE

        self._pill.config(bg=p_bg, highlightbackground=p_fg if p_fg != MUTED else BORDER)
        self._pill_dot.config(fg=p_fg, bg=p_bg)
        self._pill_lbl.config(text=p_txt, fg=p_fg, bg=p_bg)
        self._accent_bar.config(bg=p_fg if p_fg != GREEN else ACCENT)

        # Action button states.
        if status == "recording":
            self.voice_btn.config(text="■ Stop", bg=RED, fg="white", state="normal")
        elif mode == "text":
            self.voice_btn.config(text="● Voice", bg=SURFACE, fg=FAINT, state="disabled")
        else:
            self.voice_btn.config(
                text="● Voice",
                bg=GREEN_BG if CONTROLLER.ready else SURFACE,
                fg=GREEN if CONTROLLER.ready else FAINT,
                state="normal" if CONTROLLER.ready else "disabled",
            )

        if mode == "text":
            self.kb_btn.config(text="Send", bg=BLUE, fg="#06131c")
        else:
            self.kb_btn.config(text="Type", bg=SURFACE, fg=TEXT)

        if mode == "auto":
            self.auto_btn.config(
                text="■ Auto",
                bg=GREEN if auto_hearing else BLUE,
                fg="#041016",
                state="normal",
            )
        else:
            self.auto_btn.config(
                text="◎ Auto",
                bg=SURFACE,
                fg=BLUE if CONTROLLER.ready else FAINT,
                state="normal" if CONTROLLER.ready and mode in ("idle", "live") else "disabled",
            )

        if mode == "live":
            self.live_btn.config(text="■ Live", bg=RED, fg="white", state="normal")
        else:
            self.live_btn.config(
                text="◉ Live",
                bg=SURFACE,
                fg=TEXT if CONTROLLER.ready else FAINT,
                state="normal" if CONTROLLER.ready and mode in ("idle", "auto") else "disabled",
            )

        self.mute_btn.config(
            text="Unmute" if muted else "Mute",
            bg=RED if muted else SURFACE,
            fg="white" if muted else TEXT,
        )
        if status == "reading":
            self.shot_btn.config(text="SCAN", bg=AMBER, fg="#1a1200")
        else:
            self.shot_btn.config(text="OCR", bg=CARD, fg=MUTED)

        # Sync dropdowns with phone changes.
        if self.role_var.get() != snap.get("role"):
            self.role_var.set(snap.get("role"))
        topics = snap.get("topics") or config.TOPIC_NAMES
        tsig = "|".join(topics)
        if tsig != self._built_topics:
            close_all_dropdown_popups()
            self.topic_dd.set_options(topics)
            self._built_topics = tsig
        if self.topic_var.get() != snap.get("topic"):
            self.topic_var.set(snap.get("topic"))
        if self.amode_var.get() != snap.get("answer_mode"):
            self.amode_var.set(snap.get("answer_mode"))
        if self.engine_var.get() != snap.get("engine"):
            self.engine_var.set(snap.get("engine"))
        if self.provider_var is not None and self.provider_var.get() != snap.get("provider"):
            self.provider_var.set(snap.get("provider"))
        want_w = self._wlabel(snap.get("whisper_device", "auto"))
        if self.whisper_var.get() != want_w:
            self.whisper_var.set(want_w)
        avail_stt = snap.get("stt_providers") or ["local"]
        ssig = "|".join(avail_stt)
        if ssig != self._built_stt:
            self.stt_dd.set_options([self._stt_label(p) for p in avail_stt])
            self._built_stt = ssig
        want_stt = self._stt_label(snap.get("stt_provider", "local"))
        if self.stt_var.get() != want_stt:
            self.stt_var.set(want_stt)
        if self.monitor_var is not None:
            want_m = self._mon_label(snap.get("screenshot_monitor", 1))
            if self.monitor_var.get() != want_m:
                self.monitor_var.set(want_m)
        self.mouse_var.set(bool(snap.get("mouse_control", False)))

        # Live one-line config summary strip.
        role_s = snap.get("role") or ""
        topic_s = snap.get("topic") or ""
        mode_s = (snap.get("answer_mode") or "").replace(" Interview", "")
        eng_s = snap.get("engine") or ""
        prov_s = snap.get("provider") or ""
        if eng_s == "online" and prov_s:
            eng_disp = "race" if "race" in prov_s.lower() else prov_s
        else:
            eng_disp = eng_s
        stt_s = snap.get("stt_provider") or "local"
        summary = " · ".join(x for x in (role_s, topic_s, mode_s, eng_disp, stt_s) if x)
        if self._cfg_summary.cget("text") != summary:
            self._cfg_summary.config(text=summary)

        # Question, answer, timing metadata (clamp Q so huge dumps never push Answer off-screen).
        q = snap.get("transcript", "")
        if q:
            q_lines = [ln.strip() for ln in q.splitlines() if ln.strip()]
            q_disp = " ".join(q_lines[:3])
            if len(q_lines) > 3 or len(q_disp) > 220:
                q_disp = q_disp[:219].rstrip() + "…"
            self.transcript_lbl.config(text=q_disp, fg=TEXT)
        ans = snap.get("answer", "")
        if ans:
            self._set_answer_text(ans, muted=False)
        elapsed = snap.get("elapsed", "")
        self.meta_lbl.config(text=elapsed)

        # Auto-mode Prev/Next navigation & background-hold controls.
        auto_nav = bool(snap.get("auto_nav", False))
        nav_count = int(snap.get("nav_count", 0))
        nav_idx = int(snap.get("nav_index", -1))
        nav_unread = int(snap.get("nav_unread", 0))
        if auto_nav:
            self._nav_btn.config(text="Nav ON", bg=ACCENT_DARK, fg="white")
            disp_i = (nav_count if nav_idx < 0 else nav_idx + 1) if nav_count else 0
            badge = f"{disp_i}/{nav_count}" if nav_count else "0/0"
            if nav_unread > 0:
                badge += f" +{nav_unread}"
            self._nav_lbl.config(text=badge, fg=GREEN if nav_unread > 0 else MUTED)
            self._nav_prev_btn.config(
                state="normal" if nav_count > 1 and disp_i > 1 else "disabled"
            )
            self._nav_next_btn.config(
                state="normal" if nav_count > 1 and disp_i < nav_count else "disabled"
            )
        else:
            self._nav_btn.config(text="Nav", bg=SURFACE, fg=MUTED)
            self._nav_lbl.config(text="", fg=FAINT)
            self._nav_prev_btn.config(state="normal" if nav_count > 0 else "disabled")
            self._nav_next_btn.config(state="normal" if nav_count > 0 else "disabled")

        # History drawer.
        hist = snap.get("history", [])
        self._update_history_label(len(hist))
        hsig = tuple(
            ((h.get("q") or "")[:60], (h.get("a") or "")[:60]) for h in hist[-12:]
        )
        if hsig != self._hist_sig:
            self._hist_sig = hsig
            self.history_list.config(state="normal")
            self.history_list.delete("1.0", "end")
            for h in reversed(hist[-12:]):
                self.history_list.insert("end", f"Q: {(h.get('q') or '')[:90]}\n", "q")
                self.history_list.insert("end", f"   {(h.get('a') or '')[:140]}\n\n", "a")
            self.history_list.config(state="disabled")

        self.root.after(200, self._refresh)

    def quit(self):
        self._persist_geometry()
        close_all_dropdown_popups()
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    def run(self):
        self.root.mainloop()
