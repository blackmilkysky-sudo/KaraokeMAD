"""Standalone PySide6 multi-singer & harmony color role editor for Utatsumugi (歌紡ぎ) Step 5.

Provides ``SingerRolesDialog(lines, settings=None, parent=None)``:
- Read-only handling of ``karaoke.parse_lrc`` ``Line`` objects (time in centiseconds,
  ``Line.number`` as true source line identifier, ``text`` and ``runs`` never modified).
- Left pane: virtualized lyric line list with original line number, centisecond time range,
  verbatim Japanese/kana/romaji text, combined color + text role badge, and non-intrusive
  bracketed-harmony suggestion indicator (never auto-modifies or splits lines).
- Right pane: role manager (default Lead / Second / Chorus / Harmony, add/delete/rename,
  before/after ``#RRGGBB`` color editing with validation and safe fallback on deleting
  in-use roles) + single-line karaoke sweep color schematic preview (explicitly noting that
  actual libass subtitle rendering is handled by the main studio).
- Multi-select batch assignment, undo stack (Ctrl+Z), revert session edits, reset defaults.
- On accept returns ``dialog.settings`` matching ``karaoke._role_styles`` v1 schema:
  ``{"version": 1, "roles": [...], "assignments": {"12": "lead"}}``.
  On cancel/close ``dialog.settings`` is ``None``.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
import re
from typing import Any

from PySide6 import QtCore, QtGui, QtWidgets

from qt_ui.theme import THEME, apply_windows_backdrop, build_stylesheet, mono_font, qcolor, ui_font
from qt_ui.widgets import GlassCard, PillButton

HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
BRACKET_HARMONY_RE = re.compile(r"[（(]([^()（）\r\n]{1,60})[）)]")
_CREDIT_BRACKET_RE = re.compile(
    r"^(?:cv(?:\s*[:：.\u3002]|\s+)|c\.v\.|feat\.|ft\.|声[优優]\s*[:：\s]|ver\.|version\b|arr\.|prod\.|edit\b|mix\b)",
    re.IGNORECASE,
)

DEFAULT_ROLES: tuple[dict[str, str], ...] = (
    {"id": "lead", "name": "主唱", "before": "#FFFFFF", "after": "#52CDFF"},
    {"id": "second", "name": "第二声部", "before": "#FFF4E6", "after": "#FF8A65"},
    {"id": "chorus", "name": "合唱", "before": "#FFFDE7", "after": "#FFD54F"},
    {"id": "harmony", "name": "和声", "before": "#F3E8FF", "after": "#C084FC"},
)

_EXTRA_ROLE_PALETTE: tuple[tuple[str, str], ...] = (
    ("#ECFDF5", "#34D399"),
    ("#FCE7F3", "#F472B6"),
    ("#E0F2FE", "#38BDF8"),
    ("#FEF3C7", "#FBBF24"),
    ("#EDE9FE", "#A78BFA"),
    ("#FFE4E6", "#FB7185"),
)


# --------------------------------------------------------------------------- Pure helpers
def normalize_hex_color(value: Any) -> str | None:
    """Validate and normalize a ``#RRGGBB`` color string; returns ``None`` if invalid."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not HEX_COLOR_RE.fullmatch(cleaned):
        return None
    return cleaned.upper()


def is_valid_hex_color(value: Any) -> bool:
    return normalize_hex_color(value) is not None


