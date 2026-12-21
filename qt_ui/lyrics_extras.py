"""Unified Qt Ruby Proofreading Workbench (平假名默认 + 双注音同屏可选 + 行内改音 + 随听校对),
native Audio/Name Proofing & Personal Dictionary dialogs, and LRCLIB online search dialog."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import threading
from typing import Any
import webbrowser

from PySide6 import QtCore, QtGui, QtWidgets

import audio_tools
import dual_ruby as dr
import hentaigana_font
import lyric_files
import korean_mixed
import korean_review_state
import lyrics as lyrics_mod
import lyrics_search as ls
import model_kit
import proofing
import readings
import ruby_positions as rp
from qt_ui.audio_player import SliceAuditionPlayer
from qt_ui.theme import THEME, apply_windows_backdrop, qcolor
from qt_ui.widgets import GlassCard, InfoHint, PathField, PillButton, StatusBadge, ToggleSwitch


def _fmt_mmss(sec: float | None) -> str:
    if sec is None or sec < 0:
        return "--:--"
    total = int(round(sec))
    return f"{total // 60:02d}:{total % 60:02d}"


def _fmt_sec_precise(sec: float | None) -> str:
    if sec is None or sec < 0:
        return "--:--.-"
    m = int(sec // 60)
    s = sec - m * 60
    return f"{m:02d}:{s:04.1f}"


def _apply_occurrence_reading(text: str, row: int, offset: int, surface: str, new_reading: str) -> str:
    """Apply a position-aware reading edit to a single occurrence without corrupting other positions."""
    lines, words = rp.index_text(text, extra_bases=(surface,))
    key = (row, offset, surface)
    target = next((w for w in words if w.key == key), None)
    if target is None:
        # Fallback: match by row + overlapping offset & same base
        target = next(
            (w for w in words if w.row == row and w.base == surface and abs(w.offset - offset) <= 2),
            None,
        )
    if target is None:
        # If the user clicked a sub-span inside a longer @Ruby base, rebuild cleanly with raw rule replacement
        raise ValueError(f"未能在第 {row} 行定位词条「{surface}」，请先检查文本是否刚被修改。")
    return rp.render(text, words, {target.key: new_reading})


def _apply_all_occurrences_reading(text: str, surface: str, new_reading: str) -> str:
    """Apply the same reading to every occurrence of `surface` across the entire lyrics draft."""
    cleaned = rp.unpack(text)
    local_kept = [e for e in rp.local_entries(text) if e.get("base") != surface]
    base_text = rp.attach(cleaned, local_kept)
    _, words = rp.index_text(base_text, extra_bases=(surface,))
    matching = [w for w in words if w.base == surface]
    if not matching:
        raise ValueError(f"歌词中未匹配到「{surface}」。")
    changes = {w.key: new_reading for w in matching}
    return rp.render(base_text, words, changes)


def _revert_occurrence_reading(text: str, row: int, offset: int, surface: str) -> str:
    """Revert a single occurrence back to its auto-inferred reading (or remove its custom override)."""
    local_list = rp.local_entries(text)
    _, words = rp.index_text(text, extra_bases=(surface,))
    target = next((w for w in words if w.key == (row, offset, surface)), None)
    if target is None:
        return text
    if target.local:
        kept = [e for e in local_list if not (e.get("base") == surface and e.get("ordinal") == target.ordinal)]
        return rp.attach(rp.unpack(text), kept)
    # Compute default auto reading for surface
    auto_kana = ""
    if readings.HAN.search(surface):
        import korean_lang
        if korean_lang.has_hangul(text):
            rd = korean_lang.hanja_run_to_hangul(surface)
            if rd and all(korean_lang.is_hangul_syllable(c) for c in rd):
                auto_kana = rd
        if not auto_kana:
            toks = list(readings._tokenizer().tokenize(surface))
            if len(toks) == 1 and toks[0].reading:
                auto_kana = readings._hiragana(toks[0].reading)
            if not readings.KANA.fullmatch(auto_kana):
                auto_kana = readings._fallback(surface)
    return rp.render(text, words, {target.key: auto_kana})


@dataclass
class _PendingEntry:
    key: tuple[int, int, str]
    row: int
    offset: int
    surface: str
    current_reading: str
    note: str
    candidate: str = ""
    url: str = ""
    origin: str = ""
    audio_sec: float | None = None


class _SeekSlider(QtWidgets.QSlider):
    """Horizontal audio progress bar supporting direct click-to-seek anywhere along the groove."""

    seek_clicked = QtCore.Signal(int)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self.isEnabled():
            opt = QtWidgets.QStyleOptionSlider()
            self.initStyleOption(opt)
            groove = self.style().subControlRect(
                QtWidgets.QStyle.ComplexControl.CC_Slider,
                opt,
                QtWidgets.QStyle.SubControl.SC_SliderGroove,
                self,
            )
            handle = self.style().subControlRect(
                QtWidgets.QStyle.ComplexControl.CC_Slider,
                opt,
                QtWidgets.QStyle.SubControl.SC_SliderHandle,
                self,
            )
            if not handle.contains(event.position().toPoint()) and groove.width() > 0:
                span = max(1, groove.width() - handle.width())
                pos = event.position().x() - groove.x() - handle.width() / 2.0
                val = QtWidgets.QStyle.sliderValueFromPosition(
                    self.minimum(), self.maximum(), int(round(pos)), span
                )
                self.setValue(val)
                self.seek_clicked.emit(val)
                event.accept()
                return
        super().mousePressEvent(event)


class _DualLineCanvas(QtWidgets.QWidget):
    """Interactive lyric line card: optional romaji tier, clickable word chips, and left play button."""

    line_clicked = QtCore.Signal(int)
    row_selected = QtCore.Signal(object)  # DualLine (whole-line selection)
    span_clicked = QtCore.Signal(object, object)  # DualLine, DualSpan
    play_clicked = QtCore.Signal(object)  # DualLine

    PLAY_BTN_W = 24
    GUTTER_W = 58

    def __init__(
        self,
        line: dr.DualLine,
        *,
        show_romaji: bool = False,
        selected_key: tuple[int, int, str] | None = None,
        is_selected_line: bool = False,
        pending_keys: set[tuple[int, int, str]] | None = None,
        modified_keys: set[tuple[int, int, str]] | None = None,
        has_audio: bool = False,
        is_playing_line: bool = False,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.line = line
        self.show_romaji = bool(show_romaji)
        self.selected_key = selected_key
        self.is_selected_line = bool(is_selected_line)
        self.pending_keys = pending_keys or set()
        self.modified_keys = modified_keys or set()
        self.has_audio = bool(has_audio)
        self.is_playing_line = bool(is_playing_line)
        self._hovered_span: int = -1
        self._hovered_play: bool = False
        self._hovered_card: bool = False
        self.setMouseTracking(True)
        self._calc_layout()

    def set_state(
        self,
        *,
        selected_key: tuple[int, int, str] | None,
        is_selected_line: bool,
        pending_keys: set[tuple[int, int, str]],
        modified_keys: set[tuple[int, int, str]],
        has_audio: bool,
        is_playing_line: bool,
    ) -> None:
        self.selected_key = selected_key
        self.is_selected_line = bool(is_selected_line)
        self.pending_keys = pending_keys
        self.modified_keys = modified_keys
        self.has_audio = has_audio
        self.is_playing_line = is_playing_line
        self.update()

    def _span_key(self, sp: dr.DualSpan) -> tuple[int, int, str]:
        return (self.line.row, sp.offset, sp.surface)

    def _calc_layout(self) -> None:
        self._f_top = QtGui.QFont("BIZ UDPGothic", 8)
        self._f_mid = QtGui.QFont("BIZ UDPGothic", 12, QtGui.QFont.Weight.DemiBold)
        self._f_bot = QtGui.QFont("Cascadia Mono", 8)
        fm_top = QtGui.QFontMetrics(self._f_top)
        fm_mid = QtGui.QFontMetrics(self._f_mid)
        fm_bot = QtGui.QFontMetrics(self._f_bot)
        self._f_hentai = (hentaigana_font.qt_variant(self._f_mid)
                          if hentaigana_font.contains(self.line.main) else self._f_mid)
        self._fm_hentai = QtGui.QFontMetricsF(self._f_hentai)
        self._fm_main = QtGui.QFontMetricsF(self._f_mid)

        self.setFixedHeight(74 if self.show_romaji else 54)
        self._boxes: list[tuple[dr.DualSpan, QtCore.QRectF]] = []
        x = float(self.GUTTER_W)
        chip_h = 62.0 if self.show_romaji else 44.0
        for sp in self.line.spans:
            w_mid = hentaigana_font.qt_width(sp.main, self._fm_main, self._fm_hentai) if hentaigana_font.contains(sp.main) else fm_mid.horizontalAdvance(sp.main)
            w_top = fm_top.horizontalAdvance(sp.top_kana) if sp.top_kana else 0
            w_bot = fm_bot.horizontalAdvance(sp.bottom_romaji) if (self.show_romaji and sp.bottom_romaji) else 0
            pad = 2 if sp.surface.isspace() else 8
            bw = max(w_mid, w_top, w_bot) + pad
            self._boxes.append((sp, QtCore.QRectF(x, 5.0, float(bw), chip_h)))
            x += bw + (0.0 if sp.surface.isspace() else 2.0)
        self._play_rect = QtCore.QRectF(30.0, (self.height() - 22.0) / 2.0, 22.0, 22.0)
        self.setMinimumWidth(max(260, int(x + 14)))

    def _hit_span(self, pos: QtCore.QPointF) -> int:
        for i, (sp, rect) in enumerate(self._boxes):
            if not sp.surface.isspace() and rect.contains(pos):
                return i
        return -1

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        t = THEME.tokens

        bg = qcolor(t.surface_active if (self.is_selected_line and self.selected_key is None) else (t.surface_hover if self._hovered_card else t.surface_input))
        border = qcolor(t.border_focus if (self.is_playing_line or self.is_selected_line) else (t.border_glass if self._hovered_card else t.border_subtle))
        p.setPen(QtGui.QPen(border, 1.5 if (self.is_playing_line or (self.is_selected_line and self.selected_key is None)) else 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(QtCore.QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 10.0, 10.0)

        # Row number on far left
        p.setFont(QtGui.QFont("Cascadia Mono", 8))
        p.setPen(qcolor(t.ink_muted))
        p.drawText(
            QtCore.QRectF(6, 0, 22, self.height()),
            QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter,
            f"{self.line.row}",
        )

        # Compact line play/stop icon button
        pr = self._play_rect
        can_play = self.has_audio
        if self.is_playing_line:
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(qcolor(t.accent))
            p.drawEllipse(pr)
            p.setBrush(qcolor(t.accent_fg))
            p.drawRoundedRect(QtCore.QRectF(pr.center().x() - 3.5, pr.center().y() - 3.5, 7.0, 7.0), 1.5, 1.5)
        else:
            p.setPen(QtGui.QPen(qcolor(t.border_focus if (self._hovered_play and can_play) else t.border_subtle), 1.0))
            p.setBrush(qcolor(t.soft_bg if (self._hovered_play and can_play) else "transparent"))
            p.drawEllipse(pr)
            tri = QtGui.QPainterPath()
            cx, cy = pr.center().x(), pr.center().y()
            tri.moveTo(cx - 2.6, cy - 4.0)
            tri.lineTo(cx + 4.4, cy)
            tri.lineTo(cx - 2.6, cy + 4.0)
            tri.closeSubpath()
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(qcolor(t.accent if (self._hovered_play and can_play) else (t.ink_secondary if can_play else t.border_glass)))
            p.drawPath(tri)

        # Span chips
        for idx, (sp, rect) in enumerate(self._boxes):
            key = self._span_key(sp)
            is_sel = key == self.selected_key
            is_pend = key in self.pending_keys
            is_mod = (key in self.modified_keys) or sp.is_override
            is_hov = idx == self._hovered_span and not sp.surface.isspace()

            if is_sel:
                p.setPen(QtGui.QPen(qcolor(t.accent), 1.8))
                p.setBrush(qcolor(t.surface_active))
                p.drawRoundedRect(rect, 8.0, 8.0)
            elif is_pend:
                p.setPen(QtGui.QPen(qcolor(t.warn), 1.2))
                p.setBrush(qcolor(t.warn_bg))
                p.drawRoundedRect(rect, 8.0, 8.0)
            elif is_hov:
                p.setPen(QtGui.QPen(qcolor(t.border_focus), 1.0))
                p.setBrush(qcolor(t.surface_hover))
                p.drawRoundedRect(rect, 8.0, 8.0)
            elif is_mod and sp.top_kana:
                p.setPen(QtCore.Qt.PenStyle.NoPen)
                p.setBrush(qcolor(t.ok_bg))
                p.drawRoundedRect(rect, 8.0, 8.0)

            top_text = sp.top_kana or ("？" if is_pend else "")
            if top_text:
                p.setFont(self._f_top)
                if is_pend:
                    ruby_c = t.warn
                elif is_mod:
                    ruby_c = t.ok
                else:
                    ruby_c = t.accent
                p.setPen(qcolor(ruby_c))
                p.drawText(
                    QtCore.QRectF(rect.x(), rect.y() + 1.0, rect.width(), 17.0),
                    QtCore.Qt.AlignmentFlag.AlignCenter,
                    top_text,
                )

            p.setFont(self._f_mid)
            p.setPen(qcolor(t.ink_primary))
            mid_y = rect.y() + 18.0
            if hentaigana_font.contains(sp.main):
                w = hentaigana_font.qt_width(sp.main, self._fm_main, self._fm_hentai)
                x = rect.center().x() - w / 2
                baseline = mid_y + (24.0 - self._fm_main.height()) / 2 + self._fm_main.ascent()
                for historical, part in hentaigana_font.shares(sp.main):
                    p.setFont(self._f_hentai if historical else self._f_mid)
                    p.drawText(QtCore.QPointF(x, baseline), part)
                    metrics = self._fm_hentai if historical else self._fm_main
                    x += metrics.horizontalAdvance(part)
            else:
                p.drawText(
                    QtCore.QRectF(rect.x(), mid_y, rect.width(), 24.0),
                    QtCore.Qt.AlignmentFlag.AlignCenter,
                    sp.main,
                )

            if self.show_romaji and sp.bottom_romaji:
                p.setFont(self._f_bot)
                p.setPen(qcolor(t.ink_muted))
                p.drawText(
                    QtCore.QRectF(rect.x(), rect.y() + 43.0, rect.width(), 17.0),
                    QtCore.Qt.AlignmentFlag.AlignCenter,
                    sp.bottom_romaji,
                )

        p.end()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        pos = event.position()
        hov_play = self._play_rect.contains(pos)
        hov_span = -1 if hov_play else self._hit_span(pos)
        if hov_play != self._hovered_play or hov_span != self._hovered_span:
            self._hovered_play = hov_play
            self._hovered_span = hov_span
            self.update()
        super().mouseMoveEvent(event)

    def enterEvent(self, event: QtGui.QEnterEvent) -> None:
        self._hovered_card = True
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QtCore.QEvent) -> None:
        self._hovered_card = False
        self._hovered_play = False
        self._hovered_span = -1
        self.setCursor(QtCore.Qt.CursorShape.ArrowCursor)
        self.update()
        super().leaveEvent(event)

    def mouseDoubleClickEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            pos = event.position()
            if not self._play_rect.contains(pos) and self._hit_span(pos) < 0:
                self.play_clicked.emit(self.line)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            pos = event.position()
            if self._play_rect.contains(pos):
                self.play_clicked.emit(self.line)
                super().mouseReleaseEvent(event)
                return
            idx = self._hit_span(pos)
            if idx >= 0:
                sp = self._boxes[idx][0]
                self.span_clicked.emit(self.line, sp)
            else:
                self.line_clicked.emit(self.line.row)
                self.row_selected.emit(self.line)
        super().mouseReleaseEvent(event)


class RubyProofreadingWidget(QtWidgets.QWidget):
    """Unified single-page interactive ruby proofreading panel:
    - Defaults to Hiragana-only; Dual-Ruby (上平假名 + 中正文 + 下罗马音) is an opt-in toggle.
    - Click any kanji/word to edit its reading inline (single occurrence or all occurrences).
    - Pending queue navigator for auto-annotate warnings, listening check, and online name check.
    - Built-in audio audition strip supporting line play, word clip audition, seek slider, and 0.75x slow mode.
    """

    line_clicked = QtCore.Signal(int)
    mixed_choice = QtCore.Signal(object, str)
    text_edited = QtCore.Signal(str, str)  # new_text, toast_message
    dict_saved = QtCore.Signal(str, str)   # surface, kana
    audio_browse_requested = QtCore.Signal()
    audio_picked = QtCore.Signal(str)
    _audio_meta_ready = QtCore.Signal(str, float)

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._last_text = ""
        self._lang = "auto"
        self._rows: list[dr.DualLine] = []
        self._cards: dict[int, _DualLineCanvas] = {}
        self._warnings: list[str] = []
        self._findings: dict[tuple[int, int, str], proofing.Finding] = {}
        self._origins: dict[tuple[int, int, str], str] = {}
        self._audio_times: dict[tuple[int, int, str], float] = {}
        self._checked_keys: set[tuple[int, int, str]] = set()
        self._modified_keys: set[tuple[int, int, str]] = set()
        self._pending: list[_PendingEntry] = []
        self._review_mixed = False
        self._mixed_items = {}
        self._kept_hangul = set()

        self._selected_line: dr.DualLine | None = None
        self._selected_span: dr.DualSpan | None = None

        self._audio_path: str = ""
        self._alt_audio_path: str = ""
        self._playing_row: int | None = None
        self._audio_dur: float = 0.0
        self._player = SliceAuditionPlayer()
        self._play_timer = QtCore.QTimer(self)
        self._play_timer.setInterval(45)
        self._play_timer.timeout.connect(self._on_play_tick)
        self._slider_dragging: bool = False

        self._build_ui()
        self._audio_meta_ready.connect(self._on_audio_ready)
        THEME.changed.connect(self._restyle)
        self._restyle()

    def _build_ui(self) -> None:
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        # 1. Top options row (1-2: 双注音同屏 as opt-in toggle, default OFF -> 平假名)
        opt_bar = QtWidgets.QHBoxLayout()
        opt_bar.setSpacing(10)
        self.sw_dual_ruby = ToggleSwitch(
            False,
            "双注音同屏",
            hint="关闭时仅在汉字上方标注平假名（默认）；开启后同时在正文下方显示赫本罗马音。",
            parent=self,
        )
        self.sw_dual_ruby.toggled.connect(lambda _v: self.set_text(self._last_text, force=True))
        self.sw_all_kana = ToggleSwitch(
            False,
            "假名亦注音",
            hint="默认仅在汉字上方标注平假名；开启后所有假名上方也显示读音。",
            parent=self,
        )
        self.sw_all_kana.toggled.connect(lambda _v: self.set_text(self._last_text, force=True))
        self.count_lbl = QtWidgets.QLabel("0 行", self)
        self.count_lbl.setProperty("role", "muted")
        opt_bar.addWidget(self.sw_dual_ruby)
        opt_bar.addWidget(self.sw_all_kana)
        opt_bar.addStretch(1)
        opt_bar.addWidget(self.count_lbl)
        opt_bar.addWidget(
            InfoHint(
                "蓝=自动平假名 · 绿=自定义/已修改 · 琥珀=待核对\n"
                "• 直接点击任意词条即可在下方行内改音\n"
                "• 点击每行左侧 ▶ 按钮即可随听校对",
                parent=self,
            )
        )
        lay.addLayout(opt_bar)

        # 2. Compact Pending Queue Navigator Strip (auto-shown whenever pending items exist)
        self.queue_frame = QtWidgets.QFrame(self)
        self.queue_frame.setObjectName("RubyQueueBar")
        q_lay = QtWidgets.QHBoxLayout(self.queue_frame)
        q_lay.setContentsMargins(10, 6, 10, 6)
        q_lay.setSpacing(6)

        self.pending_badge = StatusBadge("待核对 0 处", "warn", self.queue_frame)
        self.btn_prev_pend = PillButton("◀", variant="ghost", parent=self.queue_frame)
        self.btn_prev_pend.setFixedWidth(30)
        self.btn_prev_pend.setToolTip("上一处待核对")
        self.btn_prev_pend.clicked.connect(lambda: self._step_pending(-1))
        self.btn_next_pend = PillButton("▶", variant="ghost", parent=self.queue_frame)
        self.btn_next_pend.setFixedWidth(30)
        self.btn_next_pend.setToolTip("下一处待核对")
        self.btn_next_pend.clicked.connect(lambda: self._step_pending(1))
        self.pending_combo = QtWidgets.QComboBox(self.queue_frame)
        self.pending_combo.setMinimumContentsLength(14)
        self.pending_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.pending_combo.activated.connect(self._jump_pending_index)
        q_lay.addWidget(self.pending_badge, 0)
        q_lay.addWidget(self.btn_prev_pend, 0)
        q_lay.addWidget(self.btn_next_pend, 0)
        q_lay.addWidget(self.pending_combo, 1)
        self.queue_frame.setVisible(False)
        lay.addWidget(self.queue_frame)

        # 3. Scrollable Interactive Ruby Canvas
        self.scroll = QtWidgets.QScrollArea(self)
        self.scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        lay.addWidget(self.scroll, 1)

        self._host = QtWidgets.QWidget()
        self._host.setObjectName("DualRubyHost")
        self._host.setStyleSheet("#DualRubyHost { background: transparent; }")
        self._v = QtWidgets.QVBoxLayout(self._host)
        self._v.setContentsMargins(0, 2, 4, 6)
        self._v.setSpacing(6)
        self._v.addStretch(1)
        self.scroll.setWidget(self._host)

        # 4. Inline Word Reading Editor Strip
        self.editor_frame = QtWidgets.QFrame(self)
        self.editor_frame.setObjectName("RubyInlineEditor")
        ed_v = QtWidgets.QVBoxLayout(self.editor_frame)
        ed_v.setContentsMargins(10, 8, 10, 8)
        ed_v.setSpacing(6)

        info_row = QtWidgets.QHBoxLayout()
        info_row.setSpacing(6)
        self.target_lbl = QtWidgets.QLabel("点选词条修改读音", self.editor_frame)
        self.target_lbl.setProperty("role", "subtitle")
        self.target_lbl.setWordWrap(True)
        info_row.addWidget(self.target_lbl, 1)

        self.btn_adopt = PillButton("采用候选", variant="soft", parent=self.editor_frame)
        self.btn_adopt.setVisible(False)
        self.btn_adopt.clicked.connect(self._adopt_candidate)
        self.btn_source = PillButton("查看来源", variant="ghost", parent=self.editor_frame)
        self.btn_source.setVisible(False)
        self.btn_source.clicked.connect(self._open_finding_url)
        self.btn_save_dict = PillButton("存入词典", variant="ghost", parent=self.editor_frame)
        self.btn_save_dict.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_save_dict.setToolTip("将当前「汉字=平假名」保存到跨歌曲个人注音词典")
        self.btn_save_dict.setEnabled(False)
        self.btn_save_dict.clicked.connect(self.save_selected_to_dict)
        self.btn_word_play = PillButton("🔊 试听此词", variant="soft", parent=self.editor_frame)
        self.btn_word_play.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_word_play.setEnabled(False)
        self.btn_word_play.clicked.connect(self.play_selected_word)
        for b in (self.btn_adopt, self.btn_source, self.btn_save_dict, self.btn_word_play):
            info_row.addWidget(b, 0)
        ed_v.addLayout(info_row)

        inp_row = QtWidgets.QHBoxLayout()
        inp_row.setSpacing(6)
        self.reading_edit = QtWidgets.QLineEdit(self.editor_frame)
        self.reading_edit.setFont(QtGui.QFont("BIZ UDPGothic", 11))
        self.reading_edit.setPlaceholderText("输入读音（Enter 应用，留空清除）")
        self.reading_edit.setEnabled(False)
        self.reading_edit.returnPressed.connect(self.apply_single_edit)
        self.btn_apply_one = PillButton("只改此处", variant="primary", parent=self.editor_frame)
        self.btn_apply_one.setEnabled(False)
        self.btn_apply_one.clicked.connect(self.apply_single_edit)
        self.btn_apply_all = PillButton("改全文同词", variant="soft", parent=self.editor_frame)
        self.btn_apply_all.setEnabled(False)
        self.btn_apply_all.clicked.connect(self.apply_all_edit)
        self.btn_confirm = PillButton("确认无误", variant="default", parent=self.editor_frame)
        self.btn_confirm.setEnabled(False)
        self.btn_confirm.clicked.connect(self.confirm_selected)
        self.btn_revert = PillButton("撤回", variant="ghost", parent=self.editor_frame)
        self.btn_revert.setEnabled(False)
        self.btn_revert.clicked.connect(self.revert_selected)
        inp_row.addWidget(self.reading_edit, 1)
        for b in (self.btn_apply_one, self.btn_apply_all, self.btn_confirm, self.btn_revert):
            inp_row.addWidget(b, 0)
        self._reading_controls = (self.reading_edit, self.btn_apply_one, self.btn_apply_all,
                                  self.btn_confirm, self.btn_revert)
        self.mixed_combo = QtWidgets.QComboBox(self.editor_frame)
        self.mixed_combo.setToolTip("汉字候选只替换当前这一处，保留助词和时间标签")
        self.btn_mix_apply = PillButton("只改此处", variant="primary", parent=self.editor_frame)
        self.btn_mix_keep = PillButton("保留谚文", variant="default", parent=self.editor_frame)
        self.btn_mix_apply.clicked.connect(lambda: self._choose_mixed(self.mixed_combo.currentData()))
        self.btn_mix_keep.clicked.connect(lambda: self._choose_mixed(""))
        self._mixed_controls = (self.mixed_combo, self.btn_mix_apply, self.btn_mix_keep)
        for widget in self._mixed_controls:
            inp_row.addWidget(widget, int(widget is self.mixed_combo))
            widget.hide()
        ed_v.addLayout(inp_row)
        lay.addWidget(self.editor_frame)

        # 5. Persistent Compact Audio Audition Strip
        self.audio_frame = QtWidgets.QFrame(self)
        self.audio_frame.setObjectName("RubyAudioBar")
        au_v = QtWidgets.QVBoxLayout(self.audio_frame)
        au_v.setContentsMargins(10, 7, 10, 7)
        au_v.setSpacing(5)

        au_top = QtWidgets.QHBoxLayout()
        au_top.setSpacing(6)
        self.btn_play_toggle = PillButton("▶ 播放", variant="soft", parent=self.audio_frame)
        self.btn_play_toggle.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_play_toggle.clicked.connect(self.toggle_play)
        self.sw_slow = ToggleSwitch(False, "0.75×", hint="慢速试听（保留音高），便于听清快速连读", parent=self.audio_frame)
        self.audio_time_lbl = QtWidgets.QLabel("--:-- / --:--", self.audio_frame)
        self.audio_time_lbl.setProperty("role", "mono")
        self.audio_name_lbl = QtWidgets.QLabel("未绑定音频", self.audio_frame)
        self.audio_name_lbl.setProperty("role", "muted")
        self.btn_switch_track = PillButton("切换音轨", variant="ghost", parent=self.audio_frame)
        self.btn_switch_track.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_switch_track.setVisible(False)
        self.btn_switch_track.clicked.connect(self._swap_audio_track)
        self.btn_pick_audio = PillButton("选音频…", variant="ghost", parent=self.audio_frame)
        self.btn_pick_audio.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_pick_audio.clicked.connect(self._browse_audio)

        au_top.addWidget(self.btn_play_toggle, 0)
        au_top.addWidget(self.sw_slow, 0)
        au_top.addWidget(self.audio_time_lbl, 0)
        au_top.addWidget(self.audio_name_lbl, 1)
        au_top.addWidget(self.btn_switch_track, 0)
        au_top.addWidget(self.btn_pick_audio, 0)
        au_v.addLayout(au_top)

        self.audio_slider = _SeekSlider(QtCore.Qt.Orientation.Horizontal, self.audio_frame)
        self.audio_slider.setRange(0, 1000)
        self.audio_slider.setValue(0)
        self.audio_slider.setEnabled(False)
        self.audio_slider.setToolTip("拖动或点击进度条任意位置跳转试听")
        self.audio_slider.sliderPressed.connect(self._on_slider_pressed)
        self.audio_slider.sliderReleased.connect(self._on_slider_released)
        self.audio_slider.sliderMoved.connect(self._on_slider_moved)
        self.audio_slider.seek_clicked.connect(self._on_slider_clicked)
        au_v.addWidget(self.audio_slider)
        lay.addWidget(self.audio_frame)

    def _restyle(self, *_args) -> None:
        t = THEME.tokens
        box_css = (
            f"background-color: {t.surface_input}; border: 1px solid {t.border_subtle}; border-radius: 11px;"
        )
        self.queue_frame.setStyleSheet(f"#RubyQueueBar {{ {box_css} }}")
        self.editor_frame.setStyleSheet(f"#RubyInlineEditor {{ {box_css} }}")
        self.audio_frame.setStyleSheet(f"#RubyAudioBar {{ {box_css} }}")
        self._host.update()

    # ------------------------------------------------------------------ Audio Controls
    @property
    def audio_path(self) -> str:
        return self._audio_path

    def set_audio_source(self, primary_path: str, *, alt_path: str = "") -> None:
        primary = str(primary_path or "")
        alt = str(alt_path or "")
        if primary and not Path(primary).is_file():
            primary = ""
        if alt and (not Path(alt).is_file() or alt == primary):
            alt = ""
        self._alt_audio_path = alt
        if primary != self._audio_path:
            self.stop_play()
            self._audio_path = primary
            self._audio_dur = 0.0
            self.audio_slider.setValue(0)
            if primary:
                self._load_audio_meta_async(primary)
        self._refresh_audio_bar()
        self._refresh_all_cards_state()
        self._update_editor_panel()

    def _load_audio_meta_async(self, path_str: str) -> None:
        def _work():
            try:
                dur = self._player.preload(path_str)
            except Exception:
                try:
                    dur = float(audio_tools.probe_audio_info(path_str).get("duration_sec") or 0.0)
                except Exception:
                    dur = 0.0
            self._audio_meta_ready.emit(path_str, float(dur))

        self._player.load_async(_work)

    def _on_audio_ready(self, path_str: str, dur: float) -> None:
        if path_str != self._audio_path:
            return
        self._audio_dur = max(0.0, float(dur))
        self.audio_slider.setEnabled(self._audio_dur > 0.1)
        if self._audio_dur > 0.1:
            self.audio_slider.setRange(0, max(1, int(round(self._audio_dur * 10))))
        self._refresh_audio_bar()

    def _refresh_audio_bar(self) -> None:
        has_aud = bool(self._audio_path and Path(self._audio_path).is_file())
        self.btn_play_toggle.setEnabled(has_aud)
        self.btn_play_toggle.setText("⏸ 停止" if self._play_timer.isActive() else "▶ 播放")
        if has_aud:
            p = Path(self._audio_path)
            stem_l = p.stem.lower()
            if any(k in stem_l for k in ("chorus", "backing", "和声")):
                tag = "和声"
            elif any(k in stem_l for k in ("instrumental", "off_vocal", "off vocal", "伴奏")):
                tag = "伴奏"
            elif "vocal" in stem_l or "人声" in stem_l:
                tag = "人声"
            else:
                tag = "原曲"
            self.audio_name_lbl.setText(f"{tag}：{p.name}")
            self.audio_name_lbl.setToolTip(str(p))
            cur = self._player.current_time() if self._play_timer.isActive() else (self.audio_slider.value() / 10.0)
            self.audio_time_lbl.setText(f"{_fmt_mmss(cur)} / {_fmt_mmss(self._audio_dur if self._audio_dur > 0 else None)}")
        else:
            self.audio_name_lbl.setText("未绑定音频")
            self.audio_name_lbl.setToolTip("")
            self.audio_time_lbl.setText("--:-- / --:--")
            self.audio_slider.setEnabled(False)
        if self._alt_audio_path and Path(self._alt_audio_path).is_file():
            alt_stem = Path(self._alt_audio_path).stem.lower()
            if any(k in alt_stem for k in ("chorus", "backing", "和声")):
                lbl = "切至和声"
            elif any(k in alt_stem for k in ("instrumental", "off_vocal", "off vocal", "伴奏")):
                lbl = "切至伴奏"
            elif "vocal" in alt_stem or "人声" in alt_stem:
                lbl = "切至人声"
            else:
                lbl = "切至原曲"
            self.btn_switch_track.setText(lbl)
            self.btn_switch_track.setVisible(True)
        else:
            self.btn_switch_track.setVisible(False)

    def _swap_audio_track(self) -> None:
        if self._alt_audio_path and Path(self._alt_audio_path).is_file():
            old = self._audio_path
            self.set_audio_source(self._alt_audio_path, alt_path=old)

    def _browse_audio(self) -> None:
        chosen, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "选择用于注音核对的音频（原唱或分离人声 vocals.wav）",
            str(Path(self._audio_path).parent) if self._audio_path else "",
            "音频 (*.wav *.flac *.mp3 *.m4a *.ogg *.aac);;所有文件 (*.*)",
        )
        if chosen:
            self.set_audio_source(chosen, alt_path=self._audio_path)
            self.audio_picked.emit(str(Path(chosen).resolve()))

    def _play_range(self, start_sec: float, end_sec: float | None, *, row: int | None = None) -> None:
        if not self._audio_path or not Path(self._audio_path).is_file():
            self._browse_audio()
            if not self._audio_path:
                return
        speed = 0.75 if self.sw_slow.isChecked() else 1.0
        if self._player.play_window(self._audio_path, start_sec, end_sec, speed=speed):
            if self._audio_dur <= 0.1 and self._player.duration_sec > 0.1:
                self._on_audio_ready(self._audio_path, self._player.duration_sec)
            self._playing_row = row
            if self._audio_dur > 0:
                self.audio_slider.blockSignals(True)
                self.audio_slider.setValue(min(self.audio_slider.maximum(), int(round(start_sec * 10))))
                self.audio_slider.blockSignals(False)
            self._play_timer.start()
            self._refresh_audio_bar()
            self._refresh_all_cards_state()

    def play_line(self, dl: dr.DualLine) -> None:
        if self._play_timer.isActive() and self._playing_row == dl.row:
            self.stop_play()
            return
        if dl.start_sec is not None:
            s = max(0.0, dl.start_sec - 0.15)
            e = (dl.end_sec + 0.25) if (dl.end_sec is not None and dl.end_sec > dl.start_sec) else (dl.start_sec + 5.0)
            self._play_range(s, e, row=dl.row)
            return
        # Untimed line: check if any word in this line has a CTC audio_time from listening check
        row_times = [t for (r, _o, _b), t in self._audio_times.items() if r == dl.row]
        if row_times:
            s = max(0.0, min(row_times) - 0.6)
            e = max(row_times) + 2.2
            self._play_range(s, e, row=dl.row)
            return
        # Fallback: play from slider position continuously
        cur = self.audio_slider.value() / 10.0
        self._play_range(cur, None, row=dl.row)

    def play_selected_word(self) -> None:
        if self._selected_line is None:
            return
        if self._selected_span is not None:
            key = (self._selected_line.row, self._selected_span.offset, self._selected_span.surface)
            t_word = self._lookup_audio_time(key)
            if t_word is not None:
                self._play_range(max(0.0, t_word - 1.2), t_word + 2.4, row=self._selected_line.row)
                return
        self.play_line(self._selected_line)

    def toggle_play(self) -> None:
        if self._play_timer.isActive():
            self.stop_play()
            return
        if self._selected_line is not None and self._selected_line.start_sec is not None:
            self.play_line(self._selected_line)
            return
        cur = self.audio_slider.value() / 10.0
        self._play_range(cur, None, row=None)

    def _on_slider_pressed(self) -> None:
        self._slider_dragging = True

    def _on_slider_moved(self, val: int) -> None:
        self.audio_time_lbl.setText(f"{_fmt_mmss(val / 10.0)} / {_fmt_mmss(self._audio_dur if self._audio_dur > 0 else None)}")

    def _on_slider_clicked(self, val: int) -> None:
        sec = val / 10.0
        if self._audio_path:
            self._play_range(sec, None, row=None)

    def _on_slider_released(self) -> None:
        self._slider_dragging = False
        sec = self.audio_slider.value() / 10.0
        if self._audio_path:
            self._play_range(sec, None, row=None)

    def _on_play_tick(self) -> None:
        if not self._player.is_playing:
            self.stop_play()
            return
        cur = self._player.current_time()
        if not self._slider_dragging and self._audio_dur > 0:
            self.audio_slider.blockSignals(True)
            self.audio_slider.setValue(min(self.audio_slider.maximum(), int(round(cur * 10))))
            self.audio_slider.blockSignals(False)
        self.audio_time_lbl.setText(f"{_fmt_mmss(cur)} / {_fmt_mmss(self._audio_dur if self._audio_dur > 0 else None)}")

    def stop_play(self) -> None:
        self._play_timer.stop()
        self._player.stop()
        if self._playing_row is not None:
            self._playing_row = None
            self._refresh_all_cards_state()
        self._refresh_audio_bar()

    def cleanup(self) -> None:
        self.stop_play()
        self._player.cleanup()

    # ------------------------------------------------------------------ Findings & Pending Queue
    def _lookup_finding(self, key: tuple[int, int, str]) -> proofing.Finding | None:
        if key in self._findings:
            return self._findings[key]
        row, off, surf = key
        end = off + len(surf)
        for (fr, foff, fbase), f in self._findings.items():
            if fr == row and not (foff + len(fbase) <= off or foff >= end):
                return f
        return None

    def _lookup_audio_time(self, key: tuple[int, int, str]) -> float | None:
        if key in self._audio_times:
            return self._audio_times[key]
        row, off, surf = key
        end = off + len(surf)
        for (fr, foff, fbase), sec in self._audio_times.items():
            if fr == row and not (foff + len(fbase) <= off or foff >= end):
                return sec
        return None

    def set_warnings(self, warnings: list[str]) -> None:
        self._warnings = list(warnings or [])
        self._rebuild_pending()
        self._refresh_all_cards_state()

    def merge_findings(
        self,
        findings: list[proofing.Finding],
        kind: str,
        *,
        audio_source: str = "",
        audio_times: dict[tuple[int, int, str], float] | None = None,
    ) -> int:
        """Merge findings from listening check or online name check and focus the first pending item."""
        if audio_source:
            self.set_audio_source(audio_source, alt_path=self._audio_path if self._audio_path != audio_source else self._alt_audio_path)
        if audio_times:
            self._audio_times.update(audio_times)

        prev = {k: f for k, f in self._findings.items() if self._origins.get(k) != kind}
        self._findings = prev
        for item in findings:
            self._findings[item.key] = item
            self._origins[item.key] = kind

        self._rebuild_pending()
        self._refresh_all_cards_state()
        if self._pending:
            self._select_pending_entry(self._pending[0], scroll=True)
        else:
            self._update_editor_panel()
        return len(self._pending)

    def reset_mixed_review(self) -> None:
        self._review_mixed = False
        self._mixed_items.clear()
        self._kept_hangul.clear()
        self._last_text = None

    def start_mixed_review(self, text: str, saved=None) -> None:
        self.reset_mixed_review()
        self._review_mixed = True
        self.set_text(text, force=True, saved_mixed=saved)
        if self._pending:
            self._select_pending_entry(self._pending[0])

    def mixed_review_state(self):
        if self._review_mixed and self._lang == "ko":
            return korean_review_state.dump_kept(self._kept_hangul)
        return None

    def _choose_mixed(self, choice: str) -> None:
        dl, sp = self._selected_line, self._selected_span
        if dl is not None and sp is not None:
            item = self._mixed_items.get((dl.row, sp.offset, sp.surface))
            if item and (choice == "" or choice in item.options):
                self.mixed_choice.emit(item, choice)

    def accept_mixed_choice(self, item: korean_mixed.Occurrence, text: str) -> None:
        if text == self._last_text and self._selected_line is not None:
            self._kept_hangul.add(item)
        self.set_text(text, force=True)
        if self._pending:
            self._select_pending_entry(self._pending[0])

    def _pending_keys_set(self) -> set[tuple[int, int, str]]:
        return {e.key for e in self._pending}

    def _rebuild_pending(self) -> None:
        pending: list[_PendingEntry] = []
        seen: set[tuple[int, int, str]] = set()
        # Collect warning keywords for matching
        warn_terms: list[tuple[str, str]] = []
        for w in self._warnings:
            for q in re.findall("「([^」]+)」", w):
                warn_terms.append((q, w))

        for dl in self._rows:
            for sp in dl.spans:
                if sp.surface.isspace():
                    continue
                key = (dl.row, sp.offset, sp.surface)
                mixed = self._mixed_items.get(key)
                if mixed is not None:
                    if mixed not in self._kept_hangul:
                        pending.append(_PendingEntry(
                            key, dl.row, sp.offset, sp.surface, mixed.stem,
                            "同音或词义待定 · " + " / ".join(mixed.options),
                            origin="mixed", audio_sec=dl.start_sec,
                        ))
                    continue
                if key in self._checked_keys or key in self._modified_keys:
                    continue
                finding = self._lookup_finding(key)
                if finding is not None:
                    if finding.verified:
                        continue
                    if key not in seen:
                        seen.add(key)
                        pending.append(
                            _PendingEntry(
                                key=key,
                                row=dl.row,
                                offset=sp.offset,
                                surface=sp.surface,
                                current_reading=sp.top_kana,
                                note=finding.note,
                                candidate=finding.kana,
                                url=finding.url,
                                origin=self._origins.get(finding.key, ""),
                                audio_sec=self._lookup_audio_time(key) or dl.start_sec,
                            )
                        )
                    continue
                # Warning match or missing reading on kanji
                if sp.is_kanji and not sp.top_kana:
                    if key not in seen:
                        seen.add(key)
                        pending.append(
                            _PendingEntry(
                                key=key,
                                row=dl.row,
                                offset=sp.offset,
                                surface=sp.surface,
                                current_reading="",
                                note="缺少平假名读音，请手动填写",
                                audio_sec=self._lookup_audio_time(key) or dl.start_sec,
                            )
                        )
                    continue
                for term, wmsg in warn_terms:
                    if term == sp.surface and key not in seen:
                        seen.add(key)
                        pending.append(
                            _PendingEntry(
                                key=key,
                                row=dl.row,
                                offset=sp.offset,
                                surface=sp.surface,
                                current_reading=sp.top_kana,
                                note=wmsg,
                                audio_sec=self._lookup_audio_time(key) or dl.start_sec,
                            )
                        )
                        break

        self._pending = pending
        self.pending_combo.blockSignals(True)
        self.pending_combo.clear()
        for entry in pending:
            rd = entry.current_reading or "待填写"
            cand = f" → {entry.candidate}" if entry.candidate else ""
            loc = f"第{entry.row}行"
            if entry.origin == "mixed":
                loc += f"第{entry.offset + 1}字"
            self.pending_combo.addItem(f"{loc}「{entry.surface}」({rd}{cand}) · {entry.note[:26]}")
        self.pending_combo.blockSignals(False)

        has_any_check = bool(self._findings or self._warnings or pending)
        self.queue_frame.setVisible(has_any_check)
        if pending:
            self.pending_badge.set_tone("warn", f"待核对 {len(pending)} 处")
            self.btn_prev_pend.setEnabled(True)
            self.btn_next_pend.setEnabled(True)
            self.pending_combo.setEnabled(True)
        elif has_any_check:
            self.pending_badge.set_tone("ok", "全部已核对")
            self.btn_prev_pend.setEnabled(False)
            self.btn_next_pend.setEnabled(False)
            self.pending_combo.setEnabled(False)

    def _step_pending(self, delta: int) -> None:
        if not self._pending:
            return
        cur_idx = self.pending_combo.currentIndex()
        if cur_idx < 0:
            nxt = 0
        else:
            nxt = (cur_idx + delta) % len(self._pending)
        self.pending_combo.setCurrentIndex(nxt)
        self._select_pending_entry(self._pending[nxt], scroll=True)

    def _jump_pending_index(self, idx: int) -> None:
        if 0 <= idx < len(self._pending):
            self._select_pending_entry(self._pending[idx], scroll=True)

    def _select_pending_entry(self, entry: _PendingEntry, *, scroll: bool = True) -> None:
        for dl in self._rows:
            if dl.row != entry.row:
                continue
            for sp in dl.spans:
                if sp.offset == entry.offset and sp.surface == entry.surface:
                    self._on_span_clicked(dl, sp, scroll=scroll)
                    return

    # ------------------------------------------------------------------ Text & Rendering
    def set_language(self, lang: str) -> None:
        new_lang = lang if lang in ("auto", "ja", "ko", "zh", "en") else "auto"
        self.sw_all_kana.setVisible(new_lang == "ja")
        if new_lang != self._lang:
            self._lang = new_lang
            if self._last_text:
                self.set_text(self._last_text, force=True)

    def set_text(self, text: str, force: bool = False, *, saved_mixed=None) -> None:
        if not force and text == self._last_text:
            return
        prev_row = self._selected_line.row if self._selected_line is not None else None
        prev_sel = (
            (self._selected_line.row, self._selected_span.offset, self._selected_span.surface)
            if (self._selected_line and self._selected_span)
            else None
        )
        self._last_text = text
        self._mixed_items = {}
        if self._review_mixed and self._lang == "ko":
            self._mixed_items = {item.key: item for item in korean_mixed.inspect_lyrics(text)
                                 if not item.chosen}
            if saved_mixed is not None:
                self._kept_hangul = korean_review_state.restore_kept(saved_mixed, self._mixed_items.values())
            # Keep choices are per occurrence. Resolving another homophone in
            # the same line must not re-open a decision the user already made.
            self._kept_hangul.intersection_update(self._mixed_items.values())

        while self._v.count() > 1:
            item = self._v.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._cards.clear()

        if not text.strip():
            self._rows = []
            self._selected_line = None
            self._selected_span = None
            self.count_lbl.setText("暂无歌词")
            self._rebuild_pending()
            self._update_editor_panel()
            return

        show_kana = self._lang == "ja" and self.sw_all_kana.isChecked()
        rows = dr.build_dual_ruby(text, show_kana_on_kana=show_kana, lang=self._lang)
        self._rows = rows
        self.count_lbl.setText(f"{len(rows)} 行")
        self._rebuild_pending()

        # Re-bind selected line/span if still present
        self._selected_line = None
        self._selected_span = None
        if prev_sel is not None:
            for dl in rows:
                if dl.row == prev_sel[0]:
                    self._selected_line = dl
                    for sp in dl.spans:
                        if sp.offset == prev_sel[1] and sp.surface == prev_sel[2]:
                            self._selected_span = sp
                            break
                    break
        elif prev_row is not None:
            self._selected_line = next((dl for dl in rows if dl.row == prev_row), None)

        pend_set = self._pending_keys_set()
        has_aud = bool(self._audio_path and Path(self._audio_path).is_file())
        show_rom = self.sw_dual_ruby.isChecked()
        sel_key = (
            (self._selected_line.row, self._selected_span.offset, self._selected_span.surface)
            if (self._selected_line and self._selected_span)
            else None
        )
        sel_row_num = self._selected_line.row if self._selected_line is not None else None

        for dl in rows[:240]:
            card = _DualLineCanvas(
                dl,
                show_romaji=show_rom,
                selected_key=sel_key,
                is_selected_line=(dl.row == sel_row_num),
                pending_keys=pend_set,
                modified_keys=self._modified_keys,
                has_audio=has_aud,
                is_playing_line=(self._playing_row == dl.row),
                parent=self._host,
            )
            card.line_clicked.connect(self.line_clicked.emit)
            card.row_selected.connect(self._on_row_selected)
            card.span_clicked.connect(self._on_span_clicked)
            card.play_clicked.connect(self.play_line)
            self._v.insertWidget(self._v.count() - 1, card)
            self._cards[dl.row] = card

        self._update_editor_panel()

    def _refresh_all_cards_state(self) -> None:
        pend_set = self._pending_keys_set()
        has_aud = bool(self._audio_path and Path(self._audio_path).is_file())
        sel_key = (
            (self._selected_line.row, self._selected_span.offset, self._selected_span.surface)
            if (self._selected_line and self._selected_span)
            else None
        )
        sel_row_num = self._selected_line.row if self._selected_line is not None else None
        for row_num, card in self._cards.items():
            card.set_state(
                selected_key=sel_key,
                is_selected_line=(row_num == sel_row_num),
                pending_keys=pend_set,
                modified_keys=self._modified_keys,
                has_audio=has_aud,
                is_playing_line=(self._playing_row == row_num),
            )

    # ------------------------------------------------------------------ Inline Word & Whole-Line Selection
    def _on_row_selected(self, dl: dr.DualLine) -> None:
        self._selected_line = dl
        self._selected_span = None
        self._refresh_all_cards_state()
        self._update_editor_panel()
    def _on_span_clicked(self, dl: dr.DualLine, sp: dr.DualSpan, *, scroll: bool = False) -> None:
        self._selected_line = dl
        self._selected_span = sp
        self.line_clicked.emit(dl.row)
        self._refresh_all_cards_state()
        self._update_editor_panel()

        # Sync pending combo selection if this span is in pending list
        key = (dl.row, sp.offset, sp.surface)
        for i, entry in enumerate(self._pending):
            if entry.key == key:
                self.pending_combo.blockSignals(True)
                self.pending_combo.setCurrentIndex(i)
                self.pending_combo.blockSignals(False)
                break

        if scroll and dl.row in self._cards:
            self.scroll.ensureWidgetVisible(self._cards[dl.row], 20, 60)
        if key in self._mixed_items:
            self.mixed_combo.setFocus()
        else:
            self.reading_edit.setFocus()
            self.reading_edit.selectAll()

    def _update_editor_panel(self) -> None:
        dl = self._selected_line
        sp = self._selected_span
        has_word = dl is not None and sp is not None
        has_line = dl is not None
        has_aud = bool(self._audio_path and Path(self._audio_path).is_file())

        mixed = self._mixed_items.get((dl.row, sp.offset, sp.surface)) if has_word else None
        for control in self._mixed_controls:
            control.setVisible(mixed is not None)
        for control in self._reading_controls:
            control.setVisible(mixed is None)
        self.btn_save_dict.setVisible(mixed is None)
        if mixed is not None:
            self.btn_adopt.hide()
            self.btn_source.hide()
            self.btn_word_play.setEnabled(has_aud)
            self.btn_word_play.setText("🔊 试听此词")
            prompt = "已保留谚文，可重新选字" if mixed in self._kept_hangul else "请选择词义，或保留谚文"
            self.target_lbl.setText(f"第 {dl.row} 行第 {sp.offset + 1} 字「{mixed.word}」· {prompt}")
            self.mixed_combo.clear()
            for han in mixed.options:
                self.mixed_combo.addItem(mixed.label(han), han)
            return

        self.reading_edit.setEnabled(has_word)
        self.btn_apply_one.setEnabled(has_word)
        self.btn_apply_all.setEnabled(has_word)
        self.btn_confirm.setEnabled(has_word)
        self.btn_revert.setEnabled(has_word)
        self.btn_save_dict.setEnabled(bool(has_word and readings.HAN.fullmatch(sp.surface)))

        if not has_line:
            self.target_lbl.setText("点选词条改音，点行空白试听整句")
            self.reading_edit.clear()
            self.btn_adopt.setVisible(False)
            self.btn_source.setVisible(False)
            self.btn_word_play.setText("🔊 试听此词")
            self.btn_word_play.setEnabled(False)
            return

        if not has_word:
            time_span = ""
            if dl.start_sec is not None:
                time_span = f" · {_fmt_sec_precise(dl.start_sec)}"
                if dl.end_sec is not None:
                    time_span += f"–{_fmt_sec_precise(dl.end_sec)}"
            self.target_lbl.setText(f"第 {dl.row} 行{time_span} · 整句已选")
            self.reading_edit.clear()
            self.btn_adopt.setVisible(False)
            self.btn_source.setVisible(False)
            self.btn_word_play.setText("🔊 试听本句")
            self.btn_word_play.setEnabled(has_aud)
            return

        key = (dl.row, sp.offset, sp.surface)
        finding = self._lookup_finding(key)
        t_sec = self._lookup_audio_time(key)
        if t_sec is None:
            t_sec = dl.start_sec
        self.btn_word_play.setText("🔊 试听此词")
        self.btn_word_play.setEnabled(has_aud)

        time_tag = f" · {_fmt_sec_precise(t_sec)}" if t_sec is not None else ""
        if finding is not None:
            detail = f"第 {dl.row} 行「{sp.surface}」{time_tag} · {finding.note}"
            if finding.kana:
                detail += f"（候选：{finding.kana}）"
            self.btn_adopt.setVisible(bool(finding.kana))
            self.btn_adopt.setText(f"采用「{finding.kana}」" if finding.kana else "采用候选")
            self.btn_source.setVisible(bool(finding.url))
        else:
            tag = "外来词原文" if sp.is_gloss else ("自定义 @Ruby" if sp.is_override else "自动注音")
            detail = f"第 {dl.row} 行「{sp.surface}」{time_tag} · {tag}"
            self.btn_adopt.setVisible(False)
            self.btn_source.setVisible(False)

        self.target_lbl.setText(detail)
        self.reading_edit.setText(sp.top_kana or "")

    def _validate_reading_input(self, val: str) -> str | None:
        cleaned = val.strip()
        if re.search(r"[\[\],<>\r\n]", cleaned):
            QtWidgets.QMessageBox.warning(self, "读音格式无效", "请填写假名或罗马音，勿包含时间标签、逗号或换行。")
            return None
        return cleaned

    def apply_single_edit(self) -> None:
        if self._selected_line is None or self._selected_span is None:
            return
        val = self._validate_reading_input(self.reading_edit.text())
        if val is None:
            return
        dl, sp = self._selected_line, self._selected_span
        try:
            updated = _apply_occurrence_reading(self._last_text, dl.row, sp.offset, sp.surface, val)
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "无法应用修改", str(exc))
            return
        key = (dl.row, sp.offset, sp.surface)
        self._modified_keys.add(key)
        self._checked_keys.add(key)
        self.text_edited.emit(updated, f"已修改第 {dl.row} 行「{sp.surface}」→「{val or '清空'}」")
        self.set_text(updated, force=True)
        if self._pending:
            self._select_pending_entry(self._pending[0], scroll=True)

    def apply_all_edit(self) -> None:
        if self._selected_line is None or self._selected_span is None:
            return
        val = self._validate_reading_input(self.reading_edit.text())
        if val is None:
            return
        dl, sp = self._selected_line, self._selected_span
        try:
            updated = _apply_all_occurrences_reading(self._last_text, sp.surface, val)
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "无法批量修改", str(exc))
            return
        for row_dl in self._rows:
            for item_sp in row_dl.spans:
                if item_sp.surface == sp.surface:
                    k = (row_dl.row, item_sp.offset, item_sp.surface)
                    self._modified_keys.add(k)
                    self._checked_keys.add(k)
        self.text_edited.emit(updated, f"已将全文「{sp.surface}」统一改为「{val or '清空'}」")
        self.set_text(updated, force=True)

    def _adopt_candidate(self) -> None:
        if self._selected_line is None or self._selected_span is None:
            return
        key = (self._selected_line.row, self._selected_span.offset, self._selected_span.surface)
        finding = self._lookup_finding(key)
        if finding and finding.kana:
            self.reading_edit.setText(finding.kana)
            self.apply_single_edit()

    def _open_finding_url(self) -> None:
        if self._selected_line is None or self._selected_span is None:
            return
        key = (self._selected_line.row, self._selected_span.offset, self._selected_span.surface)
        finding = self._lookup_finding(key)
        if finding and finding.url:
            webbrowser.open(finding.url)

    def confirm_selected(self) -> None:
        if self._selected_line is None or self._selected_span is None:
            return
        key = (self._selected_line.row, self._selected_span.offset, self._selected_span.surface)
        self._checked_keys.add(key)
        self._rebuild_pending()
        self._refresh_all_cards_state()
        if self._pending:
            self._select_pending_entry(self._pending[0], scroll=True)
        else:
            self._update_editor_panel()

    def revert_selected(self) -> None:
        if self._selected_line is None or self._selected_span is None:
            return
        dl, sp = self._selected_line, self._selected_span
        key = (dl.row, sp.offset, sp.surface)
        self._modified_keys.discard(key)
        self._checked_keys.discard(key)
        try:
            updated = _revert_occurrence_reading(self._last_text, dl.row, sp.offset, sp.surface)
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "撤回失败", str(exc))
            return
        self.text_edited.emit(updated, f"已撤回第 {dl.row} 行「{sp.surface}」的修改")

    def save_selected_to_dict(self) -> bool:
        """Save the selected kanji/hanja word and its current reading (kana or Hangul) into personal dictionary."""
        if self._selected_span is None:
            return False
        surface = self._selected_span.surface.strip()
        if not readings.HAN.fullmatch(surface):
            QtWidgets.QMessageBox.warning(self, "无法存入词典", "个人注音词典仅支持纯汉字词条（例如：空門 / 愛情）。")
            return False
        raw_val = (self.reading_edit.text() or self._selected_span.top_kana or "").strip()
        cleaned = raw_val.replace(" ", "").replace("　", "")
        kana = cleaned if readings.HANGUL.fullmatch(cleaned) else readings._hiragana(cleaned)
        if not kana or not readings.RUBY_VAL.fullmatch(kana):
            QtWidgets.QMessageBox.warning(self, "读音格式无效", "请输入有效的平假名、片假名或韩语谚文读音后再存入个人词典。")
            return False
        entries = dict(lyric_files.load_preferences().get("dictionary", {}))
        entries[surface] = kana
        lyric_files.save_preferences(dictionary=entries)
        self.dict_saved.emit(surface, kana)
        return True


# Backward-compatible alias
DualRubyPreviewWidget = RubyProofreadingWidget


class AudioProofDialog(QtWidgets.QDialog):
    """Native Qt frosted dialog for local CTC listening proofreading (听音校对)."""

    _progress = QtCore.Signal(int, str)
    _done = QtCore.Signal(object, str)

    def __init__(
        self,
        text: str,
        *,
        initial_audio: str = "",
        working_dir: str = "",
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._text = text
        self._work_dir = working_dir
        self._running = False
        self.findings: list[proofing.Finding] = []
        self.audio_times: dict[tuple[int, int, str], float] = {}
        self.audio_source: str = ""

        self.setWindowTitle("听音校对")
        self.resize(620, 310)
        self.setMinimumSize(500, 270)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(12)

        card = GlassCard(
            "听音校对",
            hint="使用本地 kaiwa-kana-ctc 模型识别演唱发音并与歌词对齐，将存疑读音标入「注音」画布供试听修正。音频仅在本机处理，不上传。",
            parent=self,
        )
        self.f_audio = PathField(
            "演唱音频",
            "选择人声 vocals.wav 或原唱",
            "open_file",
            "音频 (*.wav *.flac *.mp3 *.m4a *.ogg *.aac);;所有文件 (*.*)",
            parent=card,
        )
        self.f_audio.set_start_dir_provider(lambda: self._work_dir)
        self.f_audio.changed.connect(self._on_audio_changed)
        card.body.addWidget(self.f_audio)

        self.sw_extract = ToggleSwitch(
            False,
            "先分离人声",
            hint="原唱含伴奏时开启以提升准确率（较慢，临时文件自动清理）；已分离的 vocals.wav 请关闭。",
            parent=card,
        )
        card.body.addWidget(self.sw_extract)

        self.prog_bar = QtWidgets.QProgressBar(card)
        self.prog_bar.setRange(0, 100)
        self.prog_bar.setValue(0)
        self.prog_bar.setVisible(False)
        self.status_lbl = QtWidgets.QLabel("", card)
        self.status_lbl.setProperty("role", "subtitle")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setVisible(False)
        card.body.addWidget(self.prog_bar)
        card.body.addWidget(self.status_lbl)
        lay.addWidget(card)

        foot = QtWidgets.QHBoxLayout()
        foot.addStretch(1)
        self.btn_cancel = PillButton("取消", variant="ghost", parent=self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_start = PillButton("开始校对", variant="primary", parent=self)
        self.btn_start.clicked.connect(self._start)
        foot.addWidget(self.btn_cancel)
        foot.addWidget(self.btn_start)
        lay.addLayout(foot)

        self._progress.connect(self._on_progress)
        self._done.connect(self._on_done)

        if initial_audio and Path(initial_audio).is_file():
            self.f_audio.set_path(initial_audio)

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        apply_windows_backdrop(self, dark=THEME.tokens.is_dark)

    def _on_audio_changed(self, path_str: str) -> None:
        if path_str:
            stem = Path(path_str).stem.lower()
            is_vocal = ("vocal" in stem and "off" not in stem) or ("人声" in stem)
            self.sw_extract.setChecked(not is_vocal, animate=False)

    def _start(self) -> None:
        aud = self.f_audio.path()
        if not aud or not Path(aud).is_file():
            self.status_lbl.setVisible(True)
            self.status_lbl.setText("请先选择有效的音频文件。")
            return
        if not self._text.strip():
            self.status_lbl.setVisible(True)
            self.status_lbl.setText("当前歌词为空，无法核对。")
            return

        split = self.sw_extract.isChecked()
        required = [model_kit.KANA, model_kit.VOCAB] + ([model_kit.MDX] if split else [])
        missing = [n for n in required if not model_kit.ready(n)]
        if missing:
            mb = sum(model_kit.FILES[n][1] for n in missing) / 1048576.0
            ans = QtWidgets.QMessageBox.question(
                self,
                "下载听音模型",
                f"需要下载约 {mb:.1f} MB 的本地模型，是否立即下载并开始核对？",
            )
            if ans != QtWidgets.QMessageBox.StandardButton.Yes:
                return

        self._running = True
        self.btn_start.setEnabled(False)
        self.btn_cancel.setEnabled(False)
        self.prog_bar.setVisible(True)
        self.prog_bar.setValue(2)
        self.status_lbl.setVisible(True)
        self.status_lbl.setText("正在准备歌词与听音模型…")

        text_snap = self._text

        def _work():
            try:
                import singing

                if missing:
                    model_kit.install(missing, lambda p, m: self._progress.emit(int(p * 0.25), m))
                dictionary = lyric_files.load_preferences().get("dictionary", {})
                draft, _ = readings.annotate(text_snap, "kana", dictionary)
                lines, words = rp.index_text(draft)
                found, times = singing.run(
                    Path(aud),
                    lines,
                    words,
                    lambda p, m: self._progress.emit(int(p * 100), m),
                    split,
                )
                self._done.emit((found, times, aud), "")
            except Exception as exc:
                self._done.emit(None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def _on_progress(self, pct: int, msg: str) -> None:
        self.prog_bar.setValue(max(0, min(100, pct)))
        self.status_lbl.setText(msg)

    def _on_done(self, result: Any, err: str) -> None:
        self._running = False
        self.btn_start.setEnabled(True)
        self.btn_cancel.setEnabled(True)
        if err:
            self.status_lbl.setText("听音校对失败：" + err)
            return
        self.findings, self.audio_times, self.audio_source = result
        self.accept()

    def reject(self) -> None:
        if not self._running:
            super().reject()


class NameProofDialog(QtWidgets.QDialog):
    """Native Qt frosted dialog for editable multi-source online name proofing (联网查人名)."""

    _progress = QtCore.Signal(int, str)
    _done = QtCore.Signal(object, str)

    def __init__(self, text: str, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._text = text
        self._running = False
        self.findings: list[proofing.Finding] = []

        dictionary = lyric_files.load_preferences().get("dictionary", {})
        draft, _ = readings.annotate(text, "kana", dictionary)
        self._lines, self._words = rp.index_text(draft)
        auto_names = proofing.name_list(self._lines)

        self.setWindowTitle("联网查人名")
        self.resize(540, 420)
        self.setMinimumSize(440, 340)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(12)

        card = GlassCard(
            "人名读音查询",
            hint="依次查询日语维基、Bangumi、萌娘百科与百度百科（外网不可达时自动切换国内源）。每行一位汉字姓名，结果标入「注音」画布。",
            parent=self,
        )
        self.names_edit = QtWidgets.QPlainTextEdit(card)
        self.names_edit.setFont(QtGui.QFont("BIZ UDPGothic", 11))
        self.names_edit.setPlaceholderText("每行输入一位歌词中出现的汉字姓名，例如：\n空門蒼\n高森奈津美")
        self.names_edit.setPlainText("\n".join(auto_names))
        card.body.addWidget(self.names_edit, 1)

        self.prog_bar = QtWidgets.QProgressBar(card)
        self.prog_bar.setRange(0, 100)
        self.prog_bar.setVisible(False)
        self.status_lbl = QtWidgets.QLabel(
            f"已提取 {len(auto_names)} 个候选人名，可增删后查询。" if auto_names else "未提取到人名，可手动输入汉字姓名。",
            card,
        )
        self.status_lbl.setProperty("role", "subtitle")
        self.status_lbl.setWordWrap(True)
        card.body.addWidget(self.prog_bar)
        card.body.addWidget(self.status_lbl)
        lay.addWidget(card, 1)

        foot = QtWidgets.QHBoxLayout()
        foot.addStretch(1)
        self.btn_cancel = PillButton("取消", variant="ghost", parent=self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_go = PillButton("开始查询", variant="primary", parent=self)
        self.btn_go.clicked.connect(self._start)
        foot.addWidget(self.btn_cancel)
        foot.addWidget(self.btn_go)
        lay.addLayout(foot)

        self._progress.connect(self._on_progress)
        self._done.connect(self._on_done)

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        apply_windows_backdrop(self, dark=THEME.tokens.is_dark)

    def _start(self) -> None:
        items = list(dict.fromkeys("".join(x.split()) for x in self.names_edit.toPlainText().splitlines() if x.strip()))
        if not items or any(len(x) > 16 or not readings.HAN.fullmatch(x) for x in items):
            self.status_lbl.setText("请填写歌词中的汉字姓名，每行一位，最多 16 字。")
            return
        missing = [x for x in items if not any(proofing.occurrences(self._lines, self._words, x))]
        if missing:
            self.status_lbl.setText("当前歌词正文中未匹配到：" + "、".join(missing))
            return

        self._running = True
        self.btn_go.setEnabled(False)
        self.btn_cancel.setEnabled(False)
        self.prog_bar.setVisible(True)
        self.prog_bar.setValue(5)
        self.status_lbl.setText("正在联网查询…")

        def _work():
            try:
                res = proofing.check_names(
                    items,
                    self._lines,
                    self._words,
                    lambda p, m: self._progress.emit(int(p * 100), m),
                )
                self._done.emit(res, "")
            except Exception as exc:
                self._done.emit(None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def _on_progress(self, pct: int, msg: str) -> None:
        self.prog_bar.setValue(max(5, min(100, pct)))
        self.status_lbl.setText(msg)

    def _on_done(self, result: Any, err: str) -> None:
        self._running = False
        self.btn_go.setEnabled(True)
        self.btn_cancel.setEnabled(True)
        if err:
            self.status_lbl.setText("查询失败：" + err)
            return
        self.findings = result or []
        self.accept()

    def reject(self) -> None:
        if not self._running:
            super().reject()


class PersonalDictDialog(QtWidgets.QDialog):
    """Native Qt frosted editor for cross-song personal furigana dictionary (汉字=平假名)."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("个人注音词典")
        self.resize(500, 420)
        self.dictionary: dict[str, str] = dict(lyric_files.load_preferences().get("dictionary", {}))

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(12)

        card = GlassCard(
            "个人注音词典",
            hint="跨歌曲通用，每行填写一条规则，格式为「汉字=平假名」，例如：空門=そらかど",
            parent=self,
        )
        self.edit = QtWidgets.QPlainTextEdit(card)
        self.edit.setFont(QtGui.QFont("BIZ UDPGothic", 11))
        self.edit.setPlainText("\n".join(f"{k}={v}" for k, v in self.dictionary.items()))
        card.body.addWidget(self.edit, 1)

        self.err_lbl = QtWidgets.QLabel("", card)
        self.err_lbl.setProperty("role", "subtitle")
        self.err_lbl.setVisible(False)
        card.body.addWidget(self.err_lbl)
        lay.addWidget(card, 1)

        foot = QtWidgets.QHBoxLayout()
        b_imp = PillButton("导入 JSON…", variant="soft", parent=self)
        b_imp.setToolTip("从校对词典 JSON（对象列表或键值对）合并无语境汉字词条")
        b_imp.clicked.connect(self._import_json)
        b_exp = PillButton("导出校对 JSON…", variant="soft", parent=self)
        b_exp.setToolTip("导出为 reading_lexicon 兼容 JSON，可直接用于「词典校对」与命令行")
        b_exp.clicked.connect(self._export_json)
        foot.addWidget(b_imp)
        foot.addWidget(b_exp)
        foot.addStretch(1)
        b_cancel = PillButton("取消", variant="ghost", parent=self)
        b_cancel.clicked.connect(self.reject)
        b_save = PillButton("保存词典", variant="primary", parent=self)
        b_save.clicked.connect(self._save)
        foot.addWidget(b_cancel)
        foot.addWidget(b_save)
        lay.addLayout(foot)

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        apply_windows_backdrop(self, dark=THEME.tokens.is_dark)

    def _parse_editor_entries(self) -> tuple[dict[str, str] | None, str]:
        entries: dict[str, str] = {}
        for n, line in enumerate(self.edit.toPlainText().splitlines(), 1):
            if not line.strip():
                continue
            word, sep, val = line.partition("=")
            word = word.strip()
            raw_val = val.strip()
            val = raw_val if readings.HANGUL.fullmatch(raw_val) else readings._hiragana(raw_val)
            if not sep or not readings.HAN.fullmatch(word) or not readings.RUBY_VAL.fullmatch(val) or word in entries:
                return None, f"第 {n} 行格式错误或词条重复（需要：汉字=平假名 或 汉字=谚文）"
            entries[word] = val
        return entries, ""

    def _import_json(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "导入 JSON 词典", "", "JSON (*.json)")
        if not path:
            return
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except Exception as exc:
            self.err_lbl.setVisible(True)
            self.err_lbl.setStyleSheet(f"color: {THEME.tokens.err};")
            self.err_lbl.setText(f"读取 JSON 失败：{exc}")
            return
        existing, err = self._parse_editor_entries()
        if existing is None:
            self.err_lbl.setVisible(True)
            self.err_lbl.setStyleSheet(f"color: {THEME.tokens.err};")
            self.err_lbl.setText(err)
            return
        added, skipped = self.merge_json_data(raw, existing)
        self.edit.setPlainText("\n".join(f"{k}={v}" for k, v in existing.items()))
        self.err_lbl.setVisible(True)
        self.err_lbl.setStyleSheet(f"color: {THEME.tokens.ok};")
        self.err_lbl.setText(f"已合并 {added} 条规则" + (f"（跳过 {skipped} 条带语境或非纯汉字词条）" if skipped else ""))

    @staticmethod
    def merge_json_data(raw: Any, target: dict[str, str]) -> tuple[int, int]:
        """Merge reading_lexicon JSON or simple {kanji: kana} dict into target dict."""
        pairs: list[tuple[str, str, bool]] = []
        if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
            raw = raw["entries"]
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                surf = str(item.get("surface") or item.get("表记") or "").strip()
                kana = str(item.get("kana") or item.get("假名") or "").strip()
                has_ctx = bool(
                    str(item.get("left_context") or item.get("左文") or "")
                    or str(item.get("right_context") or item.get("右文") or "")
                )
                pairs.append((surf, kana, has_ctx))
        elif isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, str):
                    pairs.append((k.strip(), v.strip(), False))
        added = 0
        skipped = 0
        for surf, kana_raw, has_ctx in pairs:
            cleaned = kana_raw.replace(" ", "").replace("　", "")
            kana = cleaned if readings.HANGUL.fullmatch(cleaned) else readings._hiragana(cleaned)
            if has_ctx or not readings.HAN.fullmatch(surf) or not readings.RUBY_VAL.fullmatch(kana):
                skipped += 1
                continue
            target[surf] = kana
            added += 1
        return added, skipped

    def _export_json(self) -> None:
        entries, err = self._parse_editor_entries()
        if entries is None:
            self.err_lbl.setVisible(True)
            self.err_lbl.setStyleSheet(f"color: {THEME.tokens.err};")
            self.err_lbl.setText(err)
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出校对词典 JSON", "personal_lexicon.json", "JSON (*.json)")
        if not path:
            return
        payload = [
            {"surface": k, "kana": v, "source": "个人注音词典"}
            for k, v in entries.items()
        ]
        try:
            Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            self.err_lbl.setVisible(True)
            self.err_lbl.setStyleSheet(f"color: {THEME.tokens.err};")
            self.err_lbl.setText(f"导出失败：{exc}")
            return
        self.err_lbl.setVisible(True)
        self.err_lbl.setStyleSheet(f"color: {THEME.tokens.ok};")
        self.err_lbl.setText(f"已导出 {len(payload)} 条到 {Path(path).name}")

    def _save(self) -> None:
        entries, err = self._parse_editor_entries()
        if entries is None:
            self.err_lbl.setVisible(True)
            self.err_lbl.setStyleSheet(f"color: {THEME.tokens.err};")
            self.err_lbl.setText(err)
            return
        lyric_files.save_preferences(dictionary=entries)
        self.dictionary = entries
        self.accept()


