"""Unified light-blue / white desktop theme and reusable UI helpers for Utatsumugi (歌紡ぎ)."""
from __future__ import annotations

import ctypes
from pathlib import Path
import sys
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

ASSETS_DIR = Path(__file__).resolve().parent / "ui_assets"

# --- Color Palette (White, Light Blue, Deep Blue Ink, Clear Blue Primary) ---
BG_WINDOW = "#F4F8FC"       # Soft ice-white window shell
BG_SURFACE = "#FFFFFF"      # Pure white editor / table / dialog surface
BG_SUBTLE = "#EAF2FA"       # Light-blue toolbar / header / strip tint
BG_TINT = "#F7FAFE"         # Ultra-light tint for gutters / alternating rows
BG_HOVER = "#E6F0FB"        # Interactive hover surface
BG_SELECTED = "#D7E8FB"     # Active selection fill
BG_DISABLED = "#F1F5F9"     # Disabled control fill

BORDER = "#CBD9E8"          # Crisp 1px control border
BORDER_STRONG = "#9AB6D4"   # Hover border
BORDER_SUBTLE = "#DFEAF5"   # Hairline divider
BORDER_DISABLED = "#DDE6F0" # Disabled border
BORDER_FOCUS = "#1D6FE2"    # Clear blue focus border

INK_PRIMARY = "#102A43"     # Deep navy primary text
INK_SECONDARY = "#2F4E6F"   # Slate-blue secondary labels / headings
INK_MUTED = "#5E7994"       # Muted hints / line numbers / metadata
INK_DISABLED = "#94A8BD"    # Disabled text

PRIMARY = "#1D6FE2"         # Clear primary action blue
PRIMARY_HOVER = "#155BC0"
PRIMARY_PRESSED = "#10499C"
PRIMARY_BORDER = "#1862C9"
PRIMARY_SOFT = "#E7F1FD"    # Soft tinted blue button / active pill
PRIMARY_SOFT_HOVER = "#D7E8FB"
PRIMARY_SOFT_PRESSED = "#C4DDF9"
PRIMARY_SOFT_FG = "#134B9E"
PRIMARY_SOFT_BORDER = "#B2CEF0"
PRIMARY_DISABLED_BG = "#B7D1F5"
PRIMARY_DISABLED_FG = "#F4F8FF"

# Semantic states (preserving amber = review, green = modified/ready, red = error/overflow)
SUCCESS_FG = "#136F48"
SUCCESS_BG = "#E4F6EE"
SUCCESS_BORDER = "#89CEAE"

WARN_FG = "#9A4D09"
WARN_BG = "#FFF3DE"
WARN_BORDER = "#E5B466"

ERROR_FG = "#B42318"
ERROR_BG = "#FEECEC"
ERROR_BORDER = "#DF5353"

RUBY_NORMAL = "#235A97"     # Crisp readable blue for standard furigana
SELECTION_BG = "#C8E0FA"    # Text selection highlight
CURRENT_LINE_BG = "#F3F8FE" # Subtle active line tint in editor

_DPI_ENABLED = False
_ROOT_STATE: dict[int, dict] = {}

UI_FONT_CANDIDATES = ("Microsoft YaHei UI", "Segoe UI", "Microsoft YaHei")
JP_FONT_CANDIDATES = ("BIZ UDPGothic", "Meiryo", "Yu Gothic UI", "Meiryo UI", "Microsoft YaHei UI")
MONO_FONT_CANDIDATES = ("Cascadia Mono", "Consolas", "Courier New")


def enable_dpi_awareness() -> None:
    """Enable Windows System DPI awareness before Tk() is created."""
    global _DPI_ENABLED
    if _DPI_ENABLED or sys.platform != "win32":
        return
    _DPI_ENABLED = True
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _state(widget: tk.Misc) -> dict:
    root = widget.winfo_toplevel().nametowidget(".")
    key = id(root)
    info = _ROOT_STATE.get(key)
    if info is None:
        try:
            dpi = float(root.winfo_fpixels("1i"))
        except Exception:
            dpi = 96.0
        scale = max(1.0, min(2.0, dpi / 96.0))
        available = set(tkfont.families(root))
        ui_family = next((f for f in UI_FONT_CANDIDATES if f in available), "Microsoft YaHei UI")
        jp_family = next((f for f in JP_FONT_CANDIDATES if f in available), ui_family)
        mono_family = next((f for f in MONO_FONT_CANDIDATES if f in available), "Consolas")
        info = {
            "scale": scale,
            "ui_family": ui_family,
            "jp_family": jp_family,
            "mono_family": mono_family,
            "icons": {},
            "app_icon": None,
        }
        _ROOT_STATE[key] = info
    return info


def dpi_scale(widget: tk.Misc) -> float:
    return _state(widget)["scale"]


def px(widget: tk.Misc, value: float) -> int:
    return max(1, round(value * dpi_scale(widget)))


def ui_family(widget: tk.Misc) -> str:
    return _state(widget)["ui_family"]


def jp_family(widget: tk.Misc) -> str:
    return _state(widget)["jp_family"]


def ui_font(widget: tk.Misc, size: int = 9, weight: str = "normal") -> tuple:
    fam = ui_family(widget)
    return (fam, size, weight) if weight != "normal" else (fam, size)


def jp_font(widget: tk.Misc, size: int = 12, weight: str = "normal") -> tuple:
    fam = jp_family(widget)
    return (fam, size, weight) if weight != "normal" else (fam, size)


def mono_font(widget: tk.Misc, size: int = 9) -> tuple:
    return (_state(widget)["mono_family"], size)