def format_centiseconds(cs: int) -> str:
    """Format centiseconds (1/100 s, as used by ``karaoke.Line``) into ``MM:SS.cc``."""
    val = max(0, int(cs))
    mins = val // 6000
    secs = (val // 100) % 60
    rem = val % 100
    return f"{mins:02d}:{secs:02d}.{rem:02d}"


def bracket_harmony_spans(text: str) -> list[tuple[int, int]]:
    """Return non-credit parenthesized (start, end) spans matching ``karaoke.bracket_harmony_spans``."""
    spans: list[tuple[int, int]] = []
    for m in BRACKET_HARMONY_RE.finditer(text or ""):
        inner = m.group(1).strip()
        if not inner or _CREDIT_BRACKET_RE.match(inner):
            continue
        spans.append((m.start(), m.end()))
    return spans


def has_bracket_harmony_hint(text: str) -> bool:
    """Detect parenthesized phrases like ``(Yeah)`` or ``（ずっと）`` as advisory hints only.

    Excludes non-singing credit annotations such as ``(CV.高森奈津美)`` or ``(feat. ...)``.
    """
    return bool(bracket_harmony_spans(text))


def default_roles_copy() -> list[dict[str, str]]:
    return [dict(r) for r in DEFAULT_ROLES]


@dataclass(frozen=True)
class _LineViewItem:
    row_index: int
    number: int
    key: str
    start_cs: int
    end_cs: int
    text: str
    harmony_hint: bool


# --------------------------------------------------------------------------- Local safe themed widgets
class _BadgePill(QtWidgets.QLabel):
    def __init__(self, text: str = "", tone: str = "info", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._tone = tone
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.restyle()

    def set_tone(self, tone: str, text: str | None = None) -> None:
        self._tone = tone
        if text is not None:
            self.setText(text)
        self.restyle()

    def restyle(self) -> None:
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
            f"background-color: {bg}; color: {fg}; border-radius: 10px; "
            f"padding: 3px 10px; font-size: 8.5pt; font-weight: 600;"
        )


class _HintBadge(QtWidgets.QLabel):
    def __init__(self, tip: str, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__("!", parent)
        self._tip = tip
        self._hovered = False
        self.setFixedSize(18, 18)
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.setCursor(QtCore.Qt.CursorShape.WhatsThisCursor)
        self.setToolTip(tip)
        self.restyle()

    def restyle(self) -> None:
        t = THEME.tokens
        bg = t.surface_active if self._hovered else t.soft_bg
        fg = t.accent if self._hovered else t.ink_muted
        self.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: 1px solid {t.border_subtle}; "
            f"border-radius: 9px; font-size: 8pt; font-weight: 700; padding: 0px;"
        )

    def enterEvent(self, event: QtGui.QEnterEvent) -> None:
        self._hovered = True
        self.restyle()
        if self._tip:
            QtWidgets.QToolTip.showText(self.mapToGlobal(QtCore.QPoint(0, self.height() + 4)), self._tip, self)
        super().enterEvent(event)

    def leaveEvent(self, event: QtCore.QEvent) -> None:
        self._hovered = False
        self.restyle()
        super().leaveEvent(event)


class _ColorSwatchButton(QtWidgets.QPushButton):
    """Flat rounded color chip that opens a QColorDialog."""

    def __init__(self, color_hex: str = "#FFFFFF", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__("", parent)
        self._color = normalize_hex_color(color_hex) or "#FFFFFF"
        self.setFixedSize(36, 30)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.restyle()

    def set_color(self, color_hex: str) -> None:
        norm = normalize_hex_color(color_hex)
        if norm:
            self._color = norm
            self.restyle()

    def restyle(self) -> None:
        t = THEME.tokens
        self.setStyleSheet(
            f"QPushButton {{ background-color: {self._color}; border: 1.5px solid {t.border_glass}; "
            f"border-radius: 8px; padding: 0px; }}"
            f"QPushButton:hover {{ border-color: {t.border_focus}; }}"
        )


class _KaraokePreviewStrip(QtWidgets.QWidget):
    """Single-line karaoke sweep color schematic (before/after colors on dark stage)."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._text: str = "歌紡ぎ · 声部颜色示意"
        self._before: str = "#FFFFFF"
        self._after: str = "#52CDFF"
        self._role_name: str = "主唱"
        self._inline_harmony: tuple[str, str, str] | None = None
        self._sweep_ratio: float = 0.55
        self.setMinimumHeight(74)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)

    def set_preview(
        self,
        text: str,
        before_hex: str,
        after_hex: str,
        role_name: str,
        inline_harmony: tuple[str, str, str] | None = None,
    ) -> None:
        self._text = text if text else "（选中歌词行后展示单行扫色示意）"
        self._before = normalize_hex_color(before_hex) or "#FFFFFF"
        self._after = normalize_hex_color(after_hex) or "#52CDFF"
        self._role_name = role_name or "声部"
        if inline_harmony is not None:
            hb, ha, hname = inline_harmony
            nb = normalize_hex_color(hb)
            na = normalize_hex_color(ha)
            self._inline_harmony = (nb, na, hname or "和声") if (nb and na) else None
        else:
            self._inline_harmony = None
        self.update()

    def set_sweep_ratio(self, ratio: float) -> None:
        self._sweep_ratio = max(0.0, min(1.0, float(ratio)))
        self.update()

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        t = THEME.tokens
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing, True)

        rect = QtCore.QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(qcolor(t.monitor_bg))
        p.setPen(QtGui.QPen(qcolor(t.border_glass), 1.0))
        p.drawRoundedRect(rect, 11.0, 11.0)

        # Subtle top-left role label chip
        f_tag = ui_font(8, bold=True)
        fm_tag = QtGui.QFontMetrics(f_tag)
        tag_text = f"{self._role_name} · 扫前 {self._before} → 扫后 {self._after}"
        if self._inline_harmony is not None and bracket_harmony_spans(self._text):
            tag_text += f"  |  括号局部：{self._inline_harmony[2]} ({self._inline_harmony[1]})"
        tag_w = min(int(rect.width() - 20), fm_tag.horizontalAdvance(tag_text) + 16)
        tag_rect = QtCore.QRectF(rect.left() + 10, rect.top() + 7, tag_w, 18)
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(255, 255, 255, 24))
        p.drawRoundedRect(tag_rect, 8.0, 8.0)
        p.setFont(f_tag)
        p.setPen(QtGui.QColor("#DCEBFF"))
        p.drawText(
            tag_rect.adjusted(6, 0, -6, 0),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_tag.elidedText(tag_text, QtCore.Qt.TextElideMode.ElideRight, max(10, tag_w - 12)),
        )

        # Single-line karaoke lyric schematic with outline + clipped swept/unswept halves
        text_rect = rect.adjusted(14, 28, -14, -8)
        font = QtGui.QFont("Microsoft YaHei UI", 14)
        font.setWeight(QtGui.QFont.Weight.Bold)
        fm = QtGui.QFontMetrics(font)
        display_text = fm.elidedText(self._text, QtCore.Qt.TextElideMode.ElideRight, max(30, int(text_rect.width())))
        text_w = fm.horizontalAdvance(display_text)
        start_x = text_rect.center().x() - text_w / 2.0
        baseline_y = text_rect.center().y() + (fm.ascent() - fm.descent()) / 2.0

        path = QtGui.QPainterPath()
        path.addText(start_x, baseline_y, font, display_text)

        # Draw crisp dark outline (#102445)
        outline_pen = QtGui.QPen(QtGui.QColor("#102445"), 3.6, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)
        p.setPen(outline_pen)
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        split_x = start_x + text_w * self._sweep_ratio

        # Unswept (before) half
        p.save()
        p.setClipRect(QtCore.QRectF(split_x, text_rect.top() - 4, rect.right() - split_x, text_rect.height() + 8))
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(self._before))
        p.drawPath(path)
        p.restore()

        # Swept (after) half
        p.save()
        p.setClipRect(QtCore.QRectF(rect.left(), text_rect.top() - 4, max(0.0, split_x - rect.left()), text_rect.height() + 8))
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor(self._after))
        p.drawPath(path)
        p.restore()

        # Optional inline bracket harmony color overlay inside parenthesized spans
        if self._inline_harmony is not None:
            h_before, h_after, _ = self._inline_harmony
            for s0, s1 in bracket_harmony_spans(display_text):
                x0 = start_x + fm.horizontalAdvance(display_text[:s0])
                x1 = start_x + fm.horizontalAdvance(display_text[:s1])
                if x1 <= x0:
                    continue
                if split_x < x1:
                    ux0 = max(x0, split_x)
                    p.save()
                    p.setClipRect(QtCore.QRectF(ux0, text_rect.top() - 4, max(0.0, x1 - ux0), text_rect.height() + 8))
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    p.setBrush(QtGui.QColor(h_before))
                    p.drawPath(path)
                    p.restore()
                if split_x > x0:
                    sx1 = min(x1, split_x)
                    p.save()
                    p.setClipRect(QtCore.QRectF(x0, text_rect.top() - 4, max(0.0, sx1 - x0), text_rect.height() + 8))
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    p.setBrush(QtGui.QColor(h_after))
                    p.drawPath(path)
                    p.restore()

        p.end()


# --------------------------------------------------------------------------- Models & Delegates
class _LyricLineModel(QtCore.QAbstractListModel):
    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._items: list[_LineViewItem] = []

    def rowCount(self, parent: QtCore.QModelIndex = QtCore.QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def data(self, index: QtCore.QModelIndex, role: int = QtCore.Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        item = self._items[index.row()]
        if role == QtCore.Qt.ItemDataRole.UserRole:
            return item
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return f"#{item.number} {format_centiseconds(item.start_cs)} {item.text}"
        return None

    def set_items(self, items: list[_LineViewItem]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def item_at(self, row: int) -> _LineViewItem | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def row_of_index(self, row_index: int) -> int:
        for i, item in enumerate(self._items):
            if item.row_index == row_index:
                return i
        return -1

    def notify_all_changed(self) -> None:
        if self._items:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._items) - 1, 0))


class _LyricLineDelegate(QtWidgets.QStyledItemDelegate):
    ROW_HEIGHT = 62

    def __init__(self, owner: "SingerRolesDialog", parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._owner = owner

    def sizeHint(self, _option: QtWidgets.QStyleOptionViewItem, _index: QtCore.QModelIndex) -> QtCore.QSize:
        return QtCore.QSize(320, self.ROW_HEIGHT)

    def paint(
        self,
        painter: QtGui.QPainter,
        option: QtWidgets.QStyleOptionViewItem,
        index: QtCore.QModelIndex,
    ) -> None:
        item: _LineViewItem | None = index.data(QtCore.Qt.ItemDataRole.UserRole)
        if item is None:
            return

        role = self._owner._role_for_line_key(item.key)
        t = THEME.tokens
        painter.save()
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)

        card = option.rect.adjusted(3, 3, -3, -3)
        selected = bool(option.state & QtWidgets.QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QtWidgets.QStyle.StateFlag.State_MouseOver)

        if selected:
            bg = qcolor(t.surface_active)
            border = qcolor(t.border_focus)
        elif hovered:
            bg = qcolor(t.surface_hover)
            border = qcolor(t.border_glass)
        else:
            bg = qcolor(t.glass_card)
            border = qcolor(t.border_subtle)

        painter.setBrush(bg)
        painter.setPen(QtGui.QPen(border, 1.4 if selected else 1.0))
        painter.drawRoundedRect(QtCore.QRectF(card), 10.0, 10.0)

        # Left color accent bar reflecting role 'after' color
        after_c = QtGui.QColor(role["after"])
        before_c = QtGui.QColor(role["before"])
        bar_rect = QtCore.QRectF(card.left() + 5, card.top() + 8, 4.5, card.height() - 16)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(after_c)
        painter.drawRoundedRect(bar_rect, 2.2, 2.2)

        left_x = card.left() + 16
        right_x = card.right() - 10

        # Role pill (color swatch + text name) on top-right
        top_y = card.top() + 7
        f_pill = ui_font(8, bold=True)
        fm_pill = QtGui.QFontMetrics(f_pill)
        role_label = role["name"]
        pill_w = fm_pill.horizontalAdvance(role_label) + 34
        pill_rect = QtCore.QRectF(right_x - pill_w, top_y, pill_w, 20)
        painter.setPen(QtGui.QPen(qcolor(t.border_subtle), 1.0))
        painter.setBrush(qcolor(t.surface_input))
        painter.drawRoundedRect(pill_rect, 10.0, 10.0)

        # Dual dot inside pill (before + after)
        dot1 = QtCore.QRectF(pill_rect.left() + 6, pill_rect.top() + 5, 10, 10)
        dot2 = QtCore.QRectF(pill_rect.left() + 14, pill_rect.top() + 5, 10, 10)
        painter.setPen(QtGui.QPen(QtGui.QColor("#102445"), 0.8))
        painter.setBrush(before_c)
        painter.drawEllipse(dot1)
        painter.setBrush(after_c)
        painter.drawEllipse(dot2)

        painter.setFont(f_pill)
        painter.setPen(qcolor(t.ink_primary))
        painter.drawText(
            QtCore.QRectF(pill_rect.left() + 27, pill_rect.top(), pill_w - 31, 20),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            role_label,
        )

        # Top-left: original line number + centisecond time range + optional bracket harmony hint
        f_mono = mono_font(8)
        fm_mono = QtGui.QFontMetrics(f_mono)
        meta_txt = f"#{item.number} · {format_centiseconds(item.start_cs)} – {format_centiseconds(item.end_cs)}"
        meta_w = min(fm_mono.horizontalAdvance(meta_txt) + 4, int(pill_rect.left() - left_x - 6))
        painter.setFont(f_mono)
        painter.setPen(qcolor(t.ink_muted))
        painter.drawText(
            QtCore.QRectF(left_x, top_y, max(0, meta_w), 20),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_mono.elidedText(meta_txt, QtCore.Qt.TextElideMode.ElideRight, max(0, meta_w)),
        )

        if item.harmony_hint:
            hx = left_x + meta_w + 6
            hint_txt = "建议核对和声"
            hw = fm_pill.horizontalAdvance(hint_txt) + 12
            if hx + hw < pill_rect.left() - 4:
                hrect = QtCore.QRectF(hx, top_y + 1, hw, 18)
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(qcolor(t.soft_bg))
                painter.drawRoundedRect(hrect, 8.5, 8.5)
                painter.setFont(f_pill)
                painter.setPen(qcolor(t.soft_fg))
                painter.drawText(hrect, QtCore.Qt.AlignmentFlag.AlignCenter, hint_txt)

        # Bottom row: verbatim lyric line (Japanese / kana / romaji kept intact)
        bot_y = top_y + 24
        f_lyric = ui_font(10, bold=False)
        fm_lyric = QtGui.QFontMetrics(f_lyric)
        painter.setFont(f_lyric)
        painter.setPen(qcolor(t.ink_primary))
        avail_w = max(20, right_x - left_x)
        painter.drawText(
            QtCore.QRectF(left_x, bot_y, avail_w, 22),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_lyric.elidedText(item.text, QtCore.Qt.TextElideMode.ElideRight, avail_w),
        )

        painter.restore()


# --------------------------------------------------------------------------- Main Dialog
class SingerRolesDialog(QtWidgets.QDialog):
    """Multi-singer and harmony color assignment editor for Step 5 lyrics.

    Parameters
    ----------
    lines:
        List of ``karaoke.Line`` objects (from ``karaoke.parse_lrc`` without ``notes``).
        Treated strictly read-only; empty lines are skipped.
    settings:
        Optional existing v1 singer-role settings dict. Never mutated in place.
    parent:
        Optional parent widget.
    """

    def __init__(
        self,
        lines: list[Any] | None,
        settings: dict[str, Any] | None = None,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("声部分色 · 歌紡ぎ")
        self.resize(1180, 720)
        self.setMinimumSize(860, 540)

        # Public output: dict on accept(), None on cancel/close
        self.settings: dict[str, Any] | None = None

        # Parse read-only non-empty lyric lines
        self._lines: list[_LineViewItem] = []
        self._line_keys: set[str] = set()
        self._parse_lines(lines)

        # Parse initial roles & assignments safely into working copies
        self._load_warnings: list[str] = []
        self._used_role_ids: set[str] = set()
        self._roles: list[dict[str, str]] = []
        self._assignments: dict[str, str] = {}
        self._inline_harmony_role: str = ""
        self._load_initial_settings(settings)

        # Snapshots for revert-session and step-by-step undo
        self._initial_roles: list[dict[str, str]] = copy.deepcopy(self._roles)
        self._initial_assignments: dict[str, str] = dict(self._assignments)
        self._initial_inline_harmony_role: str = self._inline_harmony_role
        self._undo_stack: list[tuple[list[dict[str, str]], dict[str, str], str]] = []

        self._selected_role_id: str = self._roles[0]["id"]
        self._role_filter: str = ""
        self._syncing_role_editor: bool = False
        self._color_error_msg: str = ""

        # Lifecycle & theme registries
        self._theme_connected: bool = False
        self._owns_local_qss: bool = False
        self._themed_badges: list[_BadgePill] = []
        self._themed_hints: list[_HintBadge] = []

        self._build_ui()
        self._apply_theme_styles()
        THEME.changed.connect(self._on_theme_changed)
        self._theme_connected = True

        self._refresh_role_list(preserve_role_id=self._selected_role_id)
        self._refresh_line_list(preserve_row_index=None)
        if self._load_warnings:
            self._show_banner("已自动修正输入配置中的异常项：" + "；".join(self._load_warnings), tone="warn")

    # ------------------------------------------------------------------ Parsing & Normalization
    def _parse_lines(self, lines: list[Any] | None) -> None:
        if not lines:
            return
        for raw in lines:
            if raw is None:
                continue
            text = str(getattr(raw, "text", "") or "")
            if not text.strip():
                continue  # Skip empty/whitespace-only lines
            runs = getattr(raw, "runs", None)
            if not runs:
                continue
            try:
                num = int(getattr(raw, "number"))
                start_cs = int(getattr(raw, "start"))
                end_cs = int(getattr(raw, "end"))
            except (TypeError, ValueError, IndexError):
                continue
            key = str(num)
            item = _LineViewItem(
                row_index=len(self._lines),
                number=num,
                key=key,
                start_cs=max(0, start_cs),
                end_cs=max(0, end_cs),
                text=text,
                harmony_hint=has_bracket_harmony_hint(text),
            )
            self._lines.append(item)
            self._line_keys.add(key)

    def _load_initial_settings(self, settings: dict[str, Any] | None) -> None:
        parsed_roles: list[dict[str, str]] = []
        seen_ids: set[str] = set()

        if isinstance(settings, dict):
            raw_roles = settings.get("roles")
            if isinstance(raw_roles, list):
                for idx, entry in enumerate(raw_roles):
                    if not isinstance(entry, dict):
                        continue
                    rid = str(entry.get("id") or "").strip()
                    if not rid or rid in seen_ids:
                        self._load_warnings.append("跳过空白或重复声部 ID")
                        continue
                    name = str(entry.get("name") or rid).strip() or rid
                    before = normalize_hex_color(entry.get("before"))
                    after = normalize_hex_color(entry.get("after"))
                    fallback_before, fallback_after = (
                        (DEFAULT_ROLES[idx]["before"], DEFAULT_ROLES[idx]["after"])
                        if idx < len(DEFAULT_ROLES)
                        else _EXTRA_ROLE_PALETTE[idx % len(_EXTRA_ROLE_PALETTE)]
                    )
                    if before is None:
                        self._load_warnings.append(f"声部「{name}」扫前色非法，已回退 {fallback_before}")
                        before = fallback_before
                    if after is None:
                        self._load_warnings.append(f"声部「{name}」扫后色非法，已回退 {fallback_after}")
                        after = fallback_after
                    seen_ids.add(rid)
                    parsed_roles.append({"id": rid, "name": name, "before": before, "after": after})

        if not parsed_roles:
            parsed_roles = default_roles_copy()
            seen_ids = {r["id"] for r in parsed_roles}

        self._roles = parsed_roles
        self._used_role_ids.update(seen_ids)
        default_id = self._roles[0]["id"]

        # Load assignments keyed strictly by str(Line.number), skipping empty/unknown lines & dangling role IDs
        raw_assign = settings.get("assignments") if isinstance(settings, dict) else None
        loaded_assign: dict[str, str] = {}
        if isinstance(raw_assign, dict):
            for k, v in raw_assign.items():
                sk = str(k).strip()
                sv = str(v).strip() if isinstance(v, str) else ""
                if sk not in self._line_keys:
                    continue
                if sv not in seen_ids:
                    self._load_warnings.append(f"行 #{sk} 引用了不存在的声部「{sv}」，已回退默认声部")
                    loaded_assign[sk] = default_id
                else:
                    loaded_assign[sk] = sv

        self._assignments = {}
        for item in self._lines:
            self._assignments[item.key] = loaded_assign.get(item.key, default_id)

        raw_inline = settings.get("inline_harmony_role") if isinstance(settings, dict) else None
        if isinstance(raw_inline, str) and raw_inline.strip():
            rid = raw_inline.strip()
            if rid in seen_ids:
                self._inline_harmony_role = rid
            else:
                self._load_warnings.append(f"局部括号和声引用了不存在的声部「{rid}」，已自动关闭")
                self._inline_harmony_role = ""
        else:
            self._inline_harmony_role = ""

    # ------------------------------------------------------------------ Helpers
    def _role_map(self) -> dict[str, dict[str, str]]:
        return {r["id"]: r for r in self._roles}

    def _role_for_line_key(self, key: str) -> dict[str, str]:
        rmap = self._role_map()
        rid = self._assignments.get(key)
        if rid and rid in rmap:
            return rmap[rid]
        return self._roles[0]

    def _next_role_id(self) -> str:
        n = 1
        while f"role_{n}" in self._used_role_ids:
            n += 1
        rid = f"role_{n}"
        self._used_role_ids.add(rid)
        return rid

    def _push_undo(self) -> None:
        self._undo_stack.append((copy.deepcopy(self._roles), dict(self._assignments), self._inline_harmony_role))
        if len(self._undo_stack) > 80:
            self._undo_stack.pop(0)

    def _make_badge(self, text: str, tone: str, parent: QtWidgets.QWidget) -> _BadgePill:
        b = _BadgePill(text, tone, parent)
        self._themed_badges.append(b)
        return b

    def _make_hint(self, tip: str, parent: QtWidgets.QWidget) -> _HintBadge:
        h = _HintBadge(tip, parent)
        self._themed_hints.append(h)
        return h

    def _attach_card_hint(self, card: GlassCard, tip: str) -> None:
        outer = card.layout()
        if outer is None or outer.count() == 0:
            return
        head = outer.itemAt(0).layout()
        if isinstance(head, QtWidgets.QHBoxLayout):
            head.insertWidget(1, self._make_hint(tip, card), 0, QtCore.Qt.AlignmentFlag.AlignVCenter)

    # ------------------------------------------------------------------ UI Build
    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header
        header = QtWidgets.QHBoxLayout()
        header.setSpacing(8)
        title_lbl = QtWidgets.QLabel("声部分色", self)
        title_lbl.setProperty("role", "page-title")
        header.addWidget(title_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(
            self._make_hint(
                "按原歌词行号（Line.number）为每行分配声部与扫色颜色；支持多选批量分配、新增/重命名/删除声部及撤销。\n"
                "括号内容仅提示建议核对和声，不会静默修改声部或拆分歌词行。所有修改仅在点击「确认」后返回给主界面。",
                self,
            ),
            0,
            QtCore.Qt.AlignmentFlag.AlignVCenter,
        )
        header.addStretch(1)

        self.summary_badge = self._make_badge("0 行", "info", self)
        self.harmony_badge = self._make_badge("括号提示 0 行", "muted", self)
        header.addWidget(self.summary_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.harmony_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # Non-blocking banner for validation warnings
        self.banner_lbl = QtWidgets.QLabel("", self)
        self.banner_lbl.setWordWrap(True)
        self.banner_lbl.setVisible(False)
        root.addWidget(self.banner_lbl)

        # Main splitter: Left lyric lines | Right role manager & color preview
        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter, 1)

        # ---------------- Left Pane: Lyric Lines ----------------
        left_card = GlassCard("歌词行", parent=splitter)
        self._attach_card_hint(
            left_card,
            "左侧以原行号 #N 作为唯一键，重复歌词互不串行；时间为百分之一秒（MM:SS.cc）。按住 Ctrl 或 Shift 可多选批量分配。",
        )
        left_card.body.setSpacing(7)

        search_row = QtWidgets.QHBoxLayout()
        search_row.setSpacing(6)
        self.search_edit = QtWidgets.QLineEdit(left_card)
        self.search_edit.setPlaceholderText("按行号、歌词（日文/假名/罗马音）或声部搜索…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_line_filter_changed)
        search_row.addWidget(self.search_edit, 1)

        self.role_filter_combo = QtWidgets.QComboBox(left_card)
        self.role_filter_combo.setMinimumWidth(124)
        self.role_filter_combo.currentIndexChanged.connect(self._on_role_filter_changed)
        search_row.addWidget(self.role_filter_combo, 0)
        left_card.body.addLayout(search_row)

        batch_row = QtWidgets.QHBoxLayout()
        batch_row.setSpacing(6)
        self.assign_role_combo = QtWidgets.QComboBox(left_card)
        self.assign_role_combo.setMinimumWidth(136)
        batch_row.addWidget(self.assign_role_combo, 0)

        self.btn_assign_selected = PillButton("分配给选中行", variant="primary", parent=left_card)
        self.btn_assign_selected.clicked.connect(self._on_assign_selected_clicked)
        batch_row.addWidget(self.btn_assign_selected, 0)

        self.btn_select_harmony_hints = PillButton("选中括号建议行", variant="soft", parent=left_card)
        self.btn_select_harmony_hints.setToolTip("仅选中含括号的歌词行供人工核对，不会自动改动声部或拆行")
        self.btn_select_harmony_hints.clicked.connect(self.select_harmony_hint_lines)
        batch_row.addWidget(self.btn_select_harmony_hints, 0)
        batch_row.addStretch(1)
        left_card.body.addLayout(batch_row)

        self.line_count_lbl = QtWidgets.QLabel("", left_card)
        self.line_count_lbl.setProperty("role", "muted")
        left_card.body.addWidget(self.line_count_lbl)

        self._line_stack = QtWidgets.QStackedWidget(left_card)
        left_card.body.addWidget(self._line_stack, 1)

        self._line_model = _LyricLineModel(self)
        self._line_delegate = _LyricLineDelegate(self, self)
        self.line_list = QtWidgets.QListView(self._line_stack)
        self.line_list.setModel(self._line_model)
        self.line_list.setItemDelegate(self._line_delegate)
        self.line_list.setUniformItemSizes(True)
        self.line_list.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.line_list.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.line_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.line_list.setMouseTracking(True)
        self.line_list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.line_list.selectionModel().selectionChanged.connect(self._on_line_selection_changed)
        self.line_list.selectionModel().currentChanged.connect(self._on_line_current_changed)
        self._line_stack.addWidget(self.line_list)

        line_empty = QtWidgets.QWidget(self._line_stack)
        le_lay = QtWidgets.QVBoxLayout(line_empty)
        le_lay.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        le_lay.setSpacing(6)
        self.line_empty_title = QtWidgets.QLabel("暂无有效歌词行", line_empty)
        self.line_empty_title.setProperty("role", "card-title")
        self.line_empty_title.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.line_empty_sub = QtWidgets.QLabel("", line_empty)
        self.line_empty_sub.setProperty("role", "muted")
        self.line_empty_sub.setWordWrap(True)
        self.line_empty_sub.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        le_lay.addWidget(self.line_empty_title)
        le_lay.addWidget(self.line_empty_sub)
        self._line_stack.addWidget(line_empty)

        splitter.addWidget(left_card)

        # ---------------- Right Pane: Role Manager & Color Preview ----------------
        right_scroll = QtWidgets.QScrollArea(splitter)
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        right_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        right_host = QtWidgets.QWidget(right_scroll)
        right_host.setObjectName("SingerRolesRightHost")
        right_host.setStyleSheet("#SingerRolesRightHost { background: transparent; }")
        right_scroll.setWidget(right_host)

        r_lay = QtWidgets.QVBoxLayout(right_host)
        r_lay.setContentsMargins(0, 0, 4, 0)
        r_lay.setSpacing(8)

        # Preview card
        preview_card = GlassCard("颜色示意", parent=right_host)
        self._attach_card_hint(
            preview_card,
            "仅用于核对当前选中行在所分配声部下的扫前/扫后颜色对比；实际 libass 字幕、振假名与背景合成预览由主工作站第五步负责。",
        )
        preview_card.body.setSpacing(6)
        self.preview_strip = _KaraokePreviewStrip(preview_card)
        preview_card.body.addWidget(self.preview_strip)

        sweep_row = QtWidgets.QHBoxLayout()
        sweep_row.setSpacing(8)
        sweep_lbl = QtWidgets.QLabel("扫色进度", preview_card)
        sweep_lbl.setProperty("role", "muted")
        sweep_row.addWidget(sweep_lbl, 0)
        self.sweep_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal, preview_card)
        self.sweep_slider.setRange(0, 100)
        self.sweep_slider.setValue(55)
        self.sweep_slider.valueChanged.connect(lambda v: self.preview_strip.set_sweep_ratio(v / 100.0))
        sweep_row.addWidget(self.sweep_slider, 1)
        preview_card.body.addLayout(sweep_row)

        # Inline bracket harmony split selector placed right under preview for instant visual feedback
        inline_row = QtWidgets.QHBoxLayout()
        inline_row.setSpacing(8)
        lbl_inline = QtWidgets.QLabel("同行括号和声", preview_card)
        lbl_inline.setProperty("role", "muted")
        self.inline_harmony_combo = QtWidgets.QComboBox(preview_card)
        self.inline_harmony_combo.setToolTip(
            "开启后，如「秘め続けた(見つけて)」仅括号内局部切换为指定和声色，句首正文保持主唱色；自动排除 (CV.…) 等署名标注。"
        )
        self.inline_harmony_combo.currentIndexChanged.connect(self._on_inline_harmony_changed)
        inline_row.addWidget(lbl_inline, 0)
        inline_row.addWidget(self.inline_harmony_combo, 1)
        preview_card.body.addLayout(inline_row)

        self.preview_note_lbl = QtWidgets.QLabel(
            "仅示意分色，完整预览见主工作站。",
            preview_card,
        )
        self.preview_note_lbl.setProperty("role", "muted")
        self.preview_note_lbl.setWordWrap(True)
        preview_card.body.addWidget(self.preview_note_lbl)
        r_lay.addWidget(preview_card)

        # Role management card
        self.roles_count_badge = self._make_badge("4 声部", "info", right_host)
        roles_card = GlassCard("声部与配色", badge=self.roles_count_badge, parent=right_host)
        self._attach_card_hint(
            roles_card,
            "每个声部拥有稳定 ID（改名不改 ID），颜色须为 6 位十六进制 #RRGGBB；删除正在使用的声部前需指定回退声部，确保无悬空引用。",
        )
        roles_card.body.setSpacing(8)

        self.role_list = QtWidgets.QListWidget(roles_card)
        self.role_list.setMinimumHeight(140)
        self.role_list.setMaximumHeight(210)
        self.role_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.role_list.currentRowChanged.connect(self._on_role_list_row_changed)
        roles_card.body.addWidget(self.role_list)

        role_btns = QtWidgets.QHBoxLayout()
        role_btns.setSpacing(6)
        self.btn_add_role = PillButton("新增声部", variant="soft", parent=roles_card)
        self.btn_add_role.clicked.connect(self._on_add_role_clicked)
        role_btns.addWidget(self.btn_add_role, 0)

        self.btn_delete_role = PillButton("删除声部", variant="danger", parent=roles_card)
        self.btn_delete_role.clicked.connect(self._on_delete_role_clicked)
        role_btns.addWidget(self.btn_delete_role, 0)

        self.btn_quick_assign_role = PillButton("分配给选中行", variant="default", parent=roles_card)
        self.btn_quick_assign_role.clicked.connect(self._on_quick_assign_current_role)
        role_btns.addWidget(self.btn_quick_assign_role, 0)
        role_btns.addStretch(1)
        roles_card.body.addLayout(role_btns)

        # Role detail editor form
        form = QtWidgets.QGridLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(7)

        lbl_id = QtWidgets.QLabel("稳定 ID", roles_card)
        lbl_id.setProperty("role", "muted")
        self.role_id_lbl = QtWidgets.QLabel("lead", roles_card)
        self.role_id_lbl.setProperty("role", "mono")
        form.addWidget(lbl_id, 0, 0)
        form.addWidget(self.role_id_lbl, 0, 1, 1, 2)

        lbl_name = QtWidgets.QLabel("声部名称", roles_card)
        lbl_name.setProperty("role", "muted")
        self.role_name_edit = QtWidgets.QLineEdit(roles_card)
        self.role_name_edit.setPlaceholderText("例如：主唱 / 副歌和声")
        self.role_name_edit.editingFinished.connect(self._commit_role_name)
        form.addWidget(lbl_name, 1, 0)
        form.addWidget(self.role_name_edit, 1, 1, 1, 2)

        lbl_before = QtWidgets.QLabel("扫前色", roles_card)
        lbl_before.setProperty("role", "muted")
        self.before_edit = QtWidgets.QLineEdit(roles_card)
        self.before_edit.setFont(mono_font(9))
        self.before_edit.setPlaceholderText("#FFFFFF")
        self.before_edit.textEdited.connect(lambda _t: self._on_color_text_edited("before"))
        self.before_edit.editingFinished.connect(lambda: self._commit_color_edit("before"))
        self.before_swatch = _ColorSwatchButton("#FFFFFF", roles_card)
        self.before_swatch.setToolTip("选择扫前色（#RRGGBB）")
        self.before_swatch.clicked.connect(lambda: self._pick_color("before"))
        form.addWidget(lbl_before, 2, 0)
        form.addWidget(self.before_edit, 2, 1)
        form.addWidget(self.before_swatch, 2, 2)

        lbl_after = QtWidgets.QLabel("扫后色", roles_card)
        lbl_after.setProperty("role", "muted")
        self.after_edit = QtWidgets.QLineEdit(roles_card)
        self.after_edit.setFont(mono_font(9))
        self.after_edit.setPlaceholderText("#52CDFF")
        self.after_edit.textEdited.connect(lambda _t: self._on_color_text_edited("after"))
        self.after_edit.editingFinished.connect(lambda: self._commit_color_edit("after"))
        self.after_swatch = _ColorSwatchButton("#52CDFF", roles_card)
        self.after_swatch.setToolTip("选择扫后色（#RRGGBB）")
        self.after_swatch.clicked.connect(lambda: self._pick_color("after"))
        form.addWidget(lbl_after, 3, 0)
        form.addWidget(self.after_edit, 3, 1)
        form.addWidget(self.after_swatch, 3, 2)

        form.setColumnStretch(1, 1)
        roles_card.body.addLayout(form)

        self.color_error_lbl = QtWidgets.QLabel("", roles_card)
        self.color_error_lbl.setWordWrap(True)
        self.color_error_lbl.setVisible(False)
        roles_card.body.addWidget(self.color_error_lbl)

        r_lay.addWidget(roles_card)

        # Session tools row
        tools_row = QtWidgets.QHBoxLayout()
        tools_row.setSpacing(6)
        self.btn_undo = PillButton("撤销上一步", variant="ghost", parent=right_host)
        self.btn_undo.clicked.connect(self.undo)
        self.btn_undo.setEnabled(False)
        tools_row.addWidget(self.btn_undo, 0)

        self.btn_revert_session = PillButton("撤销本轮修改", variant="ghost", parent=right_host)
        self.btn_revert_session.clicked.connect(self.revert_session)
        tools_row.addWidget(self.btn_revert_session, 0)

        self.btn_reset_default = PillButton("恢复默认", variant="ghost", parent=right_host)
        self.btn_reset_default.clicked.connect(self.reset_to_defaults)
        tools_row.addWidget(self.btn_reset_default, 0)
        tools_row.addStretch(1)
        r_lay.addLayout(tools_row)
        r_lay.addStretch(1)

        splitter.addWidget(right_scroll)
        splitter.setStretchFactor(0, 56)
        splitter.setStretchFactor(1, 44)
        splitter.setSizes([640, 500])

        # Footer
        footer = QtWidgets.QHBoxLayout()
        footer.setSpacing(8)
        self.footer_info_lbl = QtWidgets.QLabel("", self)
        self.footer_info_lbl.setProperty("role", "muted")
        self.footer_info_lbl.setWordWrap(True)
        footer.addWidget(self.footer_info_lbl, 1)

        self.btn_cancel = PillButton("取消", variant="ghost", parent=self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_confirm = PillButton("确认分色", variant="primary", parent=self)
        self.btn_confirm.clicked.connect(self.accept)
        footer.addWidget(self.btn_cancel, 0)
        footer.addWidget(self.btn_confirm, 0)
        root.addLayout(footer)

    # ------------------------------------------------------------------ Theming & Lifecycle
    def _apply_theme_styles(self) -> None:
        t = THEME.tokens
        app = QtWidgets.QApplication.instance()
        if app is not None and not app.styleSheet().strip():
            self._owns_local_qss = True
        if self._owns_local_qss:
            self.setStyleSheet(build_stylesheet(t))
        self.line_list.setStyleSheet(
            "QListView { background: transparent; border: none; outline: none; padding: 0px; }"
        )
        for badge in self._themed_badges:
            badge.restyle()
        for hint in self._themed_hints:
            hint.restyle()
        self.before_swatch.restyle()
        self.after_swatch.restyle()
        self.color_error_lbl.setStyleSheet(
            f"background-color: {t.err_bg}; color: {t.err}; border-radius: 8px; padding: 5px 9px; font-size: 8.5pt;"
        )
        self._style_banner()
        self.line_list.viewport().update()
        self.preview_strip.update()
        self.update()

    def _style_banner(self) -> None:
        t = THEME.tokens
        tone = self.banner_lbl.property("banner_tone") or "info"
        bg, fg = (t.err_bg, t.err) if tone == "err" else ((t.warn_bg, t.warn) if tone == "warn" else (t.soft_bg, t.soft_fg))
        self.banner_lbl.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border-radius: 9px; padding: 6px 10px; font-size: 8.5pt;"
        )

    def _show_banner(self, text: str, tone: str = "warn") -> None:
        self.banner_lbl.setText(text)
        self.banner_lbl.setProperty("banner_tone", tone)
        self.banner_lbl.setVisible(bool(text))
        self._style_banner()

    def _on_theme_changed(self, _tokens: Any) -> None:
        apply_windows_backdrop(self, dark=THEME.tokens.is_dark)
        self._apply_theme_styles()

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        apply_windows_backdrop(self, dark=THEME.tokens.is_dark)

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        t = THEME.tokens
        p = QtGui.QPainter(self)
        grad = QtGui.QLinearGradient(0, 0, self.width(), self.height())
        grad.setColorAt(0.0, qcolor(t.bg_canvas_top))
        grad.setColorAt(1.0, qcolor(t.bg_canvas_bottom))
        p.fillRect(self.rect(), grad)
        glow = QtGui.QRadialGradient(self.width() * 0.85, self.height() * 0.10, max(240, self.width() * 0.42))
        glow.setColorAt(0.0, QtGui.QColor(37, 116, 234, 22 if not t.is_dark else 34))
        glow.setColorAt(1.0, QtGui.QColor(37, 116, 234, 0))
        p.fillRect(self.rect(), glow)
        p.end()

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        focus = QtWidgets.QApplication.focusWidget()
        in_text = isinstance(focus, (QtWidgets.QLineEdit, QtWidgets.QPlainTextEdit, QtWidgets.QTextEdit))
        if not in_text and event.matches(QtGui.QKeySequence.StandardKey.Undo):
            self.undo()
            return
        super().keyPressEvent(event)

    def accept(self) -> None:
        self._commit_role_name()
        if not self._validate_pending_color_edits():
            return
        self.settings = self.build_settings()
        super().accept()

    def reject(self) -> None:
        self.settings = None
        super().reject()

    def done(self, result: int) -> None:
        if result != int(QtWidgets.QDialog.DialogCode.Accepted):
            self.settings = None
        if self._theme_connected:
            try:
                THEME.changed.disconnect(self._on_theme_changed)
            except (RuntimeError, TypeError):
                pass
            self._theme_connected = False
        super().done(result)

    # ------------------------------------------------------------------ Public API
    def build_settings(self) -> dict[str, Any]:
        """Return a fresh, validated, JSON-serializable v1 singer-role settings dict."""
        valid_ids = {r["id"] for r in self._roles}
        fallback_id = self._roles[0]["id"]
        clean_roles = [
            {
                "id": str(r["id"]),
                "name": str(r["name"]),
                "before": normalize_hex_color(r["before"]) or "#FFFFFF",
                "after": normalize_hex_color(r["after"]) or "#52CDFF",
            }
            for r in self._roles
        ]
        clean_assign: dict[str, str] = {}
        for item in self._lines:
            rid = self._assignments.get(item.key, fallback_id)
            clean_assign[item.key] = rid if rid in valid_ids else fallback_id
        out: dict[str, Any] = {
            "version": 1,
            "roles": clean_roles,
            "assignments": clean_assign,
        }
        if self._inline_harmony_role and self._inline_harmony_role in valid_ids:
            out["inline_harmony_role"] = self._inline_harmony_role
        return out

    def inline_harmony_role(self) -> str:
        """Return currently selected inline bracket harmony role ID, or empty string if disabled."""
        return self._inline_harmony_role

    def set_inline_harmony_role(self, role_id: str) -> bool:
        """Set optional inline bracket harmony role ID ('' disables inline split coloring)."""
        rid = str(role_id or "").strip()
        if rid and rid not in self._role_map():
            return False
        if rid == self._inline_harmony_role:
            return True
        self._push_undo()
        self._inline_harmony_role = rid
        self._after_state_changed(preserve_role_id=self._selected_role_id)
        return True

    def roles(self) -> list[dict[str, str]]:
        return [dict(r) for r in self._roles]

    def assignments(self) -> dict[str, str]:
        return dict(self._assignments)

    def visible_line_numbers(self) -> list[int]:
        out: list[int] = []
        for i in range(self._line_model.rowCount()):
            item = self._line_model.item_at(i)
            if item is not None:
                out.append(item.number)
        return out

    def in_use_count(self, role_id: str) -> int:
        return sum(1 for item in self._lines if self._assignments.get(item.key) == role_id)

    def add_role(
        self,
        name: str | None = None,
        before: str | None = None,
        after: str | None = None,
    ) -> dict[str, str] | None:
        """Add a new role with a stable generated ID and validated ``#RRGGBB`` colors."""
        idx = len(self._roles)
        def_b, def_a = _EXTRA_ROLE_PALETTE[idx % len(_EXTRA_ROLE_PALETTE)]
        norm_b = normalize_hex_color(before if before is not None else def_b)
        norm_a = normalize_hex_color(after if after is not None else def_a)
        if norm_b is None or norm_a is None:
            self._set_color_error("新增声部失败：颜色必须为 #RRGGBB 格式。")
            return None
        rid = self._next_role_id()
        clean_name = (name or "").strip() or f"声部 {len(self._roles) + 1}"
        self._push_undo()
        role = {"id": rid, "name": clean_name, "before": norm_b, "after": norm_a}
        self._roles.append(role)
        self._selected_role_id = rid
        self._set_color_error("")
        self._after_state_changed(preserve_role_id=rid)
        return dict(role)

    def rename_role(self, role_id: str, new_name: str) -> bool:
        cleaned = (new_name or "").strip()
        if not cleaned:
            return False
        role = self._role_map().get(role_id)
        if role is None:
            return False
        if role["name"] == cleaned:
            return True
        self._push_undo()
        role["name"] = cleaned
        self._after_state_changed(preserve_role_id=role_id)
        return True

    def update_role_colors(
        self,
        role_id: str,
        before: str | None = None,
        after: str | None = None,
    ) -> bool:
        """Update role before/after colors; rejects any non-``#RRGGBB`` value."""
        role = self._role_map().get(role_id)
        if role is None:
            return False
        new_b = role["before"]
        new_a = role["after"]
        if before is not None:
            norm_b = normalize_hex_color(before)
            if norm_b is None:
                self._set_color_error(f"非法扫前色「{before}」：必须使用 #RRGGBB 格式（例如 #FFFFFF）。")
                return False
            new_b = norm_b
        if after is not None:
            norm_a = normalize_hex_color(after)
            if norm_a is None:
                self._set_color_error(f"非法扫后色「{after}」：必须使用 #RRGGBB 格式（例如 #52CDFF）。")
                return False
            new_a = norm_a
        self._set_color_error("")
        if new_b == role["before"] and new_a == role["after"]:
            return True
        self._push_undo()
        role["before"] = new_b
        role["after"] = new_a
        self._after_state_changed(preserve_role_id=role_id)
        return True

    def delete_role(self, role_id: str, fallback_role_id: str | None = None) -> bool:
        """Delete ``role_id``. Requires a valid ``fallback_role_id`` whenever lines use it."""
        if len(self._roles) <= 1:
            return False
        rmap = self._role_map()
        if role_id not in rmap:
            return False
        used_count = self.in_use_count(role_id)
        if used_count > 0:
            if not fallback_role_id or fallback_role_id == role_id or fallback_role_id not in rmap:
                return False
        self._push_undo()
        if used_count > 0 and fallback_role_id:
            for k, v in list(self._assignments.items()):
                if v == role_id:
                    self._assignments[k] = fallback_role_id
        self._roles = [r for r in self._roles if r["id"] != role_id]
        next_sel = fallback_role_id if (fallback_role_id and fallback_role_id in self._role_map()) else self._roles[0]["id"]
        self._selected_role_id = next_sel
        if self._role_filter == role_id:
            self._role_filter = ""
        if self._inline_harmony_role == role_id:
            self._inline_harmony_role = ""
        self._set_color_error("")
        self._after_state_changed(preserve_role_id=next_sel)
        return True

    def assign_lines(self, line_numbers: list[int | str], role_id: str) -> int:
        """Assign ``role_id`` to all specified real line numbers (keyed by ``str(number)``)."""
        if role_id not in self._role_map():
            return 0
        targets = [str(n).strip() for n in line_numbers if str(n).strip() in self._line_keys]
        if not targets:
            return 0
        changed = [k for k in targets if self._assignments.get(k) != role_id]
        if not changed:
            return len(targets)
        self._push_undo()
        for k in targets:
            self._assignments[k] = role_id
        self._after_state_changed(preserve_role_id=self._selected_role_id)
        return len(targets)

    def select_harmony_hint_lines(self) -> int:
        """Select lines containing bracketed phrases for user inspection without editing roles."""
        sel_model = self.line_list.selectionModel()
        sel_model.clearSelection()
        count = 0
        first_idx: QtCore.QModelIndex | None = None
        for row in range(self._line_model.rowCount()):
            item = self._line_model.item_at(row)
            if item is not None and item.harmony_hint:
                idx = self._line_model.index(row, 0)
                sel_model.select(idx, QtCore.QItemSelectionModel.SelectionFlag.Select)
                if first_idx is None:
                    first_idx = idx
                count += 1
        if first_idx is not None:
            sel_model.setCurrentIndex(first_idx, QtCore.QItemSelectionModel.SelectionFlag.NoUpdate)
            self.line_list.scrollTo(first_idx, QtWidgets.QAbstractItemView.ScrollHint.PositionAtCenter)
        self._update_preview()
        return count

    def undo(self) -> bool:
        if not self._undo_stack:
            return False
        prev_roles, prev_assign, prev_inline = self._undo_stack.pop()
        self._roles = prev_roles
        self._assignments = prev_assign
        self._inline_harmony_role = prev_inline
        if self._selected_role_id not in self._role_map():
            self._selected_role_id = self._roles[0]["id"]
        self._set_color_error("")
        self._after_state_changed(preserve_role_id=self._selected_role_id)
        return True

    def revert_session(self) -> None:
        """Undo all edits made in this dialog session back to initial input settings."""
        if (
            self._roles == self._initial_roles
            and self._assignments == self._initial_assignments
            and self._inline_harmony_role == self._initial_inline_harmony_role
        ):
            return
        self._push_undo()
        self._roles = copy.deepcopy(self._initial_roles)
        self._assignments = dict(self._initial_assignments)
        self._inline_harmony_role = self._initial_inline_harmony_role
        self._selected_role_id = self._roles[0]["id"]
        self._set_color_error("")
        self._after_state_changed(preserve_role_id=self._selected_role_id)

    def reset_to_defaults(self) -> None:
        """Reset to the 4 default roles and assign all lines to ``lead``."""
        self._push_undo()
        self._roles = default_roles_copy()
        self._used_role_ids.update(r["id"] for r in self._roles)
        default_id = self._roles[0]["id"]
        self._assignments = {item.key: default_id for item in self._lines}
        self._inline_harmony_role = ""
        self._selected_role_id = default_id
        self._role_filter = ""
        self._set_color_error("")
        self._after_state_changed(preserve_role_id=default_id)

    # ------------------------------------------------------------------ Internal UI sync
    def _after_state_changed(self, preserve_role_id: str | None) -> None:
        cur_item = self._current_line_item()
        cur_row_idx = cur_item.row_index if cur_item is not None else None
        self._refresh_role_list(preserve_role_id=preserve_role_id)
        self._refresh_line_list(preserve_row_index=cur_row_idx)
        self._update_preview()
        self._update_summary()

    def _set_color_error(self, msg: str) -> None:
        self._color_error_msg = msg
        self.color_error_lbl.setText(msg)
        self.color_error_lbl.setVisible(bool(msg))

    def _validate_pending_color_edits(self) -> bool:
        b_raw = self.before_edit.text().strip()
        a_raw = self.after_edit.text().strip()
        if normalize_hex_color(b_raw) is None:
            self._set_color_error(f"非法扫前色「{b_raw}」：请填写 6 位 #RRGGBB 后再确认。")
            return False
        if normalize_hex_color(a_raw) is None:
            self._set_color_error(f"非法扫后色「{a_raw}」：请填写 6 位 #RRGGBB 后再确认。")
            return False
        self.update_role_colors(self._selected_role_id, before=b_raw, after=a_raw)
        return True

    def _refresh_role_list(self, preserve_role_id: str | None) -> None:
        target_id = preserve_role_id if (preserve_role_id in self._role_map()) else self._roles[0]["id"]
        self._selected_role_id = target_id

        with QtCore.QSignalBlocker(self.role_list):
            self.role_list.clear()
            target_row = 0
            for i, r in enumerate(self._roles):
                cnt = self.in_use_count(r["id"])
                it = QtWidgets.QListWidgetItem(f"{r['name']}  ({r['id']})  ·  {cnt} 行")
                it.setData(QtCore.Qt.ItemDataRole.UserRole, r["id"])
                it.setIcon(self._make_dual_swatch_icon(r["before"], r["after"]))
                self.role_list.addItem(it)
                if r["id"] == target_id:
                    target_row = i
            self.role_list.setCurrentRow(target_row)

        # Sync role combos
        cur_assign_id = str(self.assign_role_combo.currentData() or target_id)
        with QtCore.QSignalBlocker(self.assign_role_combo):
            self.assign_role_combo.clear()
            for r in self._roles:
                self.assign_role_combo.addItem(self._make_dual_swatch_icon(r["before"], r["after"]), r["name"], r["id"])
            a_idx = self.assign_role_combo.findData(cur_assign_id)
            self.assign_role_combo.setCurrentIndex(a_idx if a_idx >= 0 else 0)

        with QtCore.QSignalBlocker(self.role_filter_combo):
            self.role_filter_combo.clear()
            self.role_filter_combo.addItem("全部声部", "")
            for r in self._roles:
                self.role_filter_combo.addItem(self._make_dual_swatch_icon(r["before"], r["after"]), r["name"], r["id"])
            f_idx = self.role_filter_combo.findData(self._role_filter)
            self.role_filter_combo.setCurrentIndex(f_idx if f_idx >= 0 else 0)

        with QtCore.QSignalBlocker(self.inline_harmony_combo):
            self.inline_harmony_combo.clear()
            self.inline_harmony_combo.addItem("关闭（按整行分色）", "")
            for r in self._roles:
                self.inline_harmony_combo.addItem(
                    self._make_dual_swatch_icon(r["before"], r["after"]),
                    f"括号局部：{r['name']} ({r['id']})",
                    r["id"],
                )
            ih_idx = self.inline_harmony_combo.findData(self._inline_harmony_role)
            self.inline_harmony_combo.setCurrentIndex(ih_idx if ih_idx >= 0 else 0)

        self.roles_count_badge.set_tone("info", f"{len(self._roles)} 声部")
        self.btn_delete_role.setEnabled(len(self._roles) > 1)
        self._sync_role_editor()

    @staticmethod
    def _make_dual_swatch_icon(before_hex: str, after_hex: str) -> QtGui.QIcon:
        pm = QtGui.QPixmap(26, 16)
        pm.fill(QtCore.Qt.GlobalColor.transparent)
        p = QtGui.QPainter(pm)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        p.setPen(QtGui.QPen(QtGui.QColor("#102445"), 0.9))
        p.setBrush(QtGui.QColor(before_hex))
        p.drawEllipse(QtCore.QRectF(1.5, 2.0, 12.0, 12.0))
        p.setBrush(QtGui.QColor(after_hex))
        p.drawEllipse(QtCore.QRectF(11.5, 2.0, 12.0, 12.0))
        p.end()
        return QtGui.QIcon(pm)

    def _sync_role_editor(self) -> None:
        role = self._role_map().get(self._selected_role_id, self._roles[0])
        self._syncing_role_editor = True
        try:
            self.role_id_lbl.setText(role["id"])
            if self.role_name_edit.text() != role["name"]:
                self.role_name_edit.setText(role["name"])
            if self.before_edit.text() != role["before"]:
                self.before_edit.setText(role["before"])
            if self.after_edit.text() != role["after"]:
                self.after_edit.setText(role["after"])
            self.before_swatch.set_color(role["before"])
            self.after_swatch.set_color(role["after"])
        finally:
            self._syncing_role_editor = False

    def _refresh_line_list(self, preserve_row_index: int | None) -> None:
        selected_row_indices = {
            item.row_index
            for idx in self.line_list.selectionModel().selectedIndexes()
            if (item := self._line_model.item_at(idx.row())) is not None
        }
        tokens = [tok for tok in self.search_edit.text().strip().lower().split() if tok]
        rmap = self._role_map()
        filtered: list[_LineViewItem] = []
        for item in self._lines:
            rid = self._assignments.get(item.key, self._roles[0]["id"])
            if self._role_filter and rid != self._role_filter:
                continue
            if tokens:
                rname = rmap.get(rid, self._roles[0])["name"]
                hay = f"#{item.number} {item.number} {item.text} {rname} {rid}".lower()
                if not all(tok in hay for tok in tokens):
                    continue
            filtered.append(item)

        self._line_model.set_items(filtered)
        self.line_count_lbl.setText(f"显示 {len(filtered)} / {len(self._lines)} 行非空歌词")

        if not filtered:
            self._line_stack.setCurrentIndex(1)
            if not self._lines:
                self.line_empty_title.setText("暂无可分配的歌词行")
                self.line_empty_sub.setText("传入的歌词列表为空或全为空行；仍可在右侧预设声部方案。")
            else:
                self.line_empty_title.setText("没有符合筛选条件的歌词行")
                self.line_empty_sub.setText("可清空搜索关键词或切回「全部声部」。")
        else:
            self._line_stack.setCurrentIndex(0)
            sel_model = self.line_list.selectionModel()
            restored = False
            for r_i, item in enumerate(filtered):
                if item.row_index in selected_row_indices:
                    sel_model.select(self._line_model.index(r_i, 0), QtCore.QItemSelectionModel.SelectionFlag.Select)
                    restored = True
            target_row = 0
            if preserve_row_index is not None:
                found = self._line_model.row_of_index(preserve_row_index)
                if found >= 0:
                    target_row = found
            cur_idx = self._line_model.index(target_row, 0)
            if not restored:
                sel_model.setCurrentIndex(
                    cur_idx,
                    QtCore.QItemSelectionModel.SelectionFlag.ClearAndSelect,
                )
            else:
                sel_model.setCurrentIndex(cur_idx, QtCore.QItemSelectionModel.SelectionFlag.NoUpdate)

        self._update_preview()
        self._update_summary()

    def _current_line_item(self) -> _LineViewItem | None:
        idx = self.line_list.currentIndex()
        if idx.isValid():
            return self._line_model.item_at(idx.row())
        sels = self.line_list.selectionModel().selectedIndexes()
        if sels:
            return self._line_model.item_at(sels[0].row())
        return None

    def _selected_line_items(self) -> list[_LineViewItem]:
        items: list[_LineViewItem] = []
        for idx in self.line_list.selectionModel().selectedIndexes():
            it = self._line_model.item_at(idx.row())
            if it is not None:
                items.append(it)
        return items

    def _update_preview(self) -> None:
        item = self._current_line_item()
        rmap = self._role_map()
        inline_spec: tuple[str, str, str] | None = None
        if self._inline_harmony_role and self._inline_harmony_role in rmap:
            hr = rmap[self._inline_harmony_role]
            inline_spec = (hr["before"], hr["after"], hr["name"])
        if item is not None:
            role = self._role_for_line_key(item.key)
            self.preview_strip.set_preview(item.text, role["before"], role["after"], role["name"], inline_harmony=inline_spec)
        else:
            role = rmap.get(self._selected_role_id, self._roles[0])
            self.preview_strip.set_preview("夢見鳥の恋 / Yumemidori no Koi", role["before"], role["after"], role["name"], inline_harmony=inline_spec)

    def _on_inline_harmony_changed(self, _index: int) -> None:
        rid = str(self.inline_harmony_combo.currentData() or "")
        self.set_inline_harmony_role(rid)

    def _update_summary(self) -> None:
        total = len(self._lines)
        hints = sum(1 for item in self._lines if item.harmony_hint)
        sel_count = len(self._selected_line_items())
        self.summary_badge.set_tone("info" if total else "muted", f"共 {total} 行")
        self.harmony_badge.set_tone("info" if hints else "muted", f"括号建议 {hints} 行")
        self.btn_select_harmony_hints.setEnabled(hints > 0)
        self.btn_assign_selected.setEnabled(sel_count > 0)
        self.btn_quick_assign_role.setEnabled(sel_count > 0)
        self.btn_undo.setEnabled(bool(self._undo_stack))
        is_dirty = (
            (self._roles != self._initial_roles)
            or (self._assignments != self._initial_assignments)
            or (self._inline_harmony_role != self._initial_inline_harmony_role)
        )
        self.btn_revert_session.setEnabled(is_dirty)
        self.footer_info_lbl.setText(
            f"已选中 {sel_count} 行 · 共 {len(self._roles)} 个声部 · 取消不改动原设置"
        )

    # ------------------------------------------------------------------ Slots
    def _on_line_filter_changed(self, _text: str) -> None:
        cur = self._current_line_item()
        self._refresh_line_list(preserve_row_index=cur.row_index if cur else None)

    def _on_role_filter_changed(self, _index: int) -> None:
        self._role_filter = str(self.role_filter_combo.currentData() or "")
        cur = self._current_line_item()
        self._refresh_line_list(preserve_row_index=cur.row_index if cur else None)

    def _on_line_selection_changed(self, *_args) -> None:
        self._update_preview()
        self._update_summary()

    def _on_line_current_changed(self, *_args) -> None:
        self._update_preview()

    def _on_role_list_row_changed(self, row: int) -> None:
        it = self.role_list.item(row)
        if it is None:
            return
        rid = str(it.data(QtCore.Qt.ItemDataRole.UserRole) or "")
        if rid and rid in self._role_map():
            self._selected_role_id = rid
            self._set_color_error("")
            self._sync_role_editor()
            self._update_preview()

    def _on_assign_selected_clicked(self) -> None:
        rid = str(self.assign_role_combo.currentData() or "")
        items = self._selected_line_items()
        if rid and items:
            self.assign_lines([it.number for it in items], rid)

    def _on_quick_assign_current_role(self) -> None:
        items = self._selected_line_items()
        if items and self._selected_role_id:
            self.assign_lines([it.number for it in items], self._selected_role_id)

    def _on_add_role_clicked(self) -> None:
        self.add_role()

    def _on_delete_role_clicked(self) -> None:
        rid = self._selected_role_id
        if len(self._roles) <= 1 or rid not in self._role_map():
            return
        used = self.in_use_count(rid)
        if used == 0:
            self.delete_role(rid)
            return

        # Prompt user to choose fallback role before deleting an in-use role
        others = [r for r in self._roles if r["id"] != rid]
        choices = [f"{r['name']} ({r['id']})" for r in others]
        role_name = self._role_map()[rid]["name"]
        chosen, ok = QtWidgets.QInputDialog.getItem(
            self,
            "选择回退声部",
            f"声部「{role_name}」正被 {used} 行歌词使用。\n删除前请指定这些歌词行要回退到的声部：",
            choices,
            0,
            False,
        )
        if not ok or chosen not in choices:
            return
        fallback_id = others[choices.index(chosen)]["id"]
        self.delete_role(rid, fallback_role_id=fallback_id)

    def _commit_role_name(self) -> None:
        if self._syncing_role_editor:
            return
        txt = self.role_name_edit.text().strip()
        if not txt:
            self._sync_role_editor()
            return
        self.rename_role(self._selected_role_id, txt)

    def _on_color_text_edited(self, field: str) -> None:
        if self._syncing_role_editor:
            return
        edit = self.before_edit if field == "before" else self.after_edit
        raw = edit.text().strip()
        norm = normalize_hex_color(raw)
        if norm is not None:
            self._set_color_error("")
            if field == "before":
                self.before_swatch.set_color(norm)
            else:
                self.after_swatch.set_color(norm)
        else:
            self._set_color_error(f"颜色格式无效（{raw or '空'}）：请输入 6 位十六进制 #RRGGBB。")

    def _commit_color_edit(self, field: str) -> None:
        if self._syncing_role_editor:
            return
        raw = (self.before_edit if field == "before" else self.after_edit).text().strip()
        if field == "before":
            self.update_role_colors(self._selected_role_id, before=raw)
        else:
            self.update_role_colors(self._selected_role_id, after=raw)

    def _pick_color(self, field: str) -> None:
        role = self._role_map().get(self._selected_role_id, self._roles[0])
        initial = QtGui.QColor(role[field])
        title = "选择扫前色" if field == "before" else "选择扫后色"
        picked = QtWidgets.QColorDialog.getColor(initial, self, title)
        if not picked.isValid():
            return
        hex_str = picked.name(QtGui.QColor.NameFormat.HexRgb).upper()
        if field == "before":
            self.update_role_colors(self._selected_role_id, before=hex_str)
        else:
            self.update_role_colors(self._selected_role_id, after=hex_str)


# --------------------------------------------------------------------------- Standalone Demo
if __name__ == "__main__":
    import json
    import sys
    import karaoke

    DEMO_LRC = """[ti:夢見鳥の恋 Demo]
[00:02.00]夢[00:02.45]見[00:02.90]鳥[00:03.40]の[00:03.80]恋[00:04.50]

[00:05.20]木陰[00:05.90]で[00:06.30]微睡む[00:07.50]（ずっと）[00:08.40]
[00:10.00]La la la / きらめく空[00:13.20]
[00:14.00]夢[00:14.40]見[00:14.90]鳥[00:15.40]の[00:15.80]恋[00:16.60]
[00:18.00]ふたりで[00:19.10]歌おう (Together)[00:21.40]
"""

    app = QtWidgets.QApplication(sys.argv)
    THEME.apply_to_app()
    demo_lines, _notes = karaoke.parse_lrc(DEMO_LRC)
    dlg = SingerRolesDialog(demo_lines)
    accepted = dlg.exec() == int(QtWidgets.QDialog.DialogCode.Accepted)
    print(json.dumps({"accepted": accepted, "settings": dlg.settings}, ensure_ascii=False, indent=2))
