"""Light & Dark frosted-glass design tokens, QSS generator, and Windows 11 DWM Mica/Acrylic hook."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import re
import sys
from typing import Any

from PySide6 import QtCore, QtGui, QtWidgets

_RGBA_RE = re.compile(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([0-9.]+))?\s*\)", re.I)


def qcolor(spec: str) -> QtGui.QColor:
    """Parse both #RRGGBB hex and CSS rgba(r, g, b, a) strings into a valid QColor."""
    m = _RGBA_RE.fullmatch((spec or "").strip())
    if m:
        r, g, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
        a = float(m.group(4)) if m.group(4) is not None else 1.0
        alpha = int(round(a * 255)) if a <= 1.0 else int(round(a))
        return QtGui.QColor(r, g, b, max(0, min(255, alpha)))
    return QtGui.QColor(spec)


@dataclass(frozen=True)
class ThemeTokens:
    name: str
    is_dark: bool
    bg_canvas_top: str
    bg_canvas_bottom: str
    glass_rail: str
    glass_card: str
    glass_popup: str
    glass_slot: str
    surface_input: str
    surface_hover: str
    surface_active: str
    border_glass: str
    border_subtle: str
    border_focus: str
    ink_primary: str
    ink_secondary: str
    ink_muted: str
    accent: str
    accent_hover: str
    accent_pressed: str
    accent_fg: str
    soft_bg: str
    soft_fg: str
    ok: str
    ok_bg: str
    warn: str
    warn_bg: str
    err: str
    err_bg: str
    monitor_bg: str
    timeline_bg: str


LIGHT_THEME = ThemeTokens(
    name="light",
    is_dark=False,
    bg_canvas_top="#F3F8FE",
    bg_canvas_bottom="#E5EFFB",
    glass_rail="rgba(255, 255, 255, 0.72)",
    glass_card="rgba(255, 255, 255, 0.84)",
    glass_popup="rgba(255, 255, 255, 0.95)",
    glass_slot="rgba(242, 248, 255, 0.72)",
    surface_input="rgba(244, 248, 253, 0.92)",
    surface_hover="rgba(37, 116, 234, 0.08)",
    surface_active="rgba(37, 116, 234, 0.14)",
    border_glass="rgba(176, 200, 228, 0.68)",
    border_subtle="rgba(195, 214, 236, 0.55)",
    border_focus="#2574EA",
    ink_primary="#0F243C",
    ink_secondary="#385472",
    ink_muted="#68829E",
    accent="#2574EA",
    accent_hover="#1A62CC",
    accent_pressed="#144FA8",
    accent_fg="#FFFFFF",
    soft_bg="rgba(37, 116, 234, 0.11)",
    soft_fg="#1854B0",
    ok="#127A52",
    ok_bg="rgba(18, 122, 82, 0.12)",
    warn="#B45A09",
    warn_bg="rgba(217, 119, 6, 0.13)",
    err="#C82828",
    err_bg="rgba(220, 38, 38, 0.12)",
    monitor_bg="#0B1322",
    timeline_bg="#101D30",
)

DARK_THEME = ThemeTokens(
    name="dark",
    is_dark=True,
    bg_canvas_top="#0C1422",
    bg_canvas_bottom="#121E33",
    glass_rail="rgba(17, 26, 43, 0.78)",
    glass_card="rgba(23, 35, 56, 0.84)",
    glass_popup="rgba(20, 32, 52, 0.96)",
    glass_slot="rgba(20, 32, 52, 0.62)",
    surface_input="rgba(14, 23, 38, 0.90)",
    surface_hover="rgba(93, 168, 255, 0.14)",
    surface_active="rgba(93, 168, 255, 0.22)",
    border_glass="rgba(92, 128, 175, 0.36)",
    border_subtle="rgba(82, 114, 158, 0.24)",
    border_focus="#5DA8FF",
    ink_primary="#EAF2FF",
    ink_secondary="#A9C1DF",
    ink_muted="#738CA8",
    accent="#4E9BFF",
    accent_hover="#6BB0FF",
    accent_pressed="#3684EB",
    accent_fg="#081322",
    soft_bg="rgba(78, 155, 255, 0.16)",
    soft_fg="#8CC2FF",
    ok="#4ADE80",
    ok_bg="rgba(74, 222, 128, 0.15)",
    warn="#FBBF24",
    warn_bg="rgba(251, 191, 36, 0.15)",
    err="#F87171",
    err_bg="rgba(248, 113, 113, 0.16)",
    monitor_bg="#070D17",
    timeline_bg="#0C1626",
)