def icon(widget: tk.Misc, name: str, kind: str = "action") -> tk.PhotoImage | None:
    """Load a cached DPI-appropriate PNG icon from ui_assets/ without runtime PIL."""
    st = _state(widget)
    size = (12 if st["scale"] >= 1.18 else 10) if kind == "dot" else (20 if st["scale"] >= 1.18 else 16)
    cache_key = f"{name}_{size}"
    if cache_key in st["icons"]:
        return st["icons"][cache_key]
    path = ASSETS_DIR / f"{cache_key}.png"
    if not path.is_file():
        st["icons"][cache_key] = None
        return None
    try:
        root = widget.winfo_toplevel().nametowidget(".")
        img = tk.PhotoImage(master=root, file=str(path))
    except tk.TclError:
        img = None
    st["icons"][cache_key] = img
    return img


def apply_window_icon(win: tk.Tk | tk.Toplevel) -> None:
    """Apply the Utatsumugi (歌紡ぎ) application icon to a window if available."""
    st = _state(win)
    ico_path = ASSETS_DIR / "app_icon.ico"
    if sys.platform == "win32" and ico_path.is_file():
        try:
            win.iconbitmap(default=str(ico_path))
            return
        except tk.TclError:
            pass
    if st["app_icon"] is None:
        png = ASSETS_DIR / "app_icon_64.png"
        if png.is_file():
            try:
                root = win.winfo_toplevel().nametowidget(".")
                st["app_icon"] = tk.PhotoImage(master=root, file=str(png))
            except tk.TclError:
                st["app_icon"] = False
        else:
            st["app_icon"] = False
    if st["app_icon"]:
        try:
            win.iconphoto(False, st["app_icon"])
        except tk.TclError:
            pass


def work_area(widget: tk.Misc) -> tuple[int, int, int, int]:
    """Return usable desktop work area (x, y, width, height) excluding taskbar."""
    if sys.platform == "win32":
        try:
            class RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                            ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
            rect = RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if w >= 640 and h >= 480:
                    return rect.left, rect.top, w, h
        except Exception:
            pass
    return 0, 0, widget.winfo_screenwidth(), max(480, widget.winfo_screenheight() - 48)


def fit_window(
    win: tk.Tk | tk.Toplevel,
    target_w: int,
    target_h: int,
    min_w: int | None = None,
    min_h: int | None = None,
    parent: tk.Misc | None = None,
    margin: int = 24,
) -> None:
    """Scale target/min sizes for current DPI, clamp inside work area, and center cleanly."""
    scale = dpi_scale(win)
    wx, wy, ww, wh = work_area(win)
    pad = round(margin * scale)
    max_w = max(480, ww - pad)
    max_h = max(360, wh - pad)
    w = min(round(target_w * scale), max_w)
    h = min(round(target_h * scale), max_h)
    if min_w is not None and min_h is not None:
        mw = min(round(min_w * scale), max_w)
        mh = min(round(min_h * scale), max_h)
        win.minsize(mw, mh)
        w = max(w, mw)
        h = max(h, mh)

    if parent is not None:
        try:
            parent.update_idletasks()
            px0 = parent.winfo_rootx() + (parent.winfo_width() - w) // 2
            py0 = parent.winfo_rooty() + (parent.winfo_height() - h) // 2
        except Exception:
            px0 = wx + (ww - w) // 2
            py0 = wy + (wh - h) // 2
    else:
        px0 = wx + (ww - w) // 2
        py0 = wy + (wh - h) // 2

    x = max(wx + 8, min(px0, wx + ww - w - 8))
    y = max(wy + 8, min(py0, wy + wh - h - 8))
    win.geometry(f"{w}x{h}+{x}+{y}")


def setup_toplevel(
    win: tk.Toplevel,
    title: str,
    parent: tk.Misc | None = None,
    target_w: int | None = None,
    target_h: int | None = None,
    min_w: int | None = None,
    min_h: int | None = None,
    modal: bool = False,
) -> tk.Toplevel:
    """Apply consistent theme background, icon, DPI-aware geometry, and modality to a dialog."""
    win.title(title)
    win.configure(bg=BG_WINDOW)
    apply_window_icon(win)
    if parent is not None:
        win.transient(parent.winfo_toplevel())
    if target_w is not None and target_h is not None:
        fit_window(win, target_w, target_h, min_w, min_h, parent=parent)
    elif min_w is not None and min_h is not None:
        scale = dpi_scale(win)
        _, _, ww, wh = work_area(win)
        win.minsize(min(round(min_w * scale), ww - 24), min(round(min_h * scale), wh - 24))
    if modal:
        win.grab_set()
    return win


