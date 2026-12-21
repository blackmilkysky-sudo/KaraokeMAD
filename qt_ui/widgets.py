"""Reusable frosted-glass flat widgets with natural animations for Utatsumugi (歌紡ぎ)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from PySide6 import QtCore, QtGui, QtWidgets

from qt_ui.theme import THEME, ThemeTokens


def _apply_soft_shadow(widget: QtWidgets.QWidget, blur: int = 24, y_offset: int = 6, alpha: int = 34) -> None:
    eff = QtWidgets.QGraphicsDropShadowEffect(widget)
    eff.setBlurRadius(blur)
    eff.setOffset(0, y_offset)
    eff.setColor(QtGui.QColor(15, 36, 60, alpha))
    widget.setGraphicsEffect(eff)


class PillButton(QtWidgets.QPushButton):
    """Flat rounded button following Utatsumugi UI Design Standard."""

    def __init__(self, text: str, variant: str = "default", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setProperty("variant", variant)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)

    def set_variant(self, variant: str) -> None:
        self.setProperty("variant", variant)
        self.style().unpolish(self)
        self.style().polish(self)


class StatusBadge(QtWidgets.QLabel):
    """Soft rounded status pill that never truncates to unreadable dots."""

    def __init__(self, text: str = "", tone: str = "info", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._tone = tone
        self.setObjectName("StatusBadge")
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        THEME.changed.connect(self._restyle)
        self.set_tone(tone, text)

    def set_tone(self, tone: str, text: str | None = None) -> None:
        self._tone = tone
        if text is not None:
            self.setText(text)
        self._restyle()

    def _restyle(self, *_args) -> None:
        t = THEME.tokens
        palette = {
            "ok": (t.ok_bg, t.ok),
            "warn": (t.warn_bg, t.warn),
            "err": (t.err_bg, t.err),
            "info": (t.soft_bg, t.soft_fg),
            "muted": (t.surface_input, t.ink_muted),
        }
        bg, fg = palette.get(self._tone, (t.soft_bg, t.soft_fg))
        self.setStyleSheet(
            f"#StatusBadge {{ background-color: {bg}; color: {fg}; border-radius: 10px; "
            f"padding: 3px 10px; font-size: 8.5pt; font-weight: 600; }}"
        )


class InfoHint(QtWidgets.QLabel):
    """Minimal circular '!' badge that reveals detailed explanation on hover — keeps UI calm and uncluttered."""

    def __init__(self, tip: str, symbol: str = "!", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(symbol, parent)
        self._tip = tip
        self.setObjectName("InfoHint")
        self.setFixedSize(18, 18)
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.setCursor(QtCore.Qt.CursorShape.WhatsThisCursor)
        self.setToolTip(tip)
        THEME.changed.connect(self._on_theme_changed)
        self._restyle(False)

    def _on_theme_changed(self, *_args) -> None:
        self._restyle(False)

    def set_hint(self, tip: str) -> None:
        self._tip = tip
        self.setToolTip(tip)
        self.setVisible(bool(tip))

    def _restyle(self, hovered: bool) -> None:
        t = THEME.tokens
        bg = t.surface_active if hovered else t.soft_bg
        fg = t.accent if hovered else t.ink_muted
        self.setStyleSheet(
            f"#InfoHint {{ background-color: {bg}; color: {fg}; border: 1px solid {t.border_subtle}; "
            f"border-radius: 9px; font-size: 8pt; font-weight: 700; padding: 0px; }}"
        )

    def enterEvent(self, event: QtGui.QEnterEvent) -> None:
        self._restyle(True)
        if self._tip:
            QtWidgets.QToolTip.showText(self.mapToGlobal(QtCore.QPoint(0, self.height() + 4)), self._tip, self)
        super().enterEvent(event)

    def leaveEvent(self, event: QtCore.QEvent) -> None:
        self._restyle(False)
        super().leaveEvent(event)


class ToggleSwitch(QtWidgets.QWidget):
    """Smooth animated capsule toggle switch (replaces retro square QCheckBox). Detailed hints live in '!' hover badge."""

    toggled = QtCore.Signal(bool)

    def __init__(
        self,
        checked: bool = False,
        label: str = "",
        description: str = "",
        parent: QtWidgets.QWidget | None = None,
        *,
        hint: str = "",
    ) -> None:
        super().__init__(parent)
        self._checked = bool(checked)
        self._pos = 1.0 if self._checked else 0.0
        self._anim = QtCore.QVariantAnimation(self)
        self._anim.setDuration(165)
        self._anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_anim_value)

        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 3, 0, 3)
        layout.setSpacing(10)

        self._track = _SwitchTrack(self)
        layout.addWidget(self._track, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)

        tip_text = (hint or description).strip()
        if label:
            self.title_lbl = QtWidgets.QLabel(label, self)
            self.title_lbl.setStyleSheet("font-weight: 500;")
            layout.addWidget(self.title_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        if tip_text:
            self.hint_badge = InfoHint(tip_text, parent=self)
            layout.addWidget(self.hint_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        layout.addStretch(1)

        THEME.changed.connect(self._on_theme_changed)

    def _on_theme_changed(self, *_args) -> None:
        self._track.update()

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, state: bool, animate: bool = True) -> None:
        state = bool(state)
        if state == self._checked:
            return
        self._checked = state
        if animate:
            self._anim.stop()
            self._anim.setStartValue(self._pos)
            self._anim.setEndValue(1.0 if state else 0.0)
            self._anim.start()
        else:
            self._pos = 1.0 if state else 0.0
            self._track.update()
        self.toggled.emit(self._checked)

    def _on_anim_value(self, val: float) -> None:
        self._pos = float(val)
        self._track.update()

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self.isEnabled():
            self.setChecked(not self._checked, animate=True)
        super().mouseReleaseEvent(event)


class _SwitchTrack(QtWidgets.QWidget):
    def __init__(self, owner: ToggleSwitch) -> None:
        super().__init__(owner)
        self._owner = owner
        self.setFixedSize(42, 24)

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        t = THEME.tokens
        frac = self._owner._pos

        off_c = QtGui.QColor("#B9CCE0" if not t.is_dark else "#334766")
        on_c = QtGui.QColor(t.accent)
        track_c = QtGui.QColor(
            round(off_c.red() + (on_c.red() - off_c.red()) * frac),
            round(off_c.green() + (on_c.green() - off_c.green()) * frac),
            round(off_c.blue() + (on_c.blue() - off_c.blue()) * frac),
        )
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(track_c)
        p.drawRoundedRect(QtCore.QRectF(0.5, 0.5, 41, 23), 11.5, 11.5)

        thumb_x = 3.0 + frac * 18.0
        p.setBrush(QtGui.QColor("#FFFFFF"))
        p.drawEllipse(QtCore.QRectF(thumb_x, 3.0, 18.0, 18.0))
        p.end()


class GlassCard(QtWidgets.QFrame):
    """Translucent frosted-glass card with concise title and '!' hover hint (no multi-line subtitle clutter)."""

    def __init__(
        self,
        title: str = "",
        subtitle: str = "",
        badge: StatusBadge | None = None,
        parent: QtWidgets.QWidget | None = None,
        *,
        hint: str = "",
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "glass-card")
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(16, 13, 16, 13)
        outer.setSpacing(10)

        tip_text = (hint or subtitle).strip()
        if title or tip_text or badge:
            head = QtWidgets.QHBoxLayout()
            head.setSpacing(8)
            if title:
                self.title_lbl = QtWidgets.QLabel(title, self)
                self.title_lbl.setProperty("role", "card-title")
                head.addWidget(self.title_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
            if tip_text:
                self.hint_badge = InfoHint(tip_text, parent=self)
                head.addWidget(self.hint_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
            head.addStretch(1)
            if badge is not None:
                head.addWidget(badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
            outer.addLayout(head)

        self.body = QtWidgets.QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(9)
        outer.addLayout(self.body)


class CollapsibleGlassCard(QtWidgets.QFrame):
    """Frosted-glass card that stays cleanly collapsed by default for secondary/advanced features."""

    toggled = QtCore.Signal(bool)

    def __init__(
        self,
        title: str,
        hint: str = "",
        badge: StatusBadge | None = None,
        expanded: bool = False,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._expanded = bool(expanded)
        self.setProperty("role", "glass-card")

        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(16, 11, 16, 11)
        outer.setSpacing(0)

        self._header = QtWidgets.QWidget(self)
        self._header.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        h_lay = QtWidgets.QHBoxLayout(self._header)
        h_lay.setContentsMargins(0, 2, 0, 2)
        h_lay.setSpacing(8)

        self.title_lbl = QtWidgets.QLabel(title, self._header)
        self.title_lbl.setProperty("role", "card-title")
        h_lay.addWidget(self.title_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        if hint:
            h_lay.addWidget(InfoHint(hint, parent=self._header), 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        h_lay.addStretch(1)
        if badge is not None:
            h_lay.addWidget(badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)

        self.chevron_btn = PillButton("收起 ▴" if self._expanded else "展开 ▾", variant="ghost", parent=self._header)
        self.chevron_btn.setStyleSheet("padding: 3px 9px; font-size: 8.5pt;")
        self.chevron_btn.clicked.connect(self.toggle)
        h_lay.addWidget(self.chevron_btn, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        self._header.mouseReleaseEvent = self._on_header_click
        outer.addWidget(self._header)

        self._content = QtWidgets.QWidget(self)
        self.body = QtWidgets.QVBoxLayout(self._content)
        self.body.setContentsMargins(0, 10, 0, 2)
        self.body.setSpacing(9)
        self._content.setVisible(self._expanded)
        outer.addWidget(self._content)

    def _on_header_click(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.toggle()

    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, state: bool) -> None:
        state = bool(state)
        if state == self._expanded:
            return
        self._expanded = state
        self._content.setVisible(state)
        self.chevron_btn.setText("收起 ▴" if state else "展开 ▾")
        self.toggled.emit(state)

    def toggle(self) -> None:
        self.set_expanded(not self._expanded)


class PathField(QtWidgets.QFrame):
    """Readable two-line file/folder selector — shows bold filename + full directory, never cryptic ellipsis."""

    changed = QtCore.Signal(str)

    def __init__(
        self,
        label: str,
        placeholder: str = "未选择文件",
        mode: str = "open_file",
        filters: str = "所有文件 (*.*)",
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._mode = mode
        self._filters = filters
        self._placeholder = placeholder
        self._value = ""
        self._start_dir_fn: Callable[[], str] | None = None

        self.setObjectName("PathField")
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 10, 8)
        lay.setSpacing(10)

        info_col = QtWidgets.QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(2)

        top_row = QtWidgets.QHBoxLayout()
        top_row.setSpacing(8)
        self.tag_lbl = QtWidgets.QLabel(label, self)
        self.tag_lbl.setProperty("role", "muted")
        self.name_lbl = QtWidgets.QLabel(placeholder, self)
        self.name_lbl.setStyleSheet("font-weight: 600;")
        self.name_lbl.setWordWrap(True)
        top_row.addWidget(self.tag_lbl, 0)
        top_row.addWidget(self.name_lbl, 1)
        info_col.addLayout(top_row)

        self.dir_lbl = QtWidgets.QLabel("", self)
        self.dir_lbl.setProperty("role", "muted")
        self.dir_lbl.setWordWrap(True)
        self.dir_lbl.setVisible(False)
        info_col.addWidget(self.dir_lbl)

        lay.addLayout(info_col, 1)

        self.pick_btn = PillButton("选择…", variant="soft", parent=self)
        self.pick_btn.clicked.connect(self.browse)
        self.clear_btn = PillButton("清空", variant="ghost", parent=self)
        self.clear_btn.clicked.connect(lambda: self.set_path(""))
        self.clear_btn.setVisible(False)
        lay.addWidget(self.pick_btn, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.clear_btn, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)

        THEME.changed.connect(self._restyle)
        self._restyle()

    def _restyle(self, *_args) -> None:
        t = THEME.tokens
        self.setStyleSheet(
            f"#PathField {{ background-color: {t.surface_input}; border: 1px solid {t.border_subtle}; border-radius: 11px; }}"
        )

    def set_start_dir_provider(self, fn: Callable[[], str]) -> None:
        self._start_dir_fn = fn

    def path(self) -> str:
        return self._value

    def set_path(self, value: str, emit: bool = True) -> None:
        val = (value or "").strip()
        self._value = val
        if not val:
            self.name_lbl.setText(self._placeholder)
            self.dir_lbl.setText("")
            self.dir_lbl.setVisible(False)
            self.clear_btn.setVisible(False)
            self.setToolTip("")
        else:
            p = Path(val)
            self.name_lbl.setText(p.name or val)
            self.dir_lbl.setText(str(p.parent) if p.parent != p else val)
            self.dir_lbl.setVisible(True)
            self.clear_btn.setVisible(True)
            self.setToolTip(val)
        if emit:
            self.changed.emit(val)

    def browse(self) -> None:
        init = self._start_dir_fn() if self._start_dir_fn else (str(Path(self._value).parent) if self._value else "")
        chosen = ""
        if self._mode == "open_dir":
            chosen = QtWidgets.QFileDialog.getExistingDirectory(self, f"选择{self.tag_lbl.text()}", init)
        elif self._mode == "save_file":
            chosen, _ = QtWidgets.QFileDialog.getSaveFileName(self, f"保存{self.tag_lbl.text()}", init, self._filters)
        else:
            chosen, _ = QtWidgets.QFileDialog.getOpenFileName(self, f"选择{self.tag_lbl.text()}", init, self._filters)
        if chosen:
            self.set_path(str(Path(chosen).resolve()))


class _MenuActionRow(QtWidgets.QFrame):
    """Properly sized clickable row for FrostedMenu — never clips title descenders or long text."""

    clicked = QtCore.Signal()

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        shortcut: str = "",
        danger: bool = False,
        enabled: bool = True,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._danger = danger
        self._hovered = False
        self.setEnabled(enabled)
        self.setObjectName("FrostedMenuRow")
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor if enabled else QtCore.Qt.CursorShape.ArrowCursor)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.MinimumExpanding, QtWidgets.QSizePolicy.Policy.Fixed)

        row = QtWidgets.QHBoxLayout(self)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(14)

        col = QtWidgets.QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(3)

        t = THEME.tokens
        self._t_lbl = QtWidgets.QLabel(title, self)
        self._t_lbl.setStyleSheet(
            f"background: transparent; font-size: 9.5pt; font-weight: 500; "
            f"color: {t.err if danger else (t.ink_primary if enabled else t.ink_muted)};"
        )
        col.addWidget(self._t_lbl)

        if subtitle:
            s_lbl = QtWidgets.QLabel(subtitle, self)
            s_lbl.setStyleSheet(f"background: transparent; font-size: 8.2pt; color: {t.ink_muted};")
            col.addWidget(s_lbl)

        row.addLayout(col, 1)

        if shortcut:
            k_lbl = QtWidgets.QLabel(shortcut, self)
            k_lbl.setStyleSheet(
                f"background: transparent; font-family: 'Cascadia Mono', Consolas; font-size: 8.2pt; color: {t.ink_muted};"
            )
            row.addWidget(k_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)

        self._apply_bg(False)

    def _apply_bg(self, hovered: bool) -> None:
        t = THEME.tokens
        bg = (t.err_bg if self._danger else t.surface_hover) if (hovered and self.isEnabled()) else "transparent"
        self.setStyleSheet(f"#FrostedMenuRow {{ background-color: {bg}; border-radius: 9px; }}")

    def enterEvent(self, event: QtGui.QEnterEvent) -> None:
        self._hovered = True
        self._apply_bg(True)
        super().enterEvent(event)

    def leaveEvent(self, event: QtCore.QEvent) -> None:
        self._hovered = False
        self._apply_bg(False)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self.isEnabled() and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class FrostedMenu(QtWidgets.QWidget):
    """Animated frosted-glass secondary popover menu (auto-sized, zero horizontal or vertical text clipping)."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent, QtCore.Qt.WindowType.Popup | QtCore.Qt.WindowType.FramelessWindowHint)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._outer = QtWidgets.QVBoxLayout(self)
        self._outer.setContentsMargins(10, 10, 10, 10)

        self._panel = QtWidgets.QFrame(self)
        self._panel.setObjectName("FrostedMenuPanel")
        self._panel.setMinimumWidth(260)
        _apply_soft_shadow(self._panel, blur=26, y_offset=8, alpha=46)
        self._outer.addWidget(self._panel)

        self._lay = QtWidgets.QVBoxLayout(self._panel)
        self._lay.setContentsMargins(6, 7, 6, 7)
        self._lay.setSpacing(2)

        self._anim_group: QtCore.QParallelAnimationGroup | None = None
        self._restyle()

    def _restyle(self) -> None:
        t = THEME.tokens
        self._panel.setStyleSheet(
            f"#FrostedMenuPanel {{ background-color: {t.glass_popup}; border: 1px solid {t.border_glass}; border-radius: 13px; }}"
        )

    def add_header(self, text: str) -> None:
        lbl = QtWidgets.QLabel(text, self._panel)
        lbl.setProperty("role", "muted")
        lbl.setContentsMargins(12, 4, 12, 4)
        self._lay.addWidget(lbl)

    def add_separator(self) -> None:
        line = QtWidgets.QFrame(self._panel)
        line.setProperty("role", "divider")
        self._lay.addSpacing(2)
        self._lay.addWidget(line)
        self._lay.addSpacing(2)

    def add_action(
        self,
        title: str,
        callback: Callable[[], None],
        subtitle: str = "",
        shortcut: str = "",
        danger: bool = False,
        enabled: bool = True,
    ) -> None:
        item = _MenuActionRow(title, subtitle=subtitle, shortcut=shortcut, danger=danger, enabled=enabled, parent=self._panel)

        def _trigger():
            self.close()
            QtCore.QTimer.singleShot(10, callback)

        item.clicked.connect(_trigger)
        self._lay.addWidget(item)

    def popup_under(self, anchor: QtWidgets.QWidget) -> None:
        pt = anchor.mapToGlobal(QtCore.QPoint(0, anchor.height() + 2))
        self.popup_at(pt)

    def popup_at(self, global_pos: QtCore.QPoint) -> None:
        self._restyle()
        self._panel.adjustSize()
        self.adjustSize()
        screen = QtGui.QGuiApplication.screenAt(global_pos) or QtGui.QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        x = min(global_pos.x() - 10, geo.right() - self.width())
        y = min(global_pos.y() - 6, geo.bottom() - self.height())
        x = max(geo.left(), x)
        y = max(geo.top(), y)
        end_pos = QtCore.QPoint(x, y)
        start_pos = QtCore.QPoint(x, max(geo.top(), y - 10))

        self.setWindowOpacity(0.0)
        self.move(start_pos)
        self.show()

        g = QtCore.QParallelAnimationGroup(self)
        a_op = QtCore.QPropertyAnimation(self, b"windowOpacity")
        a_op.setDuration(150)
        a_op.setStartValue(0.0)
        a_op.setEndValue(1.0)
        a_op.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)

        a_pos = QtCore.QPropertyAnimation(self, b"pos")
        a_pos.setDuration(165)
        a_pos.setStartValue(start_pos)
        a_pos.setEndValue(end_pos)
        a_pos.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)

        g.addAnimation(a_op)
        g.addAnimation(a_pos)
        self._anim_group = g
        g.start()