THEME_MODES: tuple[str, ...] = ("system", "light", "dark")


def detect_system_dark() -> bool:
    """Detect OS dark mode via Qt6 styleHints first, falling back to Windows registry."""
    app = QtWidgets.QApplication.instance()
    if app is not None:
        try:
            scheme = app.styleHints().colorScheme()
            if scheme == QtCore.Qt.ColorScheme.Dark:
                return True
            if scheme == QtCore.Qt.ColorScheme.Light:
                return False
        except Exception:
            pass
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return int(val) == 0
        except OSError:
            pass
    return False


def _load_saved_theme_mode() -> str:
    try:
        import lyric_files

        mode = str(lyric_files.load_preferences().get("theme_mode") or "system").strip().lower()
        return mode if mode in THEME_MODES else "system"
    except Exception:
        return "system"


def _save_theme_mode(mode: str) -> None:
    try:
        import lyric_files

        lyric_files.save_preferences(theme_mode=mode)
    except Exception:
        pass


class ThemeManager(QtCore.QObject):
    """Global reactive light/dark/system theme manager."""

    changed = QtCore.Signal(object)
    mode_changed = QtCore.Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._mode: str = _load_saved_theme_mode()
        self._system_hooked: bool = False
        self._dialog_filter: _DialogChromeFilter | None = None
        self._tokens: ThemeTokens = self._resolve_tokens(self._mode)

    def _resolve_tokens(self, mode: str) -> ThemeTokens:
        if mode == "dark":
            return DARK_THEME
        if mode == "light":
            return LIGHT_THEME
        return DARK_THEME if detect_system_dark() else LIGHT_THEME

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def tokens(self) -> ThemeTokens:
        return self._tokens

    def set_mode(self, mode: str, *, persist: bool = True) -> None:
        norm = str(mode or "system").strip().lower()
        if norm not in THEME_MODES:
            norm = "system"
        mode_updated = norm != self._mode
        self._mode = norm
        if persist and mode_updated:
            _save_theme_mode(norm)
        new_tokens = self._resolve_tokens(norm)
        tokens_updated = new_tokens.name != self._tokens.name
        if tokens_updated:
            self._tokens = new_tokens
            self.apply_to_app()
            self.changed.emit(self._tokens)
        if mode_updated:
            self.mode_changed.emit(self._mode)

    def set_dark(self, dark: bool) -> None:
        self.set_mode("dark" if dark else "light")

    def toggle(self) -> None:
        self.set_dark(not self._tokens.is_dark)

    def cycle_mode(self) -> None:
        idx = THEME_MODES.index(self._mode) if self._mode in THEME_MODES else 0
        self.set_mode(THEME_MODES[(idx + 1) % len(THEME_MODES)])

    def _on_system_scheme_changed(self, _scheme: Any = None) -> None:
        if self._mode != "system":
            return
        new_tokens = self._resolve_tokens("system")
        if new_tokens.name != self._tokens.name:
            self._tokens = new_tokens
            self.apply_to_app()
            self.changed.emit(self._tokens)

    def apply_to_app(self) -> None:
        app = QtWidgets.QApplication.instance()
        if app is not None:
            if not self._system_hooked:
                self._system_hooked = True
                try:
                    app.styleHints().colorSchemeChanged.connect(self._on_system_scheme_changed)
                except Exception:
                    pass
                if self._dialog_filter is None:
                    self._dialog_filter = _DialogChromeFilter(self)
                    app.installEventFilter(self._dialog_filter)
                if self._mode == "system":
                    self._tokens = self._resolve_tokens("system")
            qss = build_stylesheet(self._tokens)
            if app.styleSheet() != qss:
                app.setStyleSheet(qss)
            # Sync base QPalette with active theme so native viewports/popups never flash light grey in dark mode
            t = self._tokens
            pal = app.palette()
            win_bg = QtGui.QColor(t.bg_canvas_bottom)
            base_bg = QtGui.QColor("#162338" if t.is_dark else "#FFFFFF")
            alt_bg = QtGui.QColor("#1B2B44" if t.is_dark else "#F4F8FD")
            ink_p = QtGui.QColor(t.ink_primary)
            ink_m = QtGui.QColor(t.ink_muted)
            acc = QtGui.QColor(t.accent)
            acc_fg = QtGui.QColor(t.accent_fg)
            pal.setColor(QtGui.QPalette.ColorRole.Window, win_bg)
            pal.setColor(QtGui.QPalette.ColorRole.WindowText, ink_p)
            pal.setColor(QtGui.QPalette.ColorRole.Base, base_bg)
            pal.setColor(QtGui.QPalette.ColorRole.AlternateBase, alt_bg)
            pal.setColor(QtGui.QPalette.ColorRole.Text, ink_p)
            pal.setColor(QtGui.QPalette.ColorRole.Button, base_bg)
            pal.setColor(QtGui.QPalette.ColorRole.ButtonText, ink_p)
            pal.setColor(QtGui.QPalette.ColorRole.PlaceholderText, ink_m)
            pal.setColor(QtGui.QPalette.ColorRole.Highlight, acc)
            pal.setColor(QtGui.QPalette.ColorRole.HighlightedText, acc_fg)
            app.setPalette(pal)
            tip_pal = QtWidgets.QToolTip.palette()
            tip_bg = QtGui.QColor("#162338" if self._tokens.is_dark else "#FBFDFF")
            tip_fg = QtGui.QColor(self._tokens.ink_primary)
            tip_pal.setColor(QtGui.QPalette.ColorRole.ToolTipBase, tip_bg)
            tip_pal.setColor(QtGui.QPalette.ColorRole.ToolTipText, tip_fg)
            QtWidgets.QToolTip.setPalette(tip_pal)
            # Sync Windows dark/light titlebar chrome on all open QDialog top-level windows
            for top in app.topLevelWidgets():
                if isinstance(top, QtWidgets.QDialog) and top.isVisible():
                    apply_dialog_chrome(top, dark=self._tokens.is_dark)