def apply_theme(root: tk.Tk) -> ttk.Style:
    """Configure the unified white / light-blue / deep-blue ttk theme on root."""
    st = _state(root)
    scale = st["scale"]
    u_font = ui_font(root, 9)
    u_bold = ui_font(root, 9, "bold")
    u_small = ui_font(root, 8)
    u_title = ui_font(root, 12, "bold")
    u_section = ui_font(root, 10, "bold")
    j_table = jp_font(root, 9)

    root.configure(bg=BG_WINDOW)
    apply_window_icon(root)

    # Defaults inherited by all tk widgets & untouched dialogs (e.g. styles.py, cue.py)
    root.option_add("*Font", u_font)
    root.option_add("*Toplevel.background", BG_WINDOW)
    root.option_add("*Menu.background", BG_SURFACE)
    root.option_add("*Menu.foreground", INK_PRIMARY)
    root.option_add("*Menu.activeBackground", BG_SELECTED)
    root.option_add("*Menu.activeForeground", INK_PRIMARY)
    root.option_add("*TCombobox*Listbox.background", BG_SURFACE)
    root.option_add("*TCombobox*Listbox.foreground", INK_PRIMARY)
    root.option_add("*TCombobox*Listbox.selectBackground", PRIMARY)
    root.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")
    root.option_add("*TCombobox*Listbox.font", u_font)

    style = ttk.Style(root)
    style.theme_use("clam")

    pad_btn_x = px(root, 11)
    pad_btn_y = px(root, 5)
    pad_sm_x = px(root, 9)
    pad_sm_y = px(root, 4)
    pad_inp_x = px(root, 7)
    pad_inp_y = px(root, 4)

    # Base defaults
    style.configure(
        ".",
        font=u_font,
        background=BG_WINDOW,
        foreground=INK_PRIMARY,
        fieldbackground=BG_SURFACE,
        bordercolor=BORDER,
        focuscolor=BORDER_FOCUS,
        troughcolor=BG_SUBTLE,
    )

    # Frames & dividers
    style.configure("TFrame", background=BG_WINDOW)
    style.configure("Surface.TFrame", background=BG_SURFACE)
    style.configure("Subtle.TFrame", background=BG_SUBTLE)
    style.configure("Tint.TFrame", background=BG_TINT)
    style.configure("ErrorBar.TFrame", background=ERROR_BG)
    style.configure("OkBar.TFrame", background=SUCCESS_BG)
    style.configure("WarnBar.TFrame", background=WARN_BG)
    style.configure("Divider.TFrame", background=BORDER_SUBTLE)
    style.configure("TSeparator", background=BORDER_SUBTLE)

    # Labels
    style.configure("TLabel", background=BG_WINDOW, foreground=INK_PRIMARY, font=u_font)
    style.configure("Surface.TLabel", background=BG_SURFACE, foreground=INK_PRIMARY, font=u_font)
    style.configure("Subtle.TLabel", background=BG_SUBTLE, foreground=INK_PRIMARY, font=u_font)
    style.configure("Title.TLabel", background=BG_SURFACE, foreground=INK_PRIMARY, font=u_title)
    style.configure("DialogTitle.TLabel", background=BG_WINDOW, foreground=INK_PRIMARY, font=u_section)
    style.configure("Section.TLabel", background=BG_WINDOW, foreground=INK_PRIMARY, font=u_bold)
    style.configure("SurfaceSection.TLabel", background=BG_SURFACE, foreground=INK_PRIMARY, font=u_bold)
    style.configure("Note.TLabel", background=BG_WINDOW, foreground=INK_MUTED, font=u_small)
    style.configure("SurfaceMuted.TLabel", background=BG_SURFACE, foreground=INK_MUTED, font=u_small)
    style.configure("SubtleMuted.TLabel", background=BG_SUBTLE, foreground=INK_MUTED, font=u_small)
    style.configure("SurfacePath.TLabel", background=BG_SURFACE, foreground=INK_SECONDARY, font=u_font)
    style.configure("SurfaceOk.TLabel", background=BG_SURFACE, foreground=SUCCESS_FG, font=u_font)
    style.configure("SurfaceWarn.TLabel", background=BG_SURFACE, foreground=WARN_FG, font=u_font)
    style.configure("SurfaceErr.TLabel", background=BG_SURFACE, foreground=ERROR_FG, font=u_font)
    style.configure("Status.TLabel", background=BG_WINDOW, foreground=INK_SECONDARY, font=u_font)
    style.configure("StatusAccent.TLabel", background=BG_WINDOW, foreground=PRIMARY_SOFT_FG, font=u_font)
    style.configure("StatusOk.TLabel", background=BG_WINDOW, foreground=SUCCESS_FG, font=u_font)
    style.configure("StatusWarn.TLabel", background=BG_WINDOW, foreground=WARN_FG, font=u_font)
    style.configure("StatusErr.TLabel", background=BG_WINDOW, foreground=ERROR_FG, font=u_font)
    style.configure("InfoBar.TLabel", background=BG_SUBTLE, foreground=INK_SECONDARY, font=u_small)
    style.configure("InfoErr.TLabel", background=ERROR_BG, foreground=ERROR_FG, font=u_small)
    style.configure("BannerOk.TLabel", background=SUCCESS_BG, foreground=SUCCESS_FG, font=u_bold)
    style.configure("BannerWarn.TLabel", background=WARN_BG, foreground=WARN_FG, font=u_bold)
    style.configure("BannerSubtle.TLabel", background=BG_SUBTLE, foreground=INK_SECONDARY, font=u_bold)

    # Compact status pills (no heavy decorative cards, subtle crisp tags)
    pill_pad = (px(root, 7), px(root, 2))
    style.configure("PillInfo.TLabel", background=PRIMARY_SOFT, foreground=PRIMARY_SOFT_FG, font=u_small, padding=pill_pad)
    style.configure("PillOk.TLabel", background=SUCCESS_BG, foreground=SUCCESS_FG, font=u_small, padding=pill_pad)
    style.configure("PillWarn.TLabel", background=WARN_BG, foreground=WARN_FG, font=u_small, padding=pill_pad)
    style.configure("PillErr.TLabel", background=ERROR_BG, foreground=ERROR_FG, font=u_small, padding=pill_pad)
    style.configure("PillMuted.TLabel", background=BG_SUBTLE, foreground=INK_SECONDARY, font=u_small, padding=pill_pad)

    # Standard Secondary Button
    style.configure(
        "TButton",
        font=u_font,
        background=BG_SURFACE,
        foreground=INK_PRIMARY,
        bordercolor=BORDER,
        lightcolor=BG_SURFACE,
        darkcolor=BG_SURFACE,
        focuscolor=BORDER_FOCUS,
        borderwidth=1,
        relief="solid",
        padding=(pad_btn_x, pad_btn_y),
    )
    style.map(
        "TButton",
        background=[
            ("disabled", BG_DISABLED),
            ("pressed", BG_SELECTED),
            ("active", BG_HOVER),
        ],
        foreground=[
            ("disabled", INK_DISABLED),
            ("pressed", INK_PRIMARY),
            ("active", INK_PRIMARY),
        ],
        bordercolor=[
            ("disabled", BORDER_DISABLED),
            ("pressed", PRIMARY),
            ("focus", BORDER_FOCUS),
            ("active", BORDER_STRONG),
        ],
        lightcolor=[
            ("disabled", BG_DISABLED),
            ("pressed", BG_SELECTED),
            ("active", BG_HOVER),
        ],
        darkcolor=[
            ("disabled", BG_DISABLED),
            ("pressed", BG_SELECTED),
            ("active", BG_HOVER),
        ],
    )

    # Compact Toolbar Button
    style.configure(
        "Compact.TButton",
        font=u_font,
        background=BG_SURFACE,
        foreground=INK_PRIMARY,
        bordercolor=BORDER,
        lightcolor=BG_SURFACE,
        darkcolor=BG_SURFACE,
        focuscolor=BORDER_FOCUS,
        borderwidth=1,
        relief="solid",
        padding=(pad_sm_x, pad_sm_y),
    )
    style.map(
        "Compact.TButton",
        background=[
            ("disabled", BG_DISABLED),
            ("pressed", BG_SELECTED),
            ("active", BG_HOVER),
        ],
        foreground=[("disabled", INK_DISABLED)],
        bordercolor=[
            ("disabled", BORDER_DISABLED),
            ("pressed", PRIMARY),
            ("focus", BORDER_FOCUS),
            ("active", BORDER_STRONG),
        ],
        lightcolor=[
            ("disabled", BG_DISABLED),
            ("pressed", BG_SELECTED),
            ("active", BG_HOVER),
        ],
        darkcolor=[
            ("disabled", BG_DISABLED),
            ("pressed", BG_SELECTED),
            ("active", BG_HOVER),
        ],
    )

    # Subtle Ghost / Toggle Button (low visual weight for secondary toggles)
    style.configure(
        "Ghost.TButton",
        font=u_small,
        background=BG_SUBTLE,
        foreground=INK_SECONDARY,
        bordercolor=BG_SUBTLE,
        lightcolor=BG_SUBTLE,
        darkcolor=BG_SUBTLE,
        focuscolor=BORDER_FOCUS,
        borderwidth=1,
        relief="flat",
        padding=(px(root, 7), px(root, 3)),
    )
    style.map(
        "Ghost.TButton",
        background=[
            ("disabled", BG_DISABLED),
            ("pressed", BG_SELECTED),
            ("active", BG_HOVER),
        ],
        foreground=[("disabled", INK_DISABLED), ("active", INK_PRIMARY)],
        bordercolor=[("focus", BORDER_FOCUS), ("active", BORDER)],
    )

    # Soft Blue Secondary Accent Button (for key workflows like 注音 / 背景剪辑)
    style.configure(
        "Soft.TButton",
        font=u_font,
        background=PRIMARY_SOFT,
        foreground=PRIMARY_SOFT_FG,
        bordercolor=PRIMARY_SOFT_BORDER,
        lightcolor=PRIMARY_SOFT,
        darkcolor=PRIMARY_SOFT,
        focuscolor=BORDER_FOCUS,
        borderwidth=1,
        relief="solid",
        padding=(pad_btn_x, pad_btn_y),
    )
    style.map(
        "Soft.TButton",
        background=[
            ("disabled", BG_DISABLED),
            ("pressed", PRIMARY_SOFT_PRESSED),
            ("active", PRIMARY_SOFT_HOVER),
        ],
        foreground=[
            ("disabled", INK_DISABLED),
            ("pressed", PRIMARY_PRESSED),
            ("active", PRIMARY_SOFT_FG),
        ],
        bordercolor=[
            ("disabled", BORDER_DISABLED),
            ("focus", BORDER_FOCUS),
            ("active", PRIMARY),
        ],
        lightcolor=[
            ("disabled", BG_DISABLED),
            ("pressed", PRIMARY_SOFT_PRESSED),
            ("active", PRIMARY_SOFT_HOVER),
        ],
        darkcolor=[
            ("disabled", BG_DISABLED),
            ("pressed", PRIMARY_SOFT_PRESSED),
            ("active", PRIMARY_SOFT_HOVER),
        ],
    )

    # Primary Clear Blue Action Button
    style.configure(
        "Accent.TButton",
        font=u_bold,
        background=PRIMARY,
        foreground="#FFFFFF",
        bordercolor=PRIMARY_BORDER,
        lightcolor=PRIMARY,
        darkcolor=PRIMARY,
        focuscolor="#FFFFFF",
        borderwidth=1,
        relief="solid",
        padding=(px(root, 13), pad_btn_y),
    )
    style.map(
        "Accent.TButton",
        background=[
            ("disabled", PRIMARY_DISABLED_BG),
            ("pressed", PRIMARY_PRESSED),
            ("active", PRIMARY_HOVER),
        ],
        foreground=[
            ("disabled", PRIMARY_DISABLED_FG),
            ("active", "#FFFFFF"),
        ],
        bordercolor=[
            ("disabled", PRIMARY_DISABLED_BG),
            ("focus", "#0C3D86"),
            ("pressed", PRIMARY_PRESSED),
            ("active", PRIMARY_HOVER),
        ],
        lightcolor=[
            ("disabled", PRIMARY_DISABLED_BG),
            ("pressed", PRIMARY_PRESSED),
            ("active", PRIMARY_HOVER),
        ],
        darkcolor=[
            ("disabled", PRIMARY_DISABLED_BG),
            ("pressed", PRIMARY_PRESSED),
            ("active", PRIMARY_HOVER),
        ],
    )

    # Entries (normal + error state)
    style.configure(
        "TEntry",
        font=u_font,
        foreground=INK_PRIMARY,
        fieldbackground=BG_SURFACE,
        bordercolor=BORDER,
        lightcolor=BG_SURFACE,
        darkcolor=BG_SURFACE,
        insertcolor=PRIMARY,
        selectbackground=SELECTION_BG,
        selectforeground=INK_PRIMARY,
        padding=(pad_inp_x, pad_inp_y),
    )
    style.map(
        "TEntry",
        fieldbackground=[
            ("disabled", BG_DISABLED),
            ("readonly", BG_TINT),
        ],
        foreground=[
            ("disabled", INK_DISABLED),
            ("readonly", INK_SECONDARY),
        ],
        bordercolor=[
            ("disabled", BORDER_DISABLED),
            ("focus", BORDER_FOCUS),
            ("hover", BORDER_STRONG),
        ],
        lightcolor=[
            ("disabled", BG_DISABLED),
            ("readonly", BG_TINT),
            ("focus", BORDER_FOCUS),
        ],
        darkcolor=[
            ("disabled", BG_DISABLED),
            ("readonly", BG_TINT),
            ("focus", BORDER_FOCUS),
        ],
    )

    style.configure(
        "Error.TEntry",
        font=u_font,
        foreground=ERROR_FG,
        fieldbackground=ERROR_BG,
        bordercolor=ERROR_BORDER,
        lightcolor=ERROR_BORDER,
        darkcolor=ERROR_BORDER,
        insertcolor=ERROR_FG,
        selectbackground="#F9C9C9",
        selectforeground=ERROR_FG,
        padding=(pad_inp_x, pad_inp_y),
    )
    style.map(
        "Error.TEntry",
        fieldbackground=[("disabled", BG_DISABLED), ("!disabled", ERROR_BG)],
        foreground=[("disabled", INK_DISABLED), ("!disabled", ERROR_FG)],
        bordercolor=[("disabled", BORDER_DISABLED), ("focus", ERROR_FG), ("!disabled", ERROR_BORDER)],
        lightcolor=[("focus", ERROR_FG), ("!disabled", ERROR_BORDER)],
        darkcolor=[("focus", ERROR_FG), ("!disabled", ERROR_BORDER)],
    )

    # Japanese-font Entry (for furigana input)
    style.configure(
        "Ruby.TEntry",
        font=jp_font(root, 12),
        foreground=INK_PRIMARY,
        fieldbackground=BG_SURFACE,
        bordercolor=BORDER,
        lightcolor=BG_SURFACE,
        darkcolor=BG_SURFACE,
        insertcolor=PRIMARY,
        selectbackground=SELECTION_BG,
        selectforeground=INK_PRIMARY,
        padding=(px(root, 8), px(root, 5)),
    )
    style.map(
        "Ruby.TEntry",
        fieldbackground=[("disabled", BG_DISABLED)],
        foreground=[("disabled", INK_DISABLED)],
        bordercolor=[("disabled", BORDER_DISABLED), ("focus", BORDER_FOCUS), ("hover", BORDER_STRONG)],
        lightcolor=[("focus", BORDER_FOCUS), ("!focus", BG_SURFACE)],
        darkcolor=[("focus", BORDER_FOCUS), ("!focus", BG_SURFACE)],
    )

    style.configure(
        "RubyError.TEntry",
        font=jp_font(root, 12),
        foreground=ERROR_FG,
        fieldbackground=ERROR_BG,
        bordercolor=ERROR_BORDER,
        lightcolor=ERROR_BORDER,
        darkcolor=ERROR_BORDER,
        insertcolor=ERROR_FG,
        padding=(px(root, 8), px(root, 5)),
    )

    # Combobox
    style.configure(
        "TCombobox",
        font=u_font,
        foreground=INK_PRIMARY,
        fieldbackground=BG_SURFACE,
        background=BG_SUBTLE,
        bordercolor=BORDER,
        lightcolor=BG_SURFACE,
        darkcolor=BG_SURFACE,
        arrowcolor=INK_SECONDARY,
        arrowsize=px(root, 13),
        padding=(pad_inp_x, pad_inp_y),
    )
    style.map(
        "TCombobox",
        fieldbackground=[
            ("disabled", BG_DISABLED),
            ("readonly", "!disabled", BG_SURFACE),
        ],
        foreground=[
            ("disabled", INK_DISABLED),
            ("readonly", "!disabled", INK_PRIMARY),
        ],
        background=[
            ("disabled", BG_DISABLED),
            ("pressed", BG_SELECTED),
            ("active", BG_HOVER),
        ],
        bordercolor=[
            ("disabled", BORDER_DISABLED),
            ("focus", BORDER_FOCUS),
            ("active", BORDER_STRONG),
        ],
        arrowcolor=[
            ("disabled", INK_DISABLED),
            ("active", PRIMARY),
        ],
        selectbackground=[
            ("readonly", BG_SURFACE),
        ],
        selectforeground=[
            ("readonly", INK_PRIMARY),
        ],
    )

    # Spinbox (also benefits cue.py)
    style.configure(
        "TSpinbox",
        font=u_font,
        foreground=INK_PRIMARY,
        fieldbackground=BG_SURFACE,
        background=BG_SUBTLE,
        bordercolor=BORDER,
        lightcolor=BG_SURFACE,
        darkcolor=BG_SURFACE,
        arrowcolor=INK_SECONDARY,
        padding=(pad_inp_x, pad_inp_y),
    )
    style.map(
        "TSpinbox",
        fieldbackground=[("disabled", BG_DISABLED)],
        foreground=[("disabled", INK_DISABLED)],
        bordercolor=[("disabled", BORDER_DISABLED), ("focus", BORDER_FOCUS)],
    )

    # Checkbutton & Radiobutton (base, surface, subtle variants)
    for prefix, bg_c in (("", BG_WINDOW), ("Surface.", BG_SURFACE), ("Subtle.", BG_SUBTLE)):
        for widget_cls in ("TCheckbutton", "TRadiobutton"):
            sname = f"{prefix}{widget_cls}"
            style.configure(
                sname,
                font=u_font,
                background=bg_c,
                foreground=INK_PRIMARY,
                indicatorbackground=BG_SURFACE,
                indicatorforeground="#FFFFFF",
                indicatorcolor=BG_SURFACE,
                indicatormargin=(0, 0, px(root, 5), 0),
                focuscolor=BORDER_FOCUS,
                padding=(px(root, 2), px(root, 2)),
            )
            style.map(
                sname,
                background=[("active", bg_c), ("disabled", bg_c)],
                foreground=[("disabled", INK_DISABLED), ("active", INK_PRIMARY)],
                indicatorbackground=[
                    ("disabled", BG_DISABLED),
                    ("selected", PRIMARY),
                    ("active", BG_HOVER),
                ],
                indicatorcolor=[
                    ("disabled", BG_DISABLED),
                    ("selected", PRIMARY),
                    ("active", BG_HOVER),
                ],
                indicatorforeground=[
                    ("disabled", INK_DISABLED),
                    ("selected", "#FFFFFF"),
                ],
            )

    # Treeview
    row_h = max(px(root, 26), tkfont.Font(root, font=j_table).metrics("linespace") + px(root, 8))
    style.configure(
        "Treeview",
        font=j_table,
        background=BG_SURFACE,
        fieldbackground=BG_SURFACE,
        foreground=INK_PRIMARY,
        bordercolor=BORDER,
        borderwidth=0,
        relief="flat",
        rowheight=row_h,
    )
    style.map(
        "Treeview",
        background=[("selected", BG_SELECTED)],
        foreground=[("selected", INK_PRIMARY)],
    )
    style.configure(
        "Treeview.Heading",
        font=u_bold,
        background=BG_SUBTLE,
        foreground=INK_SECONDARY,
        bordercolor=BORDER_SUBTLE,
        lightcolor=BG_SUBTLE,
        darkcolor=BG_SUBTLE,
        borderwidth=1,
        relief="flat",
        padding=(px(root, 8), px(root, 6)),
    )
    style.map(
        "Treeview.Heading",
        background=[("pressed", BG_SELECTED), ("active", BG_HOVER)],
        foreground=[("active", INK_PRIMARY)],
    )

    # Progressbar
    style.configure(
        "Horizontal.TProgressbar",
        background=PRIMARY,
        troughcolor=BG_SUBTLE,
        bordercolor=BORDER,
        lightcolor=PRIMARY,
        darkcolor=PRIMARY,
        thickness=px(root, 10),
    )

    # Scrollbars
    for orient in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
        style.configure(
            orient,
            background="#C2D5E8",
            troughcolor=BG_TINT,
            bordercolor=BG_TINT,
            lightcolor="#C2D5E8",
            darkcolor="#C2D5E8",
            arrowcolor=INK_MUTED,
            arrowsize=px(root, 12),
            gripcount=0,
            relief="flat",
            width=px(root, 13),
        )
        style.map(
            orient,
            background=[
                ("disabled", BG_SUBTLE),
                ("pressed", PRIMARY),
                ("active", "#95B7DB"),
            ],
            arrowcolor=[
                ("disabled", BORDER),
                ("active", INK_PRIMARY),
            ],
        )

    # Panedwindow
    style.configure("TPanedwindow", background=BG_WINDOW)
    style.configure("Sash", sashthickness=px(root, 6), gripcount=0, background=BG_WINDOW)

    # Studio Workflow Shell & Card / Slot / Dark Monitor accents
    style.configure("Card.TFrame", background=BG_SURFACE, bordercolor=BORDER, borderwidth=1, relief="solid")
    style.configure("Slot.TFrame", background=BG_TINT, bordercolor=BORDER_STRONG, borderwidth=1, relief="solid")
    style.configure("Dark.TFrame", background="#0F1B2D")
    style.configure("Dark.TLabel", background="#0F1B2D", foreground="#E2EDF9", font=u_small)
    style.configure("DarkMono.TLabel", background="#0F1B2D", foreground="#9CC3F0", font=mono_font(root, 9))
    style.configure("SlotTitle.TLabel", background=BG_TINT, foreground=PRIMARY_SOFT_FG, font=u_bold)
    style.configure("SlotNote.TLabel", background=BG_TINT, foreground=INK_MUTED, font=u_small)

    step_pad = (px(root, 10), px(root, 5))
    style.configure(
        "Step.TButton",
        font=u_font,
        background=BG_SUBTLE,
        foreground=INK_SECONDARY,
        bordercolor=BG_SUBTLE,
        lightcolor=BG_SUBTLE,
        darkcolor=BG_SUBTLE,
        focuscolor=BORDER_FOCUS,
        borderwidth=1,
        relief="solid",
        padding=step_pad,
    )
    style.map(
        "Step.TButton",
        background=[("pressed", BG_SELECTED), ("active", BG_HOVER)],
        foreground=[("active", INK_PRIMARY)],
        bordercolor=[("focus", BORDER_FOCUS), ("active", BORDER)],
    )
    style.configure(
        "StepActive.TButton",
        font=u_bold,
        background=BG_SURFACE,
        foreground=PRIMARY_SOFT_FG,
        bordercolor=PRIMARY,
        lightcolor=BG_SURFACE,
        darkcolor=BG_SURFACE,
        focuscolor=BORDER_FOCUS,
        borderwidth=1,
        relief="solid",
        padding=step_pad,
    )
    style.map(
        "StepActive.TButton",
        background=[("pressed", PRIMARY_SOFT), ("active", BG_SURFACE)],
        foreground=[("active", PRIMARY)],
        bordercolor=[("active", PRIMARY)],
    )

    style.configure("TNotebook", background=BG_WINDOW, borderwidth=0, tabmargins=(0, 0, 0, 0))
    style.configure(
        "TNotebook.Tab",
        font=u_font,
        background=BG_SUBTLE,
        foreground=INK_SECONDARY,
        bordercolor=BORDER_SUBTLE,
        padding=(px(root, 10), px(root, 5)),
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", BG_SURFACE), ("active", BG_HOVER)],
        foreground=[("selected", PRIMARY_SOFT_FG), ("active", INK_PRIMARY)],
    )

    # Keep scale cached if anything inspects it
    st["rowheight"] = row_h
    return style