class FramelessTitleBar(QtWidgets.QWidget):
    """Unified translucent frameless title bar replacing the jarring native Win32 white bar."""

    def __init__(self, host_window: QtWidgets.QMainWindow, subtitle: str = "", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._host = host_window
        self.setFixedHeight(38)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, False)

        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(14, 0, 8, 0)
        lay.setSpacing(10)

        self.dot = QtWidgets.QLabel("◈", self)
        self.dot.setStyleSheet("font-size: 11pt; font-weight: 700;")
        self.title_lbl = QtWidgets.QLabel("歌紡ぎ", self)
        self.title_lbl.setStyleSheet("font-size: 9.5pt; font-weight: 700;")
        self.sub_lbl = QtWidgets.QLabel(subtitle or "Utatsumugi", self)
        self.sub_lbl.setProperty("role", "muted")

        lay.addWidget(self.dot, 0)
        lay.addWidget(self.title_lbl, 0)
        lay.addWidget(self.sub_lbl, 0)
        lay.addStretch(1)

        self.btn_min = self._win_btn("─", self._host.showMinimized)
        self.btn_max = self._win_btn("□", self._toggle_max)
        self.btn_close = self._win_btn("✕", self._host.close, is_close=True)
        for b in (self.btn_min, self.btn_max, self.btn_close):
            lay.addWidget(b, 0)

        THEME.changed.connect(self._restyle)
        self._restyle()

    def _win_btn(self, symbol: str, slot: Callable[[], None], is_close: bool = False) -> QtWidgets.QPushButton:
        b = QtWidgets.QPushButton(symbol, self)
        b.setFixedSize(36, 28)
        b.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        b.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        b.setProperty("win_close", "true" if is_close else "false")
        b.clicked.connect(slot)
        return b

    def _restyle(self, *_args) -> None:
        t = THEME.tokens
        self.dot.setStyleSheet(f"font-size: 11pt; font-weight: 700; color: {t.accent};")
        base = (
            f"QPushButton {{ background: transparent; border: none; border-radius: 8px; "
            f"color: {t.ink_secondary}; font-size: 9.5pt; padding: 0; }}"
            f"QPushButton:hover {{ background-color: {t.surface_hover}; color: {t.ink_primary}; }}"
        )
        close_css = (
            f"QPushButton {{ background: transparent; border: none; border-radius: 8px; "
            f"color: {t.ink_secondary}; font-size: 9.5pt; padding: 0; }}"
            f"QPushButton:hover {{ background-color: #E11D48; color: #FFFFFF; }}"
        )
        self.btn_min.setStyleSheet(base)
        self.btn_max.setStyleSheet(base)
        self.btn_close.setStyleSheet(close_css)

    def set_context_subtitle(self, text: str) -> None:
        self.sub_lbl.setText(text)

    def _toggle_max(self) -> None:
        if self._host.isMaximized():
            self._host.showNormal()
            self.btn_max.setText("□")
        else:
            self._host.showMaximized()
            self.btn_max.setText("❐")

    def mouseDoubleClickEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._toggle_max()
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            wh = self._host.windowHandle()
            if wh is not None and wh.startSystemMove():
                event.accept()
                return
        super().mousePressEvent(event)