class _DialogChromeFilter(QtCore.QObject):
    """Automatically sync Windows DWM dark/light titlebar & rounded corners on every QDialog."""

    def __init__(self, manager: ThemeManager) -> None:
        super().__init__()
        self._manager = manager

    def eventFilter(self, obj: QtCore.QObject, event: QtCore.QEvent) -> bool:
        et = event.type()
        if et in (QtCore.QEvent.Type.Show, QtCore.QEvent.Type.WinIdChange) and isinstance(obj, QtWidgets.QDialog):
            apply_dialog_chrome(obj, dark=self._manager.tokens.is_dark)
        return False


def _hex_to_colorref(hex_color: str) -> int:
    c = QtGui.QColor(hex_color)
    return (c.blue() << 16) | (c.green() << 8) | c.red()


def apply_dialog_chrome(window: QtWidgets.QWidget, dark: bool = False) -> bool:
    """Apply Windows DWM immersive dark/light titlebar, caption tint, and rounded corners to dialogs."""
    if sys.platform != "win32":
        return False
    app = QtWidgets.QApplication.instance()
    if app is not None and app.platformName().lower() in ("offscreen", "minimal"):
        return False
    try:
        hwnd = int(window.winId())
        if not hwnd:
            return False
        dwmapi = ctypes.windll.dwmapi
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win10 2004+ / Win11)
        dark_val = ctypes.c_int(1 if dark else 0)
        res = dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33 -> DWMWCP_ROUND = 2 (Win11)
        round_val = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(round_val), ctypes.sizeof(round_val))
        # DWMWA_CAPTION_COLOR = 35 (Win11) — blend titlebar seamlessly with dialog canvas
        tokens = DARK_THEME if dark else LIGHT_THEME
        caption_val = ctypes.c_int(_hex_to_colorref(tokens.bg_canvas_top))
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption_val), ctypes.sizeof(caption_val))
        return res == 0
    except Exception:
        return False


THEME = ThemeManager()