def middle_ellipsis(text: str, max_chars: int = 64) -> str:
    """Truncate long file paths in the middle while keeping drive context and filename start+ext."""
    if not text or len(text) <= max_chars:
        return text
    if max_chars < 14:
        return text[:max_chars]
    sep_idx = max(text.rfind("\\"), text.rfind("/"))
    if sep_idx != -1:
        tail = text[sep_idx:]  # includes leading separator + filename
        if len(tail) + 10 < max_chars:
            head_len = max_chars - len(tail) - 1
            return text[:head_len] + "…" + tail
        # Filename itself is long: keep short drive/root prefix + full or middle-truncated filename
        prefix = text[:3] + "…" if len(text) >= 3 and text[1] == ":" else "…"
        avail = max_chars - len(prefix) - 1  # -1 for separator
        fname = tail[1:]
        if avail >= 14:
            if len(fname) <= avail:
                return f"{prefix}{text[sep_idx]}{fname}"
            keep_head = max(6, int(avail * 0.62))
            keep_tail = max(5, avail - keep_head - 1)
            return f"{prefix}{text[sep_idx]}{fname[:keep_head]}…{fname[-keep_tail:]}"
    head = (max_chars - 1) // 2
    tail = max_chars - 1 - head
    return text[:head] + "…" + text[-tail:]