class _ToastCard(QtWidgets.QFrame):
    closed = QtCore.Signal(object)

    def __init__(
        self,
        title: str,
        message: str,
        tone: str,
        detail: str,
        duration_ms: int,
        parent: QtWidgets.QWidget,
    ) -> None:
        super().__init__(parent)
        self._tone = tone
        self._detail_open = False
        self._dismissing = False
        self.setObjectName("ToastCardHost")
        self.setStyleSheet("#ToastCardHost { background: transparent; border: none; }")

        outer = QtWidgets.QVBoxLayout(self)
        # Reserve padding around the inner surface so the drop shadow never clips
        outer.setContentsMargins(10, 4, 10, 12)
        outer.setSpacing(0)

        self._surface = QtWidgets.QFrame(self)
        self._surface.setObjectName("ToastCard")
        self._surface.setMinimumWidth(320)
        self._surface.setMaximumWidth(440)
        _apply_soft_shadow(self._surface, blur=24, y_offset=6, alpha=42)
        outer.addWidget(self._surface)

        lay = QtWidgets.QVBoxLayout(self._surface)
        lay.setContentsMargins(14, 10, 12, 10)
        lay.setSpacing(4)

        head = QtWidgets.QHBoxLayout()
        head.setSpacing(8)
        self._title_lbl = QtWidgets.QLabel(title, self._surface)
        self._title_lbl.setWordWrap(True)
        head.addWidget(self._title_lbl, 1)

        close_btn = PillButton("✕", variant="ghost", parent=self._surface)
        close_btn.setFixedSize(26, 24)
        close_btn.setStyleSheet("padding: 0px; border: none; border-radius: 6px;")
        close_btn.clicked.connect(self.dismiss)
        head.addWidget(close_btn, 0)
        lay.addLayout(head)

        if message:
            m_lbl = QtWidgets.QLabel(message, self._surface)
            m_lbl.setProperty("role", "subtitle")
            m_lbl.setWordWrap(True)
            lay.addWidget(m_lbl)

        self._detail_box: QtWidgets.QPlainTextEdit | None = None
        if detail:
            det_btn = PillButton("展开详情 ▾", variant="ghost", parent=self._surface)
            det_btn.setStyleSheet("padding: 2px 6px; font-size: 8.5pt; text-align: left;")
            self._detail_box = QtWidgets.QPlainTextEdit(detail, self._surface)
            self._detail_box.setReadOnly(True)
            self._detail_box.setMaximumHeight(110)
            self._detail_box.setVisible(False)

            def _toggle():
                self._detail_open = not self._detail_open
                self._detail_box.setVisible(self._detail_open)
                det_btn.setText("收起详情 ▴" if self._detail_open else "展开详情 ▾")
                self._surface.adjustSize()
                self.adjustSize()
                if self.parent() is not None:
                    self.parent().adjustSize()

            det_btn.clicked.connect(_toggle)
            lay.addWidget(det_btn, 0, QtCore.Qt.AlignmentFlag.AlignLeft)
            lay.addWidget(self._detail_box)

        THEME.changed.connect(self._apply_toast_style)
        self._apply_toast_style()

        self._op = QtWidgets.QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._op)
        self._op.setOpacity(0.0)

        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.dismiss)
        if duration_ms > 0:
            self._timer.start(duration_ms)

        self.show()
        anim = QtCore.QPropertyAnimation(self._op, b"opacity", self)
        anim.setDuration(200)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
        anim.start()
        self._in_anim = anim

    def _apply_toast_style(self, *_args) -> None:
        t = THEME.tokens
        accent_map = {"ok": t.ok, "warn": t.warn, "error": t.err, "info": t.accent}
        accent = accent_map.get(self._tone, t.accent)
        self._surface.setStyleSheet(
            f"#ToastCard {{ background-color: {t.glass_popup}; border: 1px solid {t.border_glass}; "
            f"border-left: 4px solid {accent}; border-radius: 13px; }}"
        )
        self._title_lbl.setStyleSheet(f"font-weight: 600; color: {accent if self._tone == 'error' else t.ink_primary};")

    def dismiss(self) -> None:
        if self._dismissing:
            return
        self._dismissing = True
        self._timer.stop()
        anim = QtCore.QPropertyAnimation(self._op, b"opacity", self)
        anim.setDuration(160)
        anim.setStartValue(self._op.opacity())
        anim.setEndValue(0.0)
        anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
        anim.finished.connect(lambda: self.closed.emit(self))
        anim.start()
        self._out_anim = anim