def apply_windows_backdrop(window: QtWidgets.QWidget, dark: bool = False) -> bool:
    """Enable Windows 11 native Mica/Acrylic backdrop, rounded corners, and dark/light titlebar."""
    if sys.platform != "win32":
        return False
    try:
        hwnd = int(window.winId())
        dwmapi = ctypes.windll.dwmapi
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        dark_val = ctypes.c_int(1 if dark else 0)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33 -> DWMWCP_ROUND = 2
        round_val = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(round_val), ctypes.sizeof(round_val))
        # DWMWA_SYSTEMBACKDROP_TYPE = 38 -> 2 = Mica (MainWindow), 4 = Tabbed Mica Alt
        backdrop = ctypes.c_int(2)
        res = dwmapi.DwmSetWindowAttribute(hwnd, 38, ctypes.byref(backdrop), ctypes.sizeof(backdrop))
        return res == 0
    except Exception:
        return False


def ui_font(size: int = 10, bold: bool = False) -> QtGui.QFont:
    f = QtGui.QFont("Microsoft YaHei UI", size)
    if bold:
        f.setWeight(QtGui.QFont.Weight.DemiBold)
    return f


def mono_font(size: int = 9) -> QtGui.QFont:
    f = QtGui.QFont("Cascadia Mono", size)
    f.setStyleHint(QtGui.QFont.StyleHint.Monospace)
    return f