class Tooltip:
    """Lightweight floating tooltip for full file paths and helpful hints."""

    def __init__(self, widget: tk.Misc, text_or_var, delay_ms: int = 320):
        self.widget = widget
        self.source = text_or_var
        self.delay_ms = delay_ms
        self._after_id = None
        self._tip: tk.Toplevel | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")
        widget.bind("<Destroy>", self.hide, add="+")

    def _current_text(self) -> str:
        if callable(self.source):
            return str(self.source() or "").strip()
        if isinstance(self.source, tk.Variable):
            return str(self.source.get() or "").strip()
        return str(self.source or "").strip()

    def _schedule(self, _event=None) -> None:
        self._cancel()
        if self._current_text():
            self._after_id = self.widget.after(self.delay_ms, self._show)

    def _cancel(self) -> None:
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None

    def _show(self) -> None:
        self._after_id = None
        text = self._current_text()
        if not text:
            return
        try:
            if not self.widget.winfo_exists():
                return
        except tk.TclError:
            return
        self.hide()
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        tip.configure(bg=BORDER_STRONG)
        inner = tk.Label(
            tip,
            text=text,
            bg=BG_SURFACE,
            fg=INK_PRIMARY,
            font=ui_font(self.widget, 8),
            justify="left",
            wraplength=px(self.widget, 560),
            padx=px(self.widget, 9),
            pady=px(self.widget, 6),
        )
        inner.pack(padx=1, pady=1)
        tip.update_idletasks()
        wx, wy, ww, wh = work_area(self.widget)
        tw, th = tip.winfo_reqwidth(), tip.winfo_reqheight()
        x = self.widget.winfo_rootx() + px(self.widget, 8)
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + px(self.widget, 6)
        if x + tw > wx + ww - 8:
            x = max(wx + 8, wx + ww - tw - 8)
        if y + th > wy + wh - 8:
            y = max(wy + 8, self.widget.winfo_rooty() - th - px(self.widget, 6))
        tip.wm_geometry(f"+{x}+{y}")
        self._tip = tip

    def hide(self, _event=None) -> None:
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except tk.TclError:
                pass
            self._tip = None