class ToastManager(QtCore.QObject):
    """Floating top-right animated Toast notification stack (non-blocking errors, warnings, success)."""

    def __init__(self, host_window: QtWidgets.QWidget) -> None:
        super().__init__(host_window)
        self._host = host_window
        self._container = QtWidgets.QWidget(host_window)
        self._container.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self._container.setStyleSheet("background: transparent;")
        self._lay = QtWidgets.QVBoxLayout(self._container)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(0)
        self._cards: list[_ToastCard] = []
        self._host.installEventFilter(self)

    def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:
        if watched is self._host and event.type() == QtCore.QEvent.Type.Resize:
            self._reposition()
        return super().eventFilter(watched, event)

    def show_toast(
        self,
        title: str,
        message: str = "",
        tone: str = "info",
        detail: str = "",
        duration_ms: int | None = None,
    ) -> None:
        if duration_ms is None:
            duration_ms = 7500 if tone == "error" else (4800 if tone == "warn" else 3400)
        card = _ToastCard(title, message, tone, detail, duration_ms, self._container)
        card.closed.connect(self._remove_card)
        self._cards.append(card)
        self._lay.addWidget(card)
        # Dismiss animates; its completion cannot run until this event returns.
        # Evict overflowing cards immediately during rapid edits/saves/exports.
        while len(self._cards) > 4:
            self._remove_card(self._cards[0])
        self._container.show()
        self._container.raise_()
        self._reposition()

    def _remove_card(self, card: _ToastCard) -> None:
        if card in self._cards:
            self._cards.remove(card)
        self._lay.removeWidget(card)
        card.hide()
        card.deleteLater()
        self._reposition()
        if not self._cards:
            self._container.hide()

    def _reposition(self) -> None:
        self._container.adjustSize()
        margin = 20
        x = max(margin, self._host.width() - self._container.width() - margin)
        y = max(margin, self._host.height() - self._container.height() - margin)
        self._container.move(x, y)
        self._container.raise_()