def build_stylesheet(t: ThemeTokens) -> str:
    return f"""
    QWidget {{
        font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
        font-size: 9.5pt;
        color: {t.ink_primary};
        selection-background-color: {t.accent};
        selection-color: {t.accent_fg};
    }}

    QDialog {{
        background-color: qlineargradient(
            x1: 0, y1: 0, x2: 0, y2: 1,
            stop: 0 {t.bg_canvas_top},
            stop: 1 {t.bg_canvas_bottom}
        );
    }}

    QLabel {{
        background: transparent;
        color: {t.ink_primary};
    }}
    QLabel[role="page-title"] {{
        font-size: 16pt;
        font-weight: 600;
        color: {t.ink_primary};
    }}
    QLabel[role="card-title"] {{
        font-size: 10.5pt;
        font-weight: 600;
        color: {t.ink_primary};
    }}
    QLabel[role="section-title"] {{
        font-size: 9.5pt;
        font-weight: 600;
        color: {t.soft_fg};
        padding-top: 2px;
    }}
    QLabel[role="subtitle"] {{
        font-size: 9pt;
        color: {t.ink_muted};
    }}
    QLabel[role="muted"] {{
        font-size: 8.5pt;
        color: {t.ink_muted};
    }}
    QLabel[role="mono"] {{
        font-family: "Cascadia Mono", "Consolas", monospace;
        font-size: 8.5pt;
        color: {t.ink_secondary};
    }}

    QFrame[role="glass-card"] {{
        background-color: {t.glass_card};
        border: 1px solid {t.border_glass};
        border-radius: 14px;
    }}
    QFrame[role="glass-slot"] {{
        background-color: {t.glass_slot};
        border: 1px dashed {t.border_glass};
        border-radius: 14px;
    }}
    QFrame[role="glass-rail"] {{
        background-color: {t.glass_rail};
        border-right: 1px solid {t.border_subtle};
    }}
    QFrame[role="divider"] {{
        background-color: {t.border_subtle};
        max-height: 1px;
        min-height: 1px;
    }}

    /* Flat rounded buttons */
    QPushButton {{
        background-color: {t.glass_card};
        color: {t.ink_primary};
        border: 1px solid {t.border_glass};
        border-radius: 10px;
        padding: 7px 14px;
        min-height: 20px;
        font-weight: 500;
    }}
    QPushButton:hover {{
        background-color: {t.surface_hover};
        border-color: {t.border_focus};
    }}
    QPushButton:pressed {{
        background-color: {t.surface_active};
    }}
    QPushButton:disabled {{
        opacity: 0.45;
        color: {t.ink_muted};
        background-color: {t.surface_input};
    }}

    QPushButton[variant="primary"] {{
        background-color: {t.accent};
        color: {t.accent_fg};
        border: 1px solid {t.accent};
        font-weight: 600;
    }}
    QPushButton[variant="primary"]:hover {{
        background-color: {t.accent_hover};
        border-color: {t.accent_hover};
    }}
    QPushButton[variant="primary"]:pressed {{
        background-color: {t.accent_pressed};
    }}

    QPushButton[variant="soft"] {{
        background-color: {t.soft_bg};
        color: {t.soft_fg};
        border: 1px solid transparent;
        font-weight: 600;
    }}
    QPushButton[variant="soft"]:hover {{
        background-color: {t.surface_active};
        border-color: {t.border_glass};
    }}

    QPushButton[variant="ghost"] {{
        background-color: transparent;
        color: {t.ink_secondary};
        border: 1px solid transparent;
    }}
    QPushButton[variant="ghost"]:hover {{
        background-color: {t.surface_hover};
        color: {t.ink_primary};
    }}

    QPushButton[variant="danger"] {{
        background-color: {t.err_bg};
        color: {t.err};
        border: 1px solid transparent;
        font-weight: 600;
    }}
    QPushButton[variant="danger"]:hover {{
        border-color: {t.err};
    }}
    QPushButton[variant="default"]:disabled,
    QPushButton[variant="soft"]:disabled,
    QPushButton[variant="primary"]:disabled,
    QPushButton[variant="ghost"]:disabled {{
        background-color: {t.surface_input};
        color: {t.ink_muted};
        border: 1px solid {t.border_subtle};
    }}

    QPushButton[variant="nav"] {{
        background-color: transparent;
        color: {t.ink_secondary};
        border: 1px solid transparent;
        border-radius: 11px;
        padding: 9px 12px;
        text-align: left;
        font-weight: 500;
    }}
    QPushButton[variant="nav"]:hover {{
        background-color: {t.surface_hover};
        color: {t.ink_primary};
    }}
    QPushButton[variant="nav"][active="true"] {{
        background-color: {t.surface_active};
        color: {t.soft_fg};
        border: 1px solid {t.border_glass};
        font-weight: 600;
    }}

    /* Flat rounded inputs */
    QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox {{
        background-color: {t.surface_input};
        color: {t.ink_primary};
        border: 1px solid {t.border_glass};
        border-radius: 10px;
        padding: 6px 11px;
    }}
    QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
        background: transparent;
        border: none;
        width: 18px;
    }}
    QSpinBox::up-button:hover, QSpinBox::down-button:hover, QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{
        background: {t.surface_hover};
        border-radius: 4px;
    }}
    QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
        border: 1.5px solid {t.border_focus};
        background-color: {t.glass_card};
    }}

    QComboBox {{
        background-color: {t.surface_input};
        color: {t.ink_primary};
        border: 1px solid {t.border_glass};
        border-radius: 10px;
        padding: 6px 28px 6px 11px;
        min-height: 20px;
    }}
    QComboBox:hover, QComboBox:focus {{
        border-color: {t.border_focus};
    }}
    QComboBox::drop-down {{
        border: none;
        width: 24px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {t.glass_popup};
        color: {t.ink_primary};
        border: 1px solid {t.border_glass};
        border-radius: 10px;
        padding: 4px;
        outline: none;
    }}
    QComboBox QAbstractItemView::item {{
        padding: 6px 10px;
        border-radius: 7px;
    }}
    QComboBox QAbstractItemView::item:selected {{
        background-color: {t.surface_active};
        color: {t.soft_fg};
    }}

    /* Clean flat tabs */
    QTabWidget::pane {{
        border: 1px solid {t.border_glass};
        border-radius: 12px;
        background-color: {t.glass_card};
        top: -1px;
    }}
    QTabBar::tab {{
        background: transparent;
        color: {t.ink_secondary};
        padding: 7px 14px;
        margin-right: 4px;
        border-radius: 9px;
        font-weight: 500;
    }}
    QTabBar::tab:hover {{
        background-color: {t.surface_hover};
        color: {t.ink_primary};
    }}
    QTabBar::tab:selected {{
        background-color: {t.surface_active};
        color: {t.soft_fg};
        font-weight: 600;
    }}

    /* Flat modern tables & trees */
    QTreeWidget, QTableWidget, QListWidget {{
        background-color: {t.surface_input};
        color: {t.ink_primary};
        border: 1px solid {t.border_subtle};
        border-radius: 11px;
        outline: none;
        padding: 4px;
    }}
    QTreeWidget::item, QListWidget::item {{
        padding: 6px 8px;
        border-radius: 7px;
    }}
    QTreeWidget::item:hover, QListWidget::item:hover {{
        background-color: {t.surface_hover};
    }}
    QTreeWidget::item:selected, QListWidget::item:selected {{
        background-color: {t.surface_active};
        color: {t.ink_primary};
    }}
    QHeaderView {{
        background-color: transparent;
        border: none;
    }}
    QHeaderView::section {{
        background-color: {t.surface_input};
        color: {t.ink_muted};
        border: none;
        border-bottom: 1px solid {t.border_subtle};
        padding: 6px 8px;
        font-weight: 600;
        font-size: 8.5pt;
    }}

    /* Minimal rounded progress bar */
    QProgressBar {{
        background-color: {t.surface_input};
        border: 1px solid {t.border_subtle};
        border-radius: 6px;
        min-height: 10px;
        max-height: 10px;
        text-align: center;
        color: transparent;
    }}
    QProgressBar::chunk {{
        background-color: {t.accent};
        border-radius: 5px;
    }}

    /* Minimal sliders */
    QSlider:horizontal {{
        min-height: 22px;
    }}
    QSlider::groove:horizontal {{
        height: 5px;
        background: {t.border_subtle};
        border-radius: 3px;
    }}
    QSlider::sub-page:horizontal {{
        background: {t.accent};
        border-radius: 3px;
    }}
    QSlider::handle:horizontal {{
        background: {t.accent};
        border: 2px solid {"#162338" if t.is_dark else "#FFFFFF"};
        width: 14px;
        height: 14px;
        margin: -6px 0;
        border-radius: 9px;
    }}
    QSlider::handle:horizontal:disabled {{
        background: {t.border_glass};
    }}

    /* Sleek thin scrollbars */
    QScrollArea {{
        background: transparent;
        border: none;
    }}
    QScrollArea > QWidget > QWidget {{
        background: transparent;
    }}
    QScrollArea::corner {{
        background: transparent;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 8px;
        margin: 2px;
    }}
    QScrollBar::handle:vertical {{
        background: {t.border_glass};
        border-radius: 4px;
        min-height: 28px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {t.ink_muted};
    }}
    QScrollBar:horizontal {{
        background: transparent;
        height: 8px;
        margin: 2px;
    }}
    QScrollBar::handle:horizontal {{
        background: {t.border_glass};
        border-radius: 4px;
        min-width: 28px;
    }}
    QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{
        background: none;
        border: none;
    }}

    QSplitter::handle {{
        background: transparent;
        width: 8px;
        height: 8px;
    }}

    QToolTip {{
        background-color: {"#162338" if t.is_dark else "#FBFDFF"};
        color: {t.ink_primary};
        border: 1px solid {t.border_glass};
        border-radius: 8px;
        padding: 6px 10px;
        font-size: 8.5pt;
        font-weight: 400;
    }}

    /* Unified liquid-glass styling for all QMessageBox prompts (B8) */
    QMessageBox {{
        background: qlineargradient(x1:0, y1:0, x2:0.5, y2:1,
            stop:0 {t.bg_canvas_top}, stop:1 {t.bg_canvas_bottom});
        color: {t.ink_primary};
    }}
    QMessageBox QLabel {{
        background: transparent;
        color: {t.ink_primary};
        font-size: 9.5pt;
        min-width: 260px;
    }}
    QMessageBox QPushButton {{
        background-color: {t.glass_card};
        color: {t.ink_primary};
        border: 1px solid {t.border_glass};
        border-radius: 9px;
        padding: 6px 16px;
        min-width: 74px;
        font-weight: 500;
    }}
    QMessageBox QPushButton:hover {{
        background-color: {t.surface_hover};
        border-color: {t.accent};
    }}
    QMessageBox QPushButton:pressed {{
        background-color: {t.surface_active};
    }}
    QMessageBox QPushButton:default {{
        background-color: {t.accent};
        color: {t.accent_fg};
        border: 1px solid {t.accent};
        font-weight: 600;
    }}
    QMessageBox QPushButton:default:hover {{
        background-color: {t.accent_hover};
        border-color: {t.accent_hover};
    }}
    """