def bind_path_entry(entry: ttk.Entry, var: tk.StringVar) -> Tooltip:
    """Enhance a path Entry with end-alignment on programmatic changes and a full-path tooltip."""
    tip = Tooltip(entry, var)

    def reveal_tail(*_args):
        try:
            if not entry.winfo_exists():
                return
            if entry.focus_get() is not entry:
                entry.after_idle(_scroll_end)
        except tk.TclError:
            pass

    def _scroll_end():
        try:
            if entry.winfo_exists() and entry.focus_get() is not entry:
                entry.icursor("end")
                entry.xview_moveto(1.0)
        except tk.TclError:
            pass

    var.trace_add("write", reveal_tail)
    entry.bind("<FocusOut>", lambda _e: entry.after_idle(_scroll_end), add="+")
    entry.after_idle(_scroll_end)
    return tip


def bind_dynamic_wrap(label: tk.Widget, container: tk.Widget | None = None, pad: int = 24, minimum: int = 180) -> None:
    """Keep a label's wraplength synced to its container width."""
    host = container or label.master
    pad_px = px(label, pad)
    min_px = px(label, minimum)

    def _update(event=None):
        try:
            if not label.winfo_exists():
                return
            w = (event.width if event is not None and event.width > 1 else host.winfo_width()) - pad_px
            if w >= min_px:
                label.configure(wraplength=w)
        except tk.TclError:
            pass

    host.bind("<Configure>", _update, add="+")
    host.after_idle(_update)