class LyricsSearchDialog(QtWidgets.QDialog):
    """Lightweight open-source compliant online lyrics search dialog (LRCLIB MIT API)."""

    _done = QtCore.Signal(object, str)

    def __init__(self, initial_query: str = "", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.selected_lyrics: str = ""
        self.selected_title: str = ""
        self._hits: list[ls.LyricHit] = []
        self.setWindowTitle("在线搜词 · LRCLIB")
        self.resize(840, 560)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        top = GlassCard("在线搜词", hint="数据源：LRCLIB（MIT 开源，免登录），优先显示带时间轴的同步 LRC。", parent=self)
        row = QtWidgets.QHBoxLayout()
        self.q_edit = QtWidgets.QLineEdit(initial_query, top)
        self.q_edit.setPlaceholderText("输入歌名、歌手或关键词…")
        self.q_edit.returnPressed.connect(self.run_search)
        self.btn_go = PillButton("检索", variant="primary", parent=top)
        self.btn_go.clicked.connect(self.run_search)
        row.addWidget(self.q_edit, 1)
        row.addWidget(self.btn_go)
        top.body.addLayout(row)

        self.stat_lbl = QtWidgets.QLabel("", top)
        self.stat_lbl.setProperty("role", "muted")
        self.stat_lbl.setVisible(False)
        top.body.addWidget(self.stat_lbl)
        lay.addWidget(top)

        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, self)
        lay.addWidget(split, 1)

        self.tree = QtWidgets.QTreeWidget(split)
        self.tree.setHeaderLabels(["歌名", "歌手", "时长", "类型"])
        self.tree.setRootIsDecorated(False)
        self.tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.tree.itemSelectionChanged.connect(self._on_pick)
        split.addWidget(self.tree)

        prev_wrap = GlassCard("歌词预览", parent=split)
        self.preview = QtWidgets.QPlainTextEdit(prev_wrap)
        self.preview.setReadOnly(True)
        self.preview.setFont(QtGui.QFont("BIZ UDPGothic", 10))
        prev_wrap.body.addWidget(self.preview, 1)
        split.addWidget(prev_wrap)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 3)

        foot = QtWidgets.QHBoxLayout()
        foot.addStretch(1)
        b_cancel = PillButton("取消", variant="ghost", parent=self)
        b_cancel.clicked.connect(self.reject)
        self.btn_plain = PillButton("导入纯文本", variant="default", parent=self)
        self.btn_plain.setEnabled(False)
        self.btn_plain.clicked.connect(lambda: self._accept_mode(synced=False))
        self.btn_synced = PillButton("导入同步 LRC", variant="primary", parent=self)
        self.btn_synced.setEnabled(False)
        self.btn_synced.clicked.connect(lambda: self._accept_mode(synced=True))
        for b in (b_cancel, self.btn_plain, self.btn_synced):
            foot.addWidget(b)
        lay.addLayout(foot)

        self._done.connect(self._on_search_done)
        if initial_query.strip():
            QtCore.QTimer.singleShot(80, self.run_search)

    def run_search(self) -> None:
        q = self.q_edit.text().strip()
        if not q:
            return
        self.btn_go.setEnabled(False)
        self.stat_lbl.setVisible(True)
        self.stat_lbl.setText(f"正在检索：{q}…")

        def _work():
            try:
                hits = ls.search_lyrics(q, limit=25)
                self._done.emit(hits, "")
            except Exception as exc:
                self._done.emit(None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def _on_search_done(self, hits: Any, err: str) -> None:
        self.btn_go.setEnabled(True)
        if err:
            self.stat_lbl.setText("检索失败：" + err)
            return
        self._hits = hits or []
        self.tree.clear()
        for idx, h in enumerate(self._hits):
            tag = "同步 LRC" if h.has_synced else "纯文本"
            it = QtWidgets.QTreeWidgetItem([h.track_name, h.artist_name, h.duration_text, tag])
            it.setData(0, QtCore.Qt.ItemDataRole.UserRole, idx)
            if h.has_synced:
                it.setForeground(3, QtGui.QBrush(QtGui.QColor("#127A52")))
            self.tree.addTopLevelItem(it)
        self.stat_lbl.setText(f"共找到 {len(self._hits)} 条候选歌词（同步轴优先排序）。")
        if self._hits:
            self.tree.setCurrentItem(self.tree.topLevelItem(0))

    def _current_hit(self) -> ls.LyricHit | None:
        it = self.tree.currentItem()
        if it is None:
            return None
        idx = int(it.data(0, QtCore.Qt.ItemDataRole.UserRole))
        return self._hits[idx] if 0 <= idx < len(self._hits) else None

    def _on_pick(self) -> None:
        hit = self._current_hit()
        if hit is None:
            self.preview.clear()
            self.btn_synced.setEnabled(False)
            self.btn_plain.setEnabled(False)
            return
        self.preview.setPlainText(hit.synced_lyrics or hit.plain_lyrics)
        self.btn_synced.setEnabled(hit.has_synced)
        self.btn_plain.setEnabled(bool(hit.plain_lyrics or hit.synced_lyrics))

    def _accept_mode(self, synced: bool) -> None:
        hit = self._current_hit()
        if hit is None:
            return
        self.selected_lyrics = hit.synced_lyrics if (synced and hit.has_synced) else (hit.plain_lyrics or hit.synced_lyrics)
        self.selected_title = hit.track_name
        self.accept()