class AnimatedStack(QtWidgets.QStackedWidget):
    """Stacked page container with subtle 180ms fade transition (safe under rapid step switching)."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._anim: QtCore.QPropertyAnimation | None = None
        self._anim_widget: QtWidgets.QWidget | None = None

    def setCurrentWidgetAnimated(self, widget: QtWidgets.QWidget) -> None:
        if self.currentWidget() is widget:
            return
        # Cleanly finish any in-flight fade so rapid clicks never strand a page at partial opacity
        if self._anim is not None:
            self._anim.stop()
            self._anim = None
        if self._anim_widget is not None:
            try:
                self._anim_widget.setGraphicsEffect(None)
            except RuntimeError:
                pass
            self._anim_widget = None

        self.setCurrentWidget(widget)
        eff = QtWidgets.QGraphicsOpacityEffect(widget)
        widget.setGraphicsEffect(eff)
        eff.setOpacity(0.0)
        anim = QtCore.QPropertyAnimation(eff, b"opacity", self)
        anim.setDuration(180)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
        self._anim_widget = widget

        def _done():
            try:
                widget.setGraphicsEffect(None)
            except RuntimeError:
                pass
            if self._anim_widget is widget:
                self._anim_widget = None

        anim.finished.connect(_done)
        self._anim = anim
        anim.start()


class SlotPlaceholder(QtWidgets.QFrame):
    """Compact single-row frosted ExtensionSlot reserved for GPT modules (detailed spec inside '!' tooltip)."""

    def __init__(
        self,
        slot_id: str,
        title: str,
        description: str,
        ctx_keys: tuple[str, ...],
        shell: Any,
        context: Any,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.slot_id = slot_id
        self.shell = shell
        self.ctx = context
        self.setProperty("role", "glass-slot")

        self._lay = QtWidgets.QVBoxLayout(self)
        self._lay.setContentsMargins(14, 9, 14, 9)
        self._lay.setSpacing(4)

        head = QtWidgets.QHBoxLayout()
        head.setSpacing(8)
        t_lbl = QtWidgets.QLabel(title, self)
        t_lbl.setStyleSheet("font-weight: 500;")
        head.addWidget(t_lbl, 0)
        tip_parts = [f"插槽：{slot_id}"] if slot_id else []
        if description:
            tip_parts.append(description)
        if ctx_keys:
            tip_parts.append(f"上下文键：{' · '.join(ctx_keys)}")
        tip = "\n".join(tip_parts)
        head.addWidget(InfoHint(tip, parent=self), 0)
        head.addStretch(1)
        head.addWidget(StatusBadge("预留", "muted", self), 0)
        self._lay.addLayout(head)

        if self.shell is not None and hasattr(self.shell, "_attach_slot"):
            self.shell._attach_slot(self)

    def mount_widget(self, factory: Callable[[QtWidgets.QWidget, Any, Any], QtWidgets.QWidget]) -> QtWidgets.QWidget:
        while self._lay.count():
            item = self._lay.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.setProperty("role", "glass-card")
        self.style().unpolish(self)
        self.style().polish(self)
        w = factory(self, self.ctx, self.shell)
        self._lay.addWidget(w)
        return w


class _ThemeGlyphButton(QtWidgets.QAbstractButton):
    """Icon-only vector button for theme mode selection (system / light / dark) with zero text."""

    def __init__(self, mode: str, tooltip: str, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.mode = mode
        self._active = False
        self._hovered = False
        self.setFixedSize(34, 28)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip)

    def set_active(self, active: bool) -> None:
        active = bool(active)
        if active != self._active:
            self._active = active
            self.update()

    def enterEvent(self, event: QtGui.QEnterEvent) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QtCore.QEvent) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        import math
        from qt_ui.theme import qcolor

        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        t = THEME.tokens

        rect = QtCore.QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
        if self._active:
            p.setPen(QtGui.QPen(qcolor(t.border_glass), 1.0))
            p.setBrush(qcolor(t.surface_active))
            p.drawRoundedRect(rect, 9.0, 9.0)
        elif self._hovered:
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(qcolor(t.surface_hover))
            p.drawRoundedRect(rect, 9.0, 9.0)

        fg = qcolor(t.accent if self._active else (t.ink_primary if self._hovered else t.ink_muted))
        cx, cy = self.width() / 2.0, self.height() / 2.0

        if self.mode == "system":
            # Crisp half-filled contrast circle (universal Follow-System icon)
            r = 6.2
            p.setPen(QtGui.QPen(fg, 1.5))
            p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            p.drawEllipse(QtCore.QPointF(cx, cy), r, r)
            path = QtGui.QPainterPath()
            path.moveTo(cx, cy - r)
            path.arcTo(QtCore.QRectF(cx - r, cy - r, r * 2, r * 2), 90.0, 180.0)
            path.closeSubpath()
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(fg)
            p.drawPath(path)
        elif self.mode == "light":
            # Crisp sun icon (center disc + 8 short rays)
            p.setPen(QtGui.QPen(fg, 1.5, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
            p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            p.drawEllipse(QtCore.QPointF(cx, cy), 3.4, 3.4)
            for k in range(8):
                ang = k * (math.pi / 4.0)
                x0 = cx + math.cos(ang) * 5.6
                y0 = cy + math.sin(ang) * 5.6
                x1 = cx + math.cos(ang) * 7.4
                y1 = cy + math.sin(ang) * 7.4
                p.drawLine(QtCore.QPointF(x0, y0), QtCore.QPointF(x1, y1))
        else:
            # Crisp crescent moon icon via subtracting an offset circle
            outer = QtGui.QPainterPath()
            outer.addEllipse(QtCore.QPointF(cx, cy), 6.2, 6.2)
            cut = QtGui.QPainterPath()
            cut.addEllipse(QtCore.QPointF(cx + 3.0, cy - 2.3), 5.3, 5.3)
            crescent = outer.subtracted(cut)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(fg)
            p.drawPath(crescent)
        p.end()


class ThemeModeButton(QtWidgets.QFrame):
    """Icon-only segmented frosted pill switching Follow System / Light / Dark without any text."""

    mode_selected = QtCore.Signal(str)

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ThemeModePill")
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(3, 3, 3, 3)
        lay.setSpacing(3)

        self._buttons: dict[str, _ThemeGlyphButton] = {}
        for mode, tip in (
            ("system", "跟随系统主题"),
            ("light", "浅色日间模式"),
            ("dark", "深色夜间模式"),
        ):
            btn = _ThemeGlyphButton(mode, tip, self)
            btn.clicked.connect(lambda _c=False, m=mode: self._pick(m))
            lay.addWidget(btn)
            self._buttons[mode] = btn

        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Fixed)
        THEME.changed.connect(self._restyle)
        THEME.mode_changed.connect(self._sync_active)
        self._restyle()
        self._sync_active(THEME.mode)

    def _pick(self, mode: str) -> None:
        THEME.set_mode(mode)
        self.mode_selected.emit(mode)

    def _sync_active(self, mode: str) -> None:
        for m, btn in self._buttons.items():
            btn.set_active(m == mode)

    def _restyle(self, *_args) -> None:
        t = THEME.tokens
        self.setStyleSheet(
            f"#ThemeModePill {{ background-color: {t.surface_input}; border: 1px solid {t.border_subtle}; border-radius: 12px; }}"
        )
        for btn in self._buttons.values():
            btn.update()