class FocusBox(tk.Frame):
    """Crisp 1px bordered container that highlights with clear blue on focus or red on error."""

    def __init__(self, parent: tk.Misc, bg: str = BG_SURFACE, border: str = BORDER):
        super().__init__(
            parent,
            bg=bg,
            highlightthickness=1,
            highlightbackground=border,
            highlightcolor=BORDER_FOCUS,
            bd=0,
        )
        self._default_border = border
        self._focused = False
        self._error = False

    def attach(self, widget: tk.Widget) -> None:
        widget.bind("<FocusIn>", self._on_focus_in, add="+")
        widget.bind("<FocusOut>", self._on_focus_out, add="+")

    def _refresh(self) -> None:
        if self._error:
            color = ERROR_FG if self._focused else ERROR_BORDER
        elif self._focused:
            color = BORDER_FOCUS
        else:
            color = self._default_border
        self.configure(highlightbackground=color, highlightcolor=color)

    def _on_focus_in(self, _event=None) -> None:
        self._focused = True
        self._refresh()

    def _on_focus_out(self, _event=None) -> None:
        self._focused = False
        self._refresh()

    def set_error(self, flag: bool) -> None:
        self._error = bool(flag)
        self._refresh()


def style_text_widget(widget: tk.Text, font_spec: tuple | None = None, pad_x: int = 10, pad_y: int = 8) -> None:
    """Apply clean surface, deep-blue text, blue caret, and comfortable selection to a tk.Text."""
    widget.configure(
        background=BG_SURFACE,
        foreground=INK_PRIMARY,
        insertbackground=PRIMARY,
        insertwidth=px(widget, 2),
        selectbackground=SELECTION_BG,
        selectforeground=INK_PRIMARY,
        inactiveselectbackground=BG_SUBTLE,
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
        padx=px(widget, pad_x),
        pady=px(widget, pad_y),
    )
    if font_spec is not None:
        widget.configure(font=font_spec)


def style_listbox(widget: tk.Listbox, font_spec: tuple | None = None) -> None:
    """Apply clean surface and blue selection styling to a tk.Listbox."""
    widget.configure(
        background=BG_SURFACE,
        foreground=INK_PRIMARY,
        selectbackground=BG_SELECTED,
        selectforeground=INK_PRIMARY,
        activestyle="none",
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
    )
    if font_spec is not None:
        widget.configure(font=font_spec)


class LineNumberGutter(tk.Canvas):
    """Lightweight synchronized line-number gutter for tk.Text with overflow markers."""

    def __init__(self, parent: tk.Misc, text_widget: tk.Text, font_spec: tuple | None = None):
        super().__init__(
            parent,
            width=px(parent, 44),
            background=BG_TINT,
            highlightthickness=0,
            bd=0,
            takefocus=0,
        )
        self.text = text_widget
        self.num_font = font_spec or mono_font(parent, 9)
        self.overflow_lines: set[int] = set()
        self._job = None
        for seq in ("<Configure>", "<KeyRelease>", "<ButtonRelease-1>", "<MouseWheel>"):
            self.text.bind(seq, self.schedule, add="+")
        self.bind("<Configure>", self.schedule, add="+")

    def set_overflow(self, lines: set[int]) -> None:
        self.overflow_lines = set(lines)
        self.schedule()

    def schedule(self, _event=None) -> None:
        if self._job is None:
            self._job = self.after_idle(self.redraw)

    def redraw(self) -> None:
        self._job = None
        try:
            if not self.winfo_exists() or not self.text.winfo_exists():
                return
            self.delete("all")
            total = int(self.text.index("end-1c").split(".")[0])
            digits = max(3, len(str(total)))
            needed = px(self, 16 + digits * 8)
            if int(float(self.cget("width"))) != needed:
                self.configure(width=needed)
            width = max(self.winfo_width(), needed)
            height = self.winfo_height()
            # Thin right hairline separator
            self.create_line(width - 1, 0, width - 1, max(height, 1), fill=BORDER_SUBTLE)

            current_line = int(self.text.index("insert").split(".")[0])
            index = self.text.index("@0,0")
            bar_w = max(2, px(self, 3))
            right_pad = px(self, 8)
            while True:
                dline = self.text.dlineinfo(index)
                if dline is None:
                    break
                y = dline[1]
                line_h = dline[3]
                if y > height:
                    break
                line_num = int(index.split(".")[0])
                is_over = line_num in self.overflow_lines
                is_curr = line_num == current_line
                if is_over:
                    self.create_rectangle(0, y, width - 1, y + line_h, fill=ERROR_BG, outline="")
                    self.create_rectangle(0, y, bar_w, y + line_h, fill=ERROR_BORDER, outline="")
                    fg = ERROR_FG
                elif is_curr:
                    self.create_rectangle(0, y, width - 1, y + line_h, fill=BG_SUBTLE, outline="")
                    fg = PRIMARY_SOFT_FG
                else:
                    fg = INK_MUTED
                self.create_text(
                    width - right_pad,
                    y + line_h // 2,
                    anchor="e",
                    text=str(line_num),
                    font=self.num_font,
                    fill=fg,
                )
                next_idx = self.text.index(f"{index}+1line")
                if next_idx == index:
                    break
                index = next_idx
        except tk.TclError:
            pass
