"""Utatsumugi (歌紡ぎ) Line-Focused Syllable Ribbon Timing Workbench — distinct from RhythmicaLyrics and Lin-K/SUG."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import wave
import webbrowser

ROOT = Path(__file__).resolve().parent.parent
MAD_DIR = ROOT / "mad"
for _p in (str(ROOT), str(MAD_DIR), str(ROOT / "vendor"), str(ROOT / "audio_vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PySide6 import QtCore, QtGui, QtWidgets

import audio_tools
import auto_timing as at
import main_kana
import lyrics as lyrics_mod
import model_kit
import timing_bridge as tb
from qt_ui.audio_player import SliceAuditionPlayer
from qt_ui.theme import THEME, qcolor
from qt_ui.widgets import FrostedMenu, GlassCard, InfoHint, PathField, PillButton, StatusBadge, ToggleSwitch


_LineAuditionPlayer = SliceAuditionPlayer


class _SyllableRibbonCanvas(QtWidgets.QWidget):
    """Focused single-line waveform + draggable frosted syllable capsules (Utatsumugi original paradigm)."""

    token_selected = QtCore.Signal(int)
    selection_changed = QtCore.Signal(list)  # sorted list[int] of selected token indices
    edit_started = QtCore.Signal()  # emitted once when a drag edit begins (for undo snapshots)
    token_edge_moved = QtCore.Signal(int, str, float)  # token_idx, 'start'|'end', new_time_sec
    boundary_moved = QtCore.Signal(int, float)  # legacy divider index (0..N), new_time_sec
    capsule_shifted = QtCore.Signal(int, float, bool)  # token_idx, delta_sec, ripple
    group_shifted = QtCore.Signal(list, float, bool)  # list[int], delta_sec, ripple
    seek_requested = QtCore.Signal(float)
    seek_finished = QtCore.Signal(float)
    line_jump_requested = QtCore.Signal(int, int)  # neighbor line and token

    WAVE_TOP = 26
    WAVE_H = 82
    SCRUB_BOTTOM = WAVE_TOP + WAVE_H + 4  # Only ruler + waveform area (y <= SCRUB_BOTTOM) adjusts playhead time
    RIBBON_Y = 122
    RIBBON_H = 88

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.line: at.TimedLine | None = None
        self.all_lines: list[at.TimedLine] = []
        self.current_line_idx: int = -1
        self.waveform: dict[str, Any] | None = None
        self.view_start: float = 0.0
        self.view_end: float = 6.0
        self.playhead_sec: float = 0.0
        self._selected_idx: int = -1
        self.selected_indices: set[int] = set()
        self._drag_kind: str | None = None  # 'edge_start' | 'edge_end' | 'capsule' | 'capsule_group' | 'scrub' | 'marquee'
        self._drag_idx: int = -1
        self._drag_group_indices: list[int] = []
        self._drag_group_delta_acc: float = 0.0
        self._pending_collapse_idx: int | None = None
        self._drag_start_x: float = 0.0
        self._drag_orig_time: float = 0.0
        self._drag_modified: bool = False
        self._marquee_origin: QtCore.QPointF | None = None
        self._marquee_current: QtCore.QPointF | None = None
        self._marquee_base_selection: set[int] = set()
        self._marquee_ctrl: bool = False
        self._hover_time_tip: tuple[float, str] | None = None
        self.setMouseTracking(True)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.ClickFocus)
        self.setMinimumHeight(232)
        THEME.changed.connect(self._on_theme_changed)

    @property
    def selected_idx(self) -> int:
        return self._selected_idx

    @selected_idx.setter
    def selected_idx(self, value: int) -> None:
        idx = int(value)
        self._selected_idx = idx
        if idx >= 0:
            self.selected_indices = {idx}
        else:
            self.selected_indices = set()

    def get_selected_indices(self) -> list[int]:
        if self.line is None:
            return []
        n = len(self.line.tokens)
        return sorted(i for i in self.selected_indices if 0 <= i < n)

    def set_selection(self, indices: list[int] | set[int], primary: int | None = None, *, emit: bool = True) -> None:
        n = len(self.line.tokens) if self.line is not None else 0
        cleaned = {int(i) for i in indices if 0 <= int(i) < n}
        self.selected_indices = cleaned
        if primary is not None and 0 <= int(primary) < n and int(primary) in cleaned:
            self._selected_idx = int(primary)
        elif cleaned:
            self._selected_idx = min(cleaned)
        else:
            self._selected_idx = -1
        self.update()
        if emit:
            self.token_selected.emit(self._selected_idx)
            self.selection_changed.emit(sorted(cleaned))

    def select_all_tokens(self) -> None:
        if self.line is None or not self.line.tokens:
            return
        timed = [i for i, t in enumerate(self.line.tokens) if t.start is not None]
        targets = timed if timed else list(range(len(self.line.tokens)))
        self.set_selection(targets, primary=targets[0] if targets else -1, emit=True)

    def clear_multi_selection(self) -> None:
        if len(self.selected_indices) > 1 and self._selected_idx >= 0:
            self.set_selection({self._selected_idx}, primary=self._selected_idx, emit=True)
        elif self.selected_indices:
            self.set_selection(set(), primary=-1, emit=True)

    def _on_theme_changed(self, _tokens: Any = None) -> None:
        self.update()

    def set_document_lines(self, lines: list[at.TimedLine], current_idx: int = -1) -> None:
        """Supply full document lines so neighboring timed lines preview inside the visible viewport."""
        self.all_lines = list(lines or [])
        self.current_line_idx = int(current_idx)
        self.update()

    def set_line(self, line: at.TimedLine | None, selected_idx: int = 0, *, preserve_playhead: bool = False) -> None:
        self.line = line
        init_sel = selected_idx if (line and 0 <= selected_idx < len(line.tokens)) else (-1 if not line or not line.tokens else 0)
        self.selected_idx = init_sel
        self._marquee_origin = None
        self._marquee_current = None
        self._drag_kind = None
        if line is not None:
            s = line.start_sec
            e = line.end_sec
            if s is not None and e is not None and e > s:
                self.view_start = max(0.0, s - 1.2)
                self.view_end = max(self.view_start + 2.5, e + 1.2)
                if not preserve_playhead:
                    self.playhead_sec = s
            elif s is not None:
                self.view_start = max(0.0, s - 1.0)
                self.view_end = self.view_start + 6.0
                if not preserve_playhead:
                    self.playhead_sec = s
            elif not preserve_playhead:
                self.view_start = 0.0
                self.view_end = 6.0
                self.playhead_sec = 0.0
        self.update()

    def ensure_playhead_visible(self, sec: float) -> None:
        """Smoothly advance view window if playhead approaches or exits the visible range."""
        span = max(2.0, self.view_end - self.view_start)
        if sec < self.view_start or sec > self.view_end - min(0.35, span * 0.12):
            self.view_start = max(0.0, sec - min(0.8, span * 0.18))
            self.view_end = self.view_start + span

    def _sec_to_x(self, sec: float) -> float:
        span = max(0.2, self.view_end - self.view_start)
        return 14.0 + ((sec - self.view_start) / span) * max(1.0, self.width() - 28.0)

    def _x_to_sec(self, x: float) -> float:
        span = max(0.2, self.view_end - self.view_start)
        return max(0.0, self.view_start + ((x - 14.0) / max(1.0, self.width() - 28.0)) * span)

    def _line_token_visual_bounds(
        self, line: at.TimedLine | None, idx: int
    ) -> tuple[float, float, float, float] | None:
        """Return (raw_x0, raw_x1, start_t, end_t) for any timed token on `line`."""
        if line is None or not (0 <= idx < len(line.tokens)):
            return None
        tokens = line.tokens
        tok = tokens[idx]
        if tok.start is None:
            return None
        start_t = tok.start
        if tok.end is not None and tok.end > start_t:
            end_t = tok.end
        else:
            next_s = next((nt.start for nt in tokens[idx + 1 :] if nt.start is not None and nt.start > start_t), None)
            if next_s is not None:
                end_t = min(next_s, start_t + 0.35)
            else:
                end_t = start_t + 0.22
        raw_x0 = self._sec_to_x(start_t)
        raw_x1 = self._sec_to_x(end_t)
        return raw_x0, raw_x1, start_t, end_t

    def _token_visual_bounds(self, idx: int) -> tuple[float, float, float, float] | None:
        """Return (raw_x0, raw_x1, start_t, end_t) for a timed token — single source of truth for paint & hit-test."""
        return self._line_token_visual_bounds(self.line, idx)

    def _token_capsule_rect(self, idx: int) -> QtCore.QRectF | None:
        """Return visual QRectF of token capsule idx (works for both timed and untimed lines)."""
        if self.line is None or not (0 <= idx < len(self.line.tokens)):
            return None
        tokens = self.line.tokens
        if all(tok.start is None for tok in tokens):
            slot_w = (self.width() - 36.0) / max(1, len(tokens))
            x0 = 18.0 + idx * slot_w + 2.0
            x1 = 18.0 + (idx + 1) * slot_w - 2.0
            return QtCore.QRectF(x0, self.RIBBON_Y, max(12.0, x1 - x0), self.RIBBON_H)
        vb = self._token_visual_bounds(idx)
        if vb is None:
            return None
        raw_x0, raw_x1, _st, _et = vb
        raw_w = max(0.0, raw_x1 - raw_x0)
        pad = 1.2 if raw_w >= 16.0 else 0.5
        x0 = raw_x0 + pad
        x1 = raw_x1 - pad
        cw = max(12.0, x1 - x0)
        return QtCore.QRectF(x0, self.RIBBON_Y, cw, self.RIBBON_H)

    def _draw_token_text(self, p, rect, text):
        """Keep short words readable without widening their timing hit area."""
        box = rect.adjusted(1, 22, -1, -23)
        font = p.font()
        width = p.fontMetrics().horizontalAdvance(text)
        if width > box.width():
            font.setPixelSize(max(10, int(p.fontMetrics().height() * 0.75 * box.width() / width)))
            p.setFont(font)
            if p.fontMetrics().horizontalAdvance(text) > box.width():
                if 1 < len(text) <= 3 and not text.isspace():
                    text = "\n".join(text)
                elif len(text) > 3:
                    text = "…"
        p.drawText(box, QtCore.Qt.AlignmentFlag.AlignCenter, text)

    def _visible_neighbor_lines(self) -> list[tuple[int, at.TimedLine]]:
        """Return other timed lines overlapping the current visible [view_start, view_end] window."""
        out: list[tuple[int, at.TimedLine]] = []
        if not self.all_lines:
            return out
        v0 = self.view_start - 0.5
        v1 = self.view_end + 0.5
        for l_idx, ln in enumerate(self.all_lines):
            if ln is self.line or l_idx == self.current_line_idx:
                continue
            ls = ln.start_sec
            le = ln.end_sec
            if ls is None:
                continue
            if le is None or le <= ls:
                le = ls + 0.4
            if le >= v0 and ls <= v1:
                out.append((l_idx, ln))
        return out

    def _hit_test_neighbor(self, x: float, y: float) -> tuple[int, int] | None:
        if not (self.RIBBON_Y - 18 <= y <= self.RIBBON_Y + self.RIBBON_H + 6):
            return None
        fallback = None
        for l_idx, ln in self._visible_neighbor_lines():
            for t_idx in range(len(ln.tokens)):
                vb = self._line_token_visual_bounds(ln, t_idx)
                if vb is None:
                    continue
                bx0, bx1, _, _ = vb
                if bx0 <= x < bx1:
                    return l_idx, t_idx
                if fallback is None and bx0 <= x <= bx0 + 12.0:
                    fallback = (l_idx, t_idx)
        return fallback

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        t = THEME.tokens

        # Rounded dark frosted canvas
        p.setPen(QtGui.QPen(qcolor(t.border_glass), 1))
        p.setBrush(QtGui.QColor("#0E1A2C"))
        p.drawRoundedRect(QtCore.QRectF(0.5, 0.5, w - 1, h - 1), 13.0, 13.0)

        if self.line is None or not self.line.tokens:
            p.setPen(QtGui.QColor("#7895B8"))
            p.setFont(QtGui.QFont("Microsoft YaHei UI", 10))
            p.drawText(self.rect(), QtCore.Qt.AlignmentFlag.AlignCenter, "选择歌词行，或点击「自动初稿」开始")
            p.end()
            return

        # 1. Ruler ticks (0.5s grid)
        p.setFont(QtGui.QFont("Cascadia Mono", 8))
        tick = int(self.view_start * 2) / 2.0
        while tick <= self.view_end:
            x = self._sec_to_x(tick)
            if 14 <= x <= w - 14:
                p.setPen(QtGui.QPen(QtGui.QColor("#223854"), 1))
                p.drawLine(int(x), self.WAVE_TOP, int(x), h - 10)
                if abs(tick - round(tick)) < 0.01 or (self.view_end - self.view_start) < 5.0:
                    p.setPen(QtGui.QColor("#7E9EC4"))
                    p.drawText(int(x) + 3, 17, f"{tick:.1f}s")
            tick += 0.5

        # 2. Local vocal waveform band
        mid_y = self.WAVE_TOP + self.WAVE_H / 2
        p.setPen(QtGui.QPen(QtGui.QColor("#1E334F"), 1))
        p.drawLine(14, int(mid_y), w - 14, int(mid_y))

        if self.waveform and self.waveform.get("peaks"):
            peaks = self.waveform["peaks"]
            bps = max(1, int(self.waveform.get("bins_per_sec", 40)))
            b0 = max(0, int(self.view_start * bps))
            b1 = min(len(peaks) - 1, int(self.view_end * bps) + 1)
            max_amp = self.WAVE_H * 0.44
            p.setPen(QtGui.QPen(QtGui.QColor("#38BDF8"), 1.6))
            for b in range(b0, b1 + 1):
                x = self._sec_to_x(b / bps)
                amp = min(1.0, peaks[b] * 1.35) * max_amp
                if amp >= 0.8:
                    p.drawLine(QtCore.QPointF(x, mid_y - amp), QtCore.QPointF(x, mid_y + amp))
        else:
            p.setPen(QtGui.QColor("#526E91"))
            p.drawText(20, int(mid_y) + 4, "未绑定音频")

        # Subtle divider separating top ruler+waveform scrub zone from bottom syllable/marquee zone
        p.setPen(QtGui.QPen(QtGui.QColor("#203754"), 1))
        p.drawLine(14, self.SCRUB_BOTTOM, w - 14, self.SCRUB_BOTTOM)

        # 3. Frosted Syllable Capsules
        tokens = self.line.tokens
        n_tok = len(tokens)
        untimed = all(tok.start is None for tok in tokens)
        timed_indices = [i for i, tok in enumerate(tokens) if tok.start is not None] if not untimed else []
        next_timed_map: dict[int, int] = {
            timed_indices[k]: timed_indices[k + 1] for k in range(len(timed_indices) - 1)
        }

        # 2.5. Neighboring timed lines preview inside visible viewport (so next/prev lines appear before switch)
        if not untimed and self.all_lines:
            p.save()
            p.setClipRect(QtCore.QRectF(14.0, self.WAVE_TOP, max(1.0, w - 28.0), max(1.0, h - self.WAVE_TOP - 6)))
            for n_idx, n_line in self._visible_neighbor_lines():
                ls = n_line.start_sec
                if ls is not None:
                    lx = self._sec_to_x(ls)
                    p.setPen(QtGui.QPen(QtGui.QColor(96, 165, 250, 90), 1, QtCore.Qt.PenStyle.DashLine))
                    p.drawLine(int(lx), self.WAVE_TOP, int(lx), self.RIBBON_Y + self.RIBBON_H)
                    tag_text = f"#{n_idx + 1} {n_line.plain[:10]}" + ("…" if len(n_line.plain) > 10 else "")
                    p.setFont(QtGui.QFont("Microsoft YaHei UI", 8))
                    fm = p.fontMetrics()
                    tw = min(170.0, fm.horizontalAdvance(tag_text) + 12.0)
                    tag_x = max(16.0, min(w - tw - 16.0, lx + 3.0))
                    tag_rect = QtCore.QRectF(tag_x, self.RIBBON_Y - 19, tw, 16)
                    p.setPen(QtGui.QPen(QtGui.QColor(96, 165, 250, 110), 0.9))
                    p.setBrush(QtGui.QColor(20, 42, 72, 185))
                    p.drawRoundedRect(tag_rect, 5.0, 5.0)
                    p.setPen(QtGui.QColor(191, 219, 254, 210))
                    p.drawText(tag_rect.adjusted(4, 0, -4, 0), QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft, tag_text)
                for nt_idx, n_tok in enumerate(n_line.tokens):
                    vb = self._line_token_visual_bounds(n_line, nt_idx)
                    if vb is None:
                        continue
                    nx0, nx1, n_st, n_et = vb
                    if nx1 < 12.0 or nx0 > w - 12.0:
                        continue
                    nw = max(0.0, nx1 - nx0)
                    pad = 1.2 if nw >= 16.0 else 0.5
                    rx0 = nx0 + pad
                    rx1 = nx1 - pad
                    cw = max(12.0, rx1 - rx0)
                    rect = QtCore.QRectF(rx0, self.RIBBON_Y, cw, self.RIBBON_H)
                    is_n_active = n_st <= self.playhead_sec < n_et
                    g_fill = QtGui.QColor(37, 116, 234, 150) if is_n_active else QtGui.QColor(24, 46, 78, 120)
                    g_border = QtGui.QColor(147, 197, 253, 185) if is_n_active else QtGui.QColor(96, 165, 250, 105)
                    pen = QtGui.QPen(g_border, 1.3 if is_n_active else 1.0, QtCore.Qt.PenStyle.SolidLine if is_n_active else QtCore.Qt.PenStyle.DashLine)
                    p.setPen(pen)
                    p.setBrush(g_fill)
                    p.drawRoundedRect(rect, 9.0 if cw >= 20.0 else 6.0, 9.0 if cw >= 20.0 else 6.0)
                    p.save()
                    p.setClipRect(rect.adjusted(1 if cw < 20.0 else 2, 2, -1 if cw < 20.0 else -2, -2))
                    if n_tok.kana and n_tok.kana != n_tok.text:
                        p.setFont(QtGui.QFont("BIZ UDPGothic", 8))
                        p.setPen(QtGui.QColor(147, 197, 253, 150))
                        p.drawText(QtCore.QRectF(rx0, self.RIBBON_Y + 6, cw, 18), QtCore.Qt.AlignmentFlag.AlignCenter, n_tok.kana)
                    ch_pt = 13 if cw >= 22.0 else (10 if cw >= 16.0 else 8)
                    p.setFont(QtGui.QFont("BIZ UDPGothic", ch_pt, QtGui.QFont.Weight.DemiBold))
                    p.setPen(QtGui.QColor(226, 239, 255, 190))
                    self._draw_token_text(p, rect, n_tok.text)
                    p.setFont(QtGui.QFont("Cascadia Mono", 7.5))
                    p.setPen(QtGui.QColor(143, 180, 220, 145))
                    p.drawText(QtCore.QRectF(rx0, self.RIBBON_Y + 62, cw, 18), QtCore.Qt.AlignmentFlag.AlignCenter, f"{n_st:.2f}")
                    p.restore()
            p.restore()

        for idx, tok in enumerate(tokens):
            if untimed:
                # Even visual preview slots when line isn't timed yet
                slot_w = (w - 36.0) / max(1, n_tok)
                raw_x0 = 18.0 + idx * slot_w
                raw_x1 = 18.0 + (idx + 1) * slot_w
                x0 = raw_x0 + 2.0
                x1 = raw_x1 - 2.0
                start_t, end_t = 0.0, 0.0
            else:
                vb = self._token_visual_bounds(idx)
                if vb is None:
                    continue
                raw_x0, raw_x1, start_t, end_t = vb
                raw_w = max(0.0, raw_x1 - raw_x0)
                pad = 1.2 if raw_w >= 16.0 else 0.5
                x0 = raw_x0 + pad
                x1 = raw_x1 - pad
            cw = max(12.0, x1 - x0)
            rect = QtCore.QRectF(x0, self.RIBBON_Y, cw, self.RIBBON_H)

            is_primary = idx == self._selected_idx
            is_sel = idx in self.selected_indices
            is_active = (not untimed) and (start_t <= self.playhead_sec < end_t)
            low_conf = (not untimed) and (not tok.manual) and tok.confidence < 0.55

            if is_active and is_sel:
                fill = QtGui.QColor("#2574EA")
                border = QtGui.QColor("#BFDBFE")
            elif is_active:
                fill = QtGui.QColor("#2574EA")
                border = QtGui.QColor("#93C5FD")
            elif is_sel:
                fill = QtGui.QColor("#1F4B85" if is_primary else "#1C4376")
                border = QtGui.QColor("#93C5FD" if is_primary else "#60A5FA")
            elif low_conf:
                fill = QtGui.QColor("#4A3516")
                border = QtGui.QColor("#F59E0B")
            elif untimed:
                fill = QtGui.QColor("#182840")
                border = QtGui.QColor("#334E73")
            else:
                fill = QtGui.QColor("#163154")
                border = QtGui.QColor("#2B5282")

            p.setPen(QtGui.QPen(border, 2.2 if (is_primary or is_active) else (1.8 if is_sel else 1.1)))
            p.setBrush(fill)
            p.drawRoundedRect(rect, 9.0 if cw >= 20.0 else 6.0, 9.0 if cw >= 20.0 else 6.0)
            if is_sel and len(self.selected_indices) > 1:
                # Top accent indicator for multi-selected capsules
                bar_w = max(4.0, cw - 8.0)
                p.setPen(QtCore.Qt.PenStyle.NoPen)
                p.setBrush(QtGui.QColor("#93C5FD" if is_primary else "#60A5FA"))
                p.drawRoundedRect(QtCore.QRectF(x0 + (cw - bar_w) * 0.5, self.RIBBON_Y + 2.5, bar_w, 2.6), 1.3, 1.3)

            p.save()
            p.setClipRect(rect.adjusted(1 if cw < 20.0 else 2, 2, -1 if cw < 20.0 else -2, -2))
            # Top kana hint
            if tok.kana and tok.kana != tok.text:
                p.setFont(QtGui.QFont("BIZ UDPGothic", 8))
                p.setPen(QtGui.QColor("#93C5FD"))
                p.drawText(QtCore.QRectF(x0, self.RIBBON_Y + 6, cw, 18), QtCore.Qt.AlignmentFlag.AlignCenter, tok.kana)

            # Center character
            ch_pt = 14 if cw >= 22.0 else (11 if cw >= 16.0 else 9)
            p.setFont(QtGui.QFont("BIZ UDPGothic", ch_pt, QtGui.QFont.Weight.Bold))
            p.setPen(QtGui.QColor("#F4F9FF"))
            self._draw_token_text(p, rect, tok.text)

            # Bottom ms stamp
            p.setFont(QtGui.QFont("Cascadia Mono", 7.5))
            p.setPen(QtGui.QColor("#8FB4DC"))
            ts_lbl = f"{tok.start:.2f}" if tok.start is not None else "--"
            p.drawText(QtCore.QRectF(x0, self.RIBBON_Y + 62, cw, 18), QtCore.Qt.AlignmentFlag.AlignCenter, ts_lbl)
            p.restore()

            # Vertical guide & compact boundary pills connecting capsule start/end up to waveform
            if not untimed:
                p.setPen(QtGui.QPen(QtGui.QColor("#3B82F6" if is_sel else "#2A4A73"), 1, QtCore.Qt.PenStyle.DashLine))
                p.drawLine(int(raw_x0), self.WAVE_TOP, int(raw_x0), self.RIBBON_Y)
                if (raw_x1 - raw_x0) >= 14.0 or is_sel:
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    p.setBrush(QtGui.QColor("#93C5FD" if is_sel else "#4B7BB5"))
                    p.drawRoundedRect(QtCore.QRectF(raw_x0 - 1.8, self.RIBBON_Y + 30, 3.6, 28.0), 1.8, 1.8)

                # Draw right-edge pill handle on the last timed token or before any pause gap
                nxt_i = next_timed_map.get(idx)
                has_right_gap = nxt_i is None or ((tokens[nxt_i].start or 0.0) - end_t > 0.02)
                if has_right_gap:
                    p.setPen(QtCore.Qt.PenStyle.NoPen)
                    p.setBrush(QtGui.QColor("#93C5FD" if is_sel else "#60A5FA"))
                    p.drawRoundedRect(QtCore.QRectF(raw_x1 - 1.8, self.RIBBON_Y + 30, 3.6, 28.0), 1.8, 1.8)

        # 4. Playhead cursor
        px = self._sec_to_x(self.playhead_sec)
        if 12 <= px <= w - 12:
            p.setPen(QtGui.QPen(QtGui.QColor("#F43F5E"), 2))
            p.drawLine(int(px), 20, int(px), h - 8)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor("#F43F5E"))
            p.drawEllipse(QtCore.QPointF(px, 22), 4.5, 4.5)

        # 5. Explorer-style Marquee Selection Box
        if self._drag_kind == "marquee" and self._marquee_origin is not None and self._marquee_current is not None:
            mrect = QtCore.QRectF(self._marquee_origin, self._marquee_current).normalized()
            if mrect.width() >= 2.0 or mrect.height() >= 2.0:
                p.setPen(QtGui.QPen(QtGui.QColor("#60A5FA"), 1.3))
                p.setBrush(QtGui.QColor(59, 130, 246, 56))
                p.drawRoundedRect(mrect, 3.0, 3.0)

        # Live drag time tooltip
        if self._hover_time_tip is not None:
            tx, txt = self._hover_time_tip
            fm = QtGui.QFontMetricsF(QtGui.QFont("Cascadia Mono", 8, QtGui.QFont.Weight.Bold))
            tw = max(74.0, fm.horizontalAdvance(txt) + 16.0)
            box = QtCore.QRectF(max(14.0, min(w - tw - 14.0, tx - tw * 0.5)), self.RIBBON_Y - 24, tw, 20)
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor("#2574EA"))
            p.drawRoundedRect(box, 6, 6)
            p.setPen(QtGui.QColor("#FFFFFF"))
            p.setFont(QtGui.QFont("Cascadia Mono", 8, QtGui.QFont.Weight.Bold))
            p.drawText(box, QtCore.Qt.AlignmentFlag.AlignCenter, txt)

        p.end()

    def _hit_test(self, x: float, y: float) -> tuple[str | None, int | tuple[int, int]]:
        # Strictly restrict playhead scrubbing / time seeking to the upper ruler & waveform zone
        if y <= self.SCRUB_BOTTOM:
            return ("scrub", -1) if (self.line is not None and self.line.tokens) else (None, -1)
        if self.line is None or not self.line.tokens:
            return None, -1
        tokens = self.line.tokens
        if not (self.RIBBON_Y - 6 <= y <= self.RIBBON_Y + self.RIBBON_H + 6):
            return "blank", -1
        if all(t.start is None for t in tokens):
            if 18.0 <= x <= self.width() - 18.0:
                slot_w = (self.width() - 36.0) / max(1, len(tokens))
                idx = max(0, min(len(tokens) - 1, int((x - 18.0) / max(1.0, slot_w))))
                return "capsule_untimed", idx
            return "blank", -1

        boxes: list[tuple[int, float, float]] = []
        for i in range(len(tokens)):
            vb = self._token_visual_bounds(i)
            if vb is not None:
                raw_x0, raw_x1, _st, _et = vb
                boxes.append((i, raw_x0, max(raw_x0 + 2.0, raw_x1)))

        # 1. Exact interior hit-test with adaptive edge handle margins so narrow syllables (e.g. け/て)
        #    always preserve >= 56% middle body for selection & capsule dragging.
        for i, bx0, bx1 in boxes:
            if bx0 <= x <= bx1:
                cap_w = bx1 - bx0
                if cap_w < 10.0:
                    if i == self._selected_idx and x >= bx1 - 2.2:
                        return "edge_end", i
                    if i == self._selected_idx and x <= bx0 + 2.2:
                        return "edge_start", i
                    return "capsule", i
                edge_m = min(6.0, max(2.2, cap_w * 0.22))
                if x <= bx0 + edge_m:
                    return "edge_start", i
                if x >= bx1 - edge_m:
                    return "edge_end", i
                return "capsule", i

        # 2. Outer edge handle zone (within 7px outside a capsule edge into a gap or past line end)
        best: tuple[float, str, int] | None = None
        for i, bx0, bx1 in boxes:
            if bx0 - 7.0 <= x < bx0:
                d = bx0 - x
                if best is None or d < best[0]:
                    best = (d, "edge_start", i)
            elif bx1 < x <= bx1 + 7.0:
                d = x - bx1
                if best is None or d < best[0]:
                    best = (d, "edge_end", i)
        if best is not None:
            return best[1], best[2]

        # 3. Minimum-width visual box fallback for ultra-short capsules
        for i, bx0, bx1 in boxes:
            if bx0 <= x <= max(bx1, bx0 + 12.0):
                return "capsule", i
        # 4. Neighboring preview line click-to-jump (only when no current-line capsule/edge matched)
        neighbor = self._hit_test_neighbor(x, y)
        if neighbor is not None:
            return "neighbor_line", neighbor
        return "blank", -1

    def _update_marquee_selection(self, cur_pos: QtCore.QPointF) -> None:
        self._marquee_current = cur_pos
        if self._marquee_origin is None or self.line is None:
            return
        mrect = QtCore.QRectF(self._marquee_origin, cur_pos).normalized()
        if mrect.width() < 3.0 and mrect.height() < 3.0:
            self.update()
            return
        hit: set[int] = set()
        for idx in range(len(self.line.tokens)):
            crect = self._token_capsule_rect(idx)
            if crect is not None and mrect.intersects(crect):
                hit.add(idx)
        new_sel = (self._marquee_base_selection ^ hit) if self._marquee_ctrl else hit
        if new_sel != self.selected_indices:
            prim = min(new_sel) if new_sel else -1
            self.set_selection(new_sel, primary=prim, emit=True)
        else:
            self.update()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        pos = event.position()
        if self._drag_kind in ("edge_start", "edge_end"):
            sec = round(self._x_to_sec(pos.x()), 3)
            if not self._drag_modified:
                self._drag_modified = True
                self.edit_started.emit()
            self._hover_time_tip = (pos.x(), f"{sec:.2f}s")
            edge_name = "start" if self._drag_kind == "edge_start" else "end"
            self.token_edge_moved.emit(self._drag_idx, edge_name, sec)
            self.update()
            return
        if self._drag_kind == "capsule_group":
            delta = round(self._x_to_sec(pos.x()) - self._x_to_sec(self._drag_start_x), 3)
            if abs(delta) >= 0.005:
                self._pending_collapse_idx = None
                if not self._drag_modified:
                    self._drag_modified = True
                    self.edit_started.emit()
                ripple = bool(event.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier)
                self._drag_start_x = pos.x()
                self._drag_group_delta_acc = round(self._drag_group_delta_acc + delta, 3)
                self._hover_time_tip = (pos.x(), f"{len(self._drag_group_indices)} 音节 {self._drag_group_delta_acc:+.2f}s")
                self.group_shifted.emit(list(self._drag_group_indices), delta, ripple)
            return
        if self._drag_kind == "capsule":
            delta = round(self._x_to_sec(pos.x()) - self._x_to_sec(self._drag_start_x), 3)
            if abs(delta) >= 0.005:
                if not self._drag_modified:
                    self._drag_modified = True
                    self.edit_started.emit()
                ripple = bool(event.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier)
                self._drag_start_x = pos.x()
                self.capsule_shifted.emit(self._drag_idx, delta, ripple)
            return
        if self._drag_kind == "marquee":
            self._update_marquee_selection(pos)
            return
        if self._drag_kind == "scrub":
            sec = round(self._x_to_sec(pos.x()), 3)
            self.playhead_sec = sec
            self.seek_requested.emit(sec)
            self.update()
            return

        kind, hit = self._hit_test(pos.x(), pos.y())
        label = ""
        if kind == "neighbor_line":
            line_idx, token_idx = hit
            label = self.all_lines[line_idx].tokens[token_idx].text
        elif self.line and kind in ("edge_start", "edge_end", "capsule", "capsule_untimed"):
            label = self.line.tokens[hit].text
        if label != self.toolTip():
            self.setToolTip(label)
        if kind in ("edge_start", "edge_end"):
            self.setCursor(QtCore.Qt.CursorShape.SizeHorCursor)
        elif kind in ("capsule", "capsule_untimed"):
            self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)
        elif kind in ("neighbor_line", "scrub"):
            self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        else:
            self.setCursor(QtCore.Qt.CursorShape.ArrowCursor)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() != QtCore.Qt.MouseButton.LeftButton:
            return
        self.setFocus(QtCore.Qt.FocusReason.MouseFocusReason)
        self._drag_modified = False
        self._pending_collapse_idx = None
        pos = event.position()
        mods = event.modifiers()
        kind, idx = self._hit_test(pos.x(), pos.y())
        if kind in ("edge_start", "edge_end"):
            self._drag_kind = kind
            self._drag_idx = idx
            if self.line and 0 <= idx < len(self.line.tokens):
                self.set_selection({idx}, primary=idx, emit=True)
        elif kind in ("capsule", "capsule_untimed"):
            if mods & QtCore.Qt.KeyboardModifier.ControlModifier:
                nxt = set(self.selected_indices)
                if idx in nxt:
                    nxt.discard(idx)
                    prim = min(nxt) if nxt else -1
                else:
                    nxt.add(idx)
                    prim = idx
                self.set_selection(nxt, primary=prim, emit=True)
                return
            if (mods & QtCore.Qt.KeyboardModifier.ShiftModifier) and self._selected_idx >= 0 and self.line:
                lo, hi = sorted((self._selected_idx, idx))
                rng = {k for k in range(lo, hi + 1) if self.line.tokens[k].start is not None or kind == "capsule_untimed"}
                if not rng:
                    rng = {idx}
                self.set_selection(rng, primary=self._selected_idx, emit=True)
                return
            if idx in self.selected_indices and len(self.selected_indices) > 1 and kind == "capsule":
                self._drag_kind = "capsule_group"
                self._drag_idx = idx
                self._drag_group_indices = self.get_selected_indices()
                self._drag_group_delta_acc = 0.0
                self._drag_start_x = pos.x()
                self._pending_collapse_idx = idx
                self.setCursor(QtCore.Qt.CursorShape.ClosedHandCursor)
                return
            self.set_selection({idx}, primary=idx, emit=True)
            if kind == "capsule":
                self._drag_kind = "capsule"
                self._drag_idx = idx
                self._drag_start_x = pos.x()
                self.setCursor(QtCore.Qt.CursorShape.ClosedHandCursor)
        elif kind == "neighbor_line":
            self.line_jump_requested.emit(*idx)
        elif kind == "scrub":
            self._drag_kind = "scrub"
            sec = round(self._x_to_sec(pos.x()), 3)
            self.playhead_sec = sec
            self.seek_requested.emit(sec)
            self.update()
        elif kind == "blank":
            self._drag_kind = "marquee"
            self._marquee_origin = pos
            self._marquee_current = pos
            self._marquee_ctrl = bool(mods & QtCore.Qt.KeyboardModifier.ControlModifier)
            self._marquee_base_selection = set(self.selected_indices)
            self.update()

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        was_scrub = self._drag_kind == "scrub"
        was_marquee = self._drag_kind == "marquee"
        was_group = self._drag_kind == "capsule_group"
        collapse_idx = self._pending_collapse_idx
        drag_mod = self._drag_modified
        m_origin = self._marquee_origin
        m_cur = self._marquee_current
        m_ctrl = self._marquee_ctrl

        self._drag_kind = None
        self._drag_modified = False
        self._pending_collapse_idx = None
        self._drag_group_indices = []
        self._drag_group_delta_acc = 0.0
        self._marquee_origin = None
        self._marquee_current = None
        self._hover_time_tip = None
        self.setCursor(QtCore.Qt.CursorShape.ArrowCursor)

        if was_group and collapse_idx is not None and not drag_mod:
            self.set_selection({collapse_idx}, primary=collapse_idx, emit=True)
        elif was_marquee and m_origin is not None and m_cur is not None:
            dist = abs(m_cur.x() - m_origin.x()) + abs(m_cur.y() - m_origin.y())
            if dist < 4.0 and not m_ctrl:
                self.set_selection(set(), primary=-1, emit=True)
            else:
                self.update()
        else:
            self.update()

        if was_scrub:
            self.seek_finished.emit(self.playhead_sec)
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QtGui.QWheelEvent) -> None:
        """Premiere Pro defaults: Alt+Wheel zooms timeline around cursor; Wheel pans timeline backward/forward."""
        if self.line is None:
            return
        ad = event.angleDelta()
        # Windows Qt swaps vertical wheel delta into x() when Alt is held; handle both cleanly.
        delta = ad.y() if ad.y() != 0 else ad.x()
        if delta == 0:
            return

        span = max(0.4, self.view_end - self.view_start)
        max_dur = float((self.waveform or {}).get("duration_sec") or 0.0)

        if event.modifiers() & QtCore.Qt.KeyboardModifier.AltModifier:
            px = event.position().x()
            frac = max(0.0, min(1.0, (px - 14.0) / max(1.0, self.width() - 28.0)))
            anchor_sec = self.view_start + frac * span
            steps = max(1.0, abs(delta) / 120.0)
            factor = (0.85 ** steps) if delta > 0 else (1.18 ** steps)
            new_span = max(1.0, min(36.0, span * factor))
            new_start = max(0.0, anchor_sec - frac * new_span)
            self.view_start = new_start
            self.view_end = new_start + new_span
        else:
            steps = abs(delta) / 120.0
            shift_mag = max(0.08, span * 0.16 * steps)
            # PR convention: wheel up (delta > 0) pans earlier/left; wheel down (delta < 0) pans later/right.
            shift = -shift_mag if delta > 0 else shift_mag
            new_start = max(0.0, self.view_start + shift)
            if max_dur > 0.0:
                new_start = min(new_start, max(0.0, max_dur + 4.0 - span))
            self.view_start = new_start
            self.view_end = new_start + span

        self.update()
        event.accept()


class SyllableRibbonWorkbench(QtWidgets.QWidget):
    """Complete in-app character timing workbench: CTC Auto-Align + Line-Focused Syllable Ribbon manual fine-tuning."""

    _bg_progress = QtCore.Signal(int, str)
    _bg_done = QtCore.Signal(str, object, str)

    def __init__(self, context: Any, shell: Any, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = context
        self.shell = shell
        self.doc = at.TimedDocument()
        self._undo: list[at.TimedDocument] = []
        self._redo: list[at.TimedDocument] = []
        self.current_line_idx: int = -1
        self.audio_path: str = ""
        self.lyrics_path: str = ""
        self._lyrics_mtime_ns: int = 0
        self.waveform: dict[str, Any] | None = None

        self._player = _LineAuditionPlayer()
        self._play_timer = QtCore.QTimer(self)
        self._play_timer.setInterval(30)
        self._play_timer.timeout.connect(self._on_play_tick)
        self._play_mode: str = "single"  # 'single' | 'continuous' | 'auto_next'
        self._play_stop_sec: float | None = None
        # During audition, editing another line is separate from the line being heard.
        self._playback_edit_anchor: int | None = None
        self._resume_after_scrub: bool = False
        self._align_running: bool = False
        self._align_cancel = threading.Event()

        self._bg_progress.connect(self._on_bg_progress)
        self._bg_done.connect(self._on_bg_done)

        self._build_ui()
        self._setup_shortcuts()
        if self.ctx is not None and hasattr(self.ctx, "subscribe"):
            self.ctx.subscribe("context.changed", self._on_ctx_changed)
        self._sync_from_context()

    def _on_ctx_changed(self, _payload: Any = None) -> None:
        QtCore.QTimer.singleShot(0, self, self._sync_from_context)

    def _toast(self, title: str, msg: str = "", tone: str = "info", detail: str = "") -> None:
        if self.shell is not None and hasattr(self.shell, "toast"):
            self.shell.toast(title, msg, tone=tone, detail=detail)

    def _build_ui(self) -> None:
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(18, 12, 18, 14)
        lay.setSpacing(10)

        # Top Frosted Action Bar
        top_card = GlassCard(parent=self)
        top_card.layout().setContentsMargins(14, 9, 14, 9)
        r = QtWidgets.QHBoxLayout()
        r.setSpacing(6)

        self.btn_ai = PillButton("自动打轴", variant="primary", parent=top_card)
        self.btn_ai.setToolTip("本地自动逐字/逐词强制对齐（支持日 / 中 / 英 / 韩，自动识别语种）")
        self.btn_ai.clicked.connect(self.run_ctc_auto_align)
        self.btn_cancel_ai = PillButton("取消打轴", variant="ghost", parent=top_card)
        self.btn_cancel_ai.setToolTip("停止正在运行的自动逐字打轴")
        self.btn_cancel_ai.setVisible(False)
        self.btn_cancel_ai.clicked.connect(self.cancel_auto_align)
        self.lang_combo = QtWidgets.QComboBox(top_card)
        self.lang_combo.setMinimumWidth(72)
        self.lang_combo.setToolTip("对齐语种：自动识别或手动指定日 / 中 / 英 / 韩（韩语支持汉谚混写与汉字上方谚文标注）")
        for code, lbl in (("auto", "自动"), ("ja", "日语"), ("zh", "中文"), ("en", "英语"), ("ko", "韩语")):
            self.lang_combo.addItem(lbl, code)
        saved_lang = self.ctx.get_extra("lyrics_lang", "auto") if self.ctx is not None else "auto"
        li = self.lang_combo.findData(saved_lang)
        if li >= 0:
            self.lang_combo.setCurrentIndex(li)
        self.lang_combo.currentIndexChanged.connect(self._on_lang_changed)
        self.en_unit: str = "word"
        b_lrc = PillButton("载入歌词…", variant="soft", parent=top_card)
        b_lrc.clicked.connect(self.browse_lyrics)
        b_aud = PillButton("选择音频…", variant="default", parent=top_card)
        b_aud.clicked.connect(self.browse_audio)
        b_save = PillButton("保存 LRC", variant="soft", parent=top_card)
        b_save.clicked.connect(self.save_timed_lrc)
        self.btn_external = PillButton("外部打轴 ▾", variant="soft", parent=top_card)
        self.btn_external.setToolTip("启动或导入 StrangeUtaGame (SUG) / Lin-K / RhythmicaLyrics")
        self.btn_external.clicked.connect(self._show_external_menu)
        self.btn_tools = PillButton("工具 ▾", variant="default", parent=top_card)
        self.btn_tools.clicked.connect(self._show_tools_menu)

        for b in (self.btn_ai, self.btn_cancel_ai, self.lang_combo, b_lrc, b_aud, b_save, self.btn_external, self.btn_tools):
            r.addWidget(b)
        r.addWidget(
            InfoHint(
                "上方标尺/波形区点拖调播放时间 · 下方空白处拖框多选音节 · Alt+滚轮缩放 · 滚轮平移 · 拖边界改时间 · Shift+拖动顺移 · Space 播放 · Enter 打标",
                parent=top_card,
            )
        )
        r.addStretch(1)
        self.stats_badge = StatusBadge("待载入歌词", "muted", top_card)
        r.addWidget(self.stats_badge)
        top_card.body.addLayout(r)

        self.prog_bar = QtWidgets.QProgressBar(top_card)
        self.prog_bar.setRange(0, 100)
        self.prog_bar.setVisible(False)
        self.status_lbl = QtWidgets.QLabel("", top_card)
        self.status_lbl.setProperty("role", "subtitle")
        self.status_lbl.setVisible(False)
        top_card.body.addWidget(self.prog_bar)
        top_card.body.addWidget(self.status_lbl)
        lay.addWidget(top_card)

        # Center Split: Left Line Selector | Right Focused Syllable Ribbon
        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, self)
        lay.addWidget(split, 1)

        # Left Line List
        left_card = GlassCard("歌词行", hint="点选任意行进入精修", parent=split)
        left_card.setMinimumWidth(275)
        self.line_tree = QtWidgets.QTreeWidget(left_card)
        self.line_tree.setHeaderLabels(["#", "起时", "状态", "歌词"])
        self.line_tree.setRootIsDecorated(False)
        self.line_tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.line_tree.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.line_tree.header().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.line_tree.header().setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.line_tree.itemSelectionChanged.connect(self._on_line_pick)
        left_card.body.addWidget(self.line_tree, 1)
        split.addWidget(left_card)

        # Right Focused Ribbon Workspace
        right_card = GlassCard(
            "音节时间轴",
            hint="上方时间标尺与波形区点击/拖动调播放时间；下方空白处拖动可框选多音节（支持 Ctrl/Shift 多选、Ctrl+A 全选、整体拖动与微调）；Alt+滚轮缩放，滚轮平移；Space 播放，Enter 打标",
            parent=split,
        )

        lh = QtWidgets.QHBoxLayout()
        self.line_title_lbl = QtWidgets.QLabel("未选中歌词行", right_card)
        self.line_title_lbl.setStyleSheet("font-weight: 600;")
        self.line_title_lbl.setWordWrap(True)
        b_prev = PillButton("◀ 上一句", variant="ghost", parent=right_card)
        b_prev.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        b_prev.clicked.connect(lambda: self._step_line(-1))
        b_next = PillButton("下一句 ▶", variant="ghost", parent=right_card)
        b_next.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        b_next.clicked.connect(lambda: self._step_line(1))
        lh.addWidget(self.line_title_lbl, 1)
        lh.addWidget(b_prev)
        lh.addWidget(b_next)
        right_card.body.addLayout(lh)

        self.ribbon = _SyllableRibbonCanvas(right_card)
        self.ribbon.token_selected.connect(self._on_token_selected)
        self.ribbon.selection_changed.connect(self._on_selection_changed)
        self.ribbon.edit_started.connect(self._snapshot)
        self.ribbon.token_edge_moved.connect(self._on_token_edge_moved)
        self.ribbon.boundary_moved.connect(self._on_boundary_moved)
        self.ribbon.capsule_shifted.connect(self._on_capsule_shifted)
        self.ribbon.group_shifted.connect(self._on_group_shifted)
        self.ribbon.seek_requested.connect(self._on_seek)
        self.ribbon.seek_finished.connect(self._on_seek_finished)
        self.ribbon.line_jump_requested.connect(self._on_neighbor_line_clicked)
        right_card.body.addWidget(self.ribbon, 1)

        # Audition & Tap-Stamp Row
        aud_row = QtWidgets.QHBoxLayout()
        aud_row.setSpacing(8)
        self.play_btn = PillButton("▶ 试听 (Space)", variant="primary", parent=right_card)
        self.play_btn.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.play_btn.clicked.connect(self.toggle_play_line)
        self.btn_stamp = PillButton("打标 (Enter)", variant="soft", parent=right_card)
        self.btn_stamp.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_stamp.clicked.connect(self.stamp_current_token)
        self.speed_combo = QtWidgets.QComboBox(right_card)
        self.speed_combo.setAccessibleName("试听倍速")
        self.speed_combo.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.speed_combo.setToolTip("试听倍速（保留音高，支持 0.5× / 0.75× / 1.0× / 1.25×）")
        for sp_val in (0.5, 0.75, 1.0, 1.25):
            self.speed_combo.addItem(f"{sp_val:g}×", sp_val)
        self.speed_combo.setCurrentIndex(2)  # 1.0x
        self.speed_combo.currentIndexChanged.connect(self._on_speed_combo_changed)
        self.vol_lbl = QtWidgets.QLabel("🔊 100%", right_card)
        self.vol_lbl.setProperty("role", "muted")
        self.vol_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal, right_card)
        self.vol_slider.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(100)
        self.vol_slider.setFixedWidth(74)
        self.vol_slider.setToolTip("调节打轴试听音量")
        self.vol_slider.valueChanged.connect(self._on_volume_changed)
        aud_row.addWidget(self.play_btn)
        aud_row.addWidget(self.btn_stamp)
        aud_row.addWidget(QtWidgets.QLabel("倍速", right_card))
        aud_row.addWidget(self.speed_combo)
        aud_row.addWidget(self.vol_lbl)
        aud_row.addWidget(self.vol_slider)
        aud_row.addStretch(1)
        b_even = PillButton("摩尔均分", variant="default", parent=right_card)
        b_even.setToolTip("按日语摩尔数均分本行各音节时长")
        b_even.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        b_even.clicked.connect(self.even_distribute_current)
        b_snap = PillButton("吸附起音", variant="soft", parent=right_card)
        b_snap.setToolTip("将当前行音节入点吸附至附近波形起音")
        b_snap.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        b_snap.clicked.connect(self.snap_current_line)
        aud_row.addWidget(b_even)
        aud_row.addWidget(b_snap)
        right_card.body.addLayout(aud_row)

        # Mutually Exclusive Playback Flow Mode Row
        mode_row = QtWidgets.QHBoxLayout()
        mode_row.setSpacing(14)
        self.sw_continuous = ToggleSwitch(
            False,
            "播放不暂停",
            hint="整曲连续播放不中断（保留间奏/伴奏），播放头经过各句时自动跟随切换歌词行；与「自动播放下一句」互斥。",
            parent=right_card,
        )
        self.sw_auto_next = ToggleSwitch(
            False,
            "自动播放下一句",
            hint="本句播完立即跳至下一句继续播放（自动跳过伴奏/间奏）；与「播放不暂停」互斥。",
            parent=right_card,
        )
        self.sw_continuous.toggled.connect(self._on_continuous_toggled)
        self.sw_auto_next.toggled.connect(self._on_auto_next_toggled)
        mode_row.addWidget(self.sw_continuous)
        mode_row.addWidget(self.sw_auto_next)
        mode_row.addStretch(1)
        right_card.body.addLayout(mode_row)

        # Focused Token Micro-Nudge Bar
        tok_row = QtWidgets.QHBoxLayout()
        tok_row.setSpacing(6)
        self.tok_info_lbl = QtWidgets.QLabel("未选中音节", right_card)
        self.tok_info_lbl.setProperty("role", "subtitle")
        tok_row.addWidget(self.tok_info_lbl, 0)
        tok_row.addWidget(
            InfoHint(
                "单选时可 ±20ms 精调入出点；从下方空白处拖动框选（或 Ctrl/Shift 多选）后可整体拖动、±20ms 整体平移、范围均分或吸附起音。",
                parent=right_card,
            ),
            0,
        )
        tok_row.addStretch(1)
        self._nudge_btns: list[PillButton] = []
        for lbl, edge, d in (("入点 -20ms", "start", -0.02), ("入点 +20ms", "start", 0.02), ("出点 -20ms", "end", -0.02), ("出点 +20ms", "end", 0.02)):
            b = PillButton(lbl, variant="ghost", parent=right_card)
            b.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
            b.clicked.connect(lambda _c=False, e=edge, dt=d: self.nudge_selected_token(e, dt))
            tok_row.addWidget(b)
            self._nudge_btns.append(b)
        right_card.body.addLayout(tok_row)

        split.addWidget(right_card)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 5)
        split.setSizes([310, 780])

    def _setup_shortcuts(self) -> None:
        self._shortcuts: list[QtGui.QShortcut] = []

        def _bind(seq: str, fn: Callable[[], None]) -> None:
            sc = QtGui.QShortcut(QtGui.QKeySequence(seq), self)
            sc.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(fn)
            self._shortcuts.append(sc)

        _bind("Space", self.toggle_play_line)
        _bind("Return", self.stamp_current_token)
        _bind("Ctrl+Z", self.undo)
        _bind("Ctrl+Shift+Z", self.redo)
        _bind("Ctrl+Y", self.redo)
        _bind("Ctrl+S", self.save_timed_lrc)
        _bind("Ctrl+A", self.ribbon.select_all_tokens)
        _bind("Escape", self.ribbon.clear_multi_selection)
        _bind("Left", lambda: self._keyboard_nudge(-0.02))
        _bind("Right", lambda: self._keyboard_nudge(0.02))
        _bind("Shift+Left", lambda: self._keyboard_nudge(-0.05))
        _bind("Shift+Right", lambda: self._keyboard_nudge(0.05))

    def current_lang(self) -> str:
        return str(self.lang_combo.currentData() or "auto")

    def _on_lang_changed(self, _idx: int = 0) -> None:
        code = self.current_lang()
        if self.ctx is not None and self.ctx.get_extra("lyrics_lang", "auto") != code:
            self.ctx.set_extra("lyrics_lang", code)
        if self.lyrics_path and Path(self.lyrics_path).is_file() and not self._undo:
            self.load_lyrics(self.lyrics_path, silent=True)

    # ------------------------------------------------------------------ Context & File IO
    def _sync_from_context(self) -> None:
        if self.ctx is None:
            return
        saved_lang = self.ctx.get_extra("lyrics_lang", "auto")
        if saved_lang != self.current_lang():
            li = self.lang_combo.findData(saved_lang)
            if li >= 0:
                with QtCore.QSignalBlocker(self.lang_combo):
                    self.lang_combo.setCurrentIndex(li)
        cand_aud = self.ctx.vocals_audio or self.ctx.primary_audio()
        if cand_aud and Path(cand_aud).is_file() and cand_aud != self.audio_path:
            self.load_audio(cand_aud, silent=True)
        cand_lrc = self.ctx.active_lyrics()
        if cand_lrc and Path(cand_lrc).is_file():
            mtime = Path(cand_lrc).stat().st_mtime_ns
            if cand_lrc != self.lyrics_path or (mtime != self._lyrics_mtime_ns and not self._undo):
                self.load_lyrics(cand_lrc, silent=True)

    def refresh(self) -> None:
        self._sync_from_context()

    def browse_lyrics(self) -> None:
        import workflow_state as _ws

        init = str(_ws.default_save_dir("lyrics", self.ctx)) if self.ctx else str(ROOT)
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "选择歌词或 LRC", init, "歌词 (*.lrc *.txt);;所有文件 (*.*)")
        if path:
            self.load_lyrics(path, silent=False)

    def load_lyrics(self, path: str | Path, silent: bool = False) -> None:
        p = Path(path).resolve(strict=True)
        raw, _ = lyrics_mod.read_draft(p)
        self.lyrics_path = str(p)
        try:
            self._lyrics_mtime_ns = p.stat().st_mtime_ns
        except OSError:
            self._lyrics_mtime_ns = 0
        self.doc = at.parse_lrc_document(raw, lang=self.current_lang(), en_unit=self.en_unit)
        self._undo.clear()
        self._redo.clear()
        self._refresh_line_list()
        if self.doc.lines:
            self.select_line(0)
        if not silent and self.ctx is not None and hasattr(self.ctx, "bind_lyrics"):
            self.ctx.bind_lyrics(p)
        if not silent:
            self._toast("已载入歌词到打轴台", f"{p.name}（共 {len(self.doc.lines)} 句，已同步至各步骤）", tone="ok")

    def browse_audio(self) -> None:
        init = str(self.ctx.working_dir()) if self.ctx else str(ROOT)
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "选择人声（推荐 vocals.wav）或原唱", init, "音频 (*.wav *.flac *.mp3 *.m4a *.ogg);;所有文件 (*.*)")
        if path:
            self.load_audio(path, silent=False)

    def load_audio(self, path: str | Path, silent: bool = False) -> None:
        p = Path(path).resolve(strict=True)
        self.stop_play()
        self.audio_path = str(p)
        self.waveform = self.ribbon.waveform = None
        self.ribbon.update()
        if not silent and self.ctx is not None and hasattr(self.ctx, "bind_audio"):
            self.ctx.bind_audio(p)
        if not silent:
            self._toast("正在加载本曲波形…", p.name, tone="info")

        def _work():
            try:
                wf = audio_tools.extract_waveform_peaks(p, bins_per_sec=50)
                if self.audio_path != str(p):
                    return
                try:
                    self._player.preload(p)
                except Exception:
                    pass
                try:
                    self._bg_done.emit("waveform", wf, "")
                except RuntimeError:
                    pass
            except Exception as exc:
                try:
                    self._bg_done.emit("waveform", {"path": str(p)}, str(exc))
                except RuntimeError:
                    pass

        self._player.load_async(_work)

    def save_timed_lrc(self) -> Path | None:
        if not self.doc.lines:
            self._toast("没有可保存的歌词", "", tone="warn")
            return None
        import workflow_state as _ws

        if self.lyrics_path:
            base = Path(self.lyrics_path)
            pref_dir = _ws.load_app_settings().get("default_lyrics_dir")
            save_parent = Path(pref_dir) if pref_dir and Path(pref_dir).is_dir() else base.parent
            default_name = save_parent / (base.stem + " - 逐字轴.lrc")
        else:
            save_parent = _ws.default_save_dir("lyrics", self.ctx) if self.ctx else ROOT
            default_name = save_parent / "timed - 逐字轴.lrc"
        target, _ = QtWidgets.QFileDialog.getSaveFileName(self, "保存逐字打轴 LRC", str(default_name), "LRC 歌词 (*.lrc)")
        if not target:
            return None
        # Keep this workbench's timing edits, even if the script changed after loading the LRC.
        source = self.lyrics_path
        mode = self.ctx.preview_script(source) if self.ctx and hasattr(self.ctx, "preview_script") else None
        content = at.render_lrc_document(self.doc)
        if mode is not None:
            content = main_kana.set_mode(content, mode)
        out = Path(target).resolve()
        out.write_text(content, encoding="utf-8")
        if mode is not None:
            for doc in [self.doc, *self._undo, *self._redo]:
                doc.trailing_rules = [rule for rule in doc.trailing_rules if not main_kana.mode_of(rule)]
                if mode:
                    doc.trailing_rules.append(main_kana.PREFIX + mode)
        self.lyrics_path = str(out)
        try:
            self._lyrics_mtime_ns = out.stat().st_mtime_ns
        except OSError:
            self._lyrics_mtime_ns = 0
        if self.ctx is not None:
            if hasattr(self.ctx, "bind_lyrics"):
                self.ctx.bind_lyrics(out, is_timed=True)
                if mode is not None:
                    self.ctx.emit("lyrics.script_saved", (Path(source), out, mode))
            else:
                self.ctx.update(timed_lrc=str(out))
        self._toast("逐字打轴 LRC 已保存", f"{out.name}（已保留 @Ruby 并同步至各步骤）", tone="ok")
        return out

    # ------------------------------------------------------------------ Tools Menu (FrostedMenu)
    def review_timing(self):
        from qt_ui.timing_review import TimingReviewDialog
        self.stop_play()
        dlg = TimingReviewDialog(self.doc, parent=self)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted or dlg.location is None:
            return
        line, token = dlg.location
        if 0 <= line < len(self.doc.lines):
            item = self.line_tree.topLevelItem(line)
            if item:
                self.line_tree.setCurrentItem(item)
                self.line_tree.scrollToItem(item)
            self.select_line(line)
            self.ribbon.set_line(self.doc.lines[line], token or 0)
            self._update_tok_info()

    def _toggle_en_unit(self) -> None:
        self.en_unit = "syllable" if self.en_unit == "word" else "word"
        lbl = "按音节拆分 (for-ev-er)" if self.en_unit == "syllable" else "按完整单词 (forever)"
        if self.lyrics_path and Path(self.lyrics_path).is_file() and not self._undo:
            self.load_lyrics(self.lyrics_path, silent=True)
        self._toast("英文对齐粒度已切换", lbl, tone="info")

    def _show_tools_menu(self) -> None:
        menu = FrostedMenu(self)
        menu.add_header("调轴工具")
        menu.add_action("打轴疑点导航…", self.review_timing, enabled=bool(self.doc.lines))
        menu.add_action("本句整体前移 -50ms", lambda: self._nudge_line(-0.05))
        menu.add_action("本句整体后移 +50ms", lambda: self._nudge_line(0.05))
        menu.add_action("整曲全部平移…", self._shift_all_dialog, "更换不同前奏版本伴奏时使用")
        menu.add_separator()
        en_mark = "✓ " if self.en_unit == "syllable" else ""
        menu.add_action(
            f"{en_mark}英文按音节拆分对齐",
            self._toggle_en_unit,
            "关闭时按完整单词对齐（默认），开启后将长英文单词拆为音节",
        )
        menu.add_action("全选本句音节", self.ribbon.select_all_tokens, shortcut="Ctrl+A")
        menu.add_separator()
        menu.add_action("撤回", self.undo, shortcut="Ctrl+Z", enabled=bool(self._undo))
        menu.add_action("重做", self.redo, shortcut="Ctrl+Shift+Z", enabled=bool(self._redo))
        menu.add_separator()
        menu.add_action("前往 MAD 剪辑 →", lambda: self.shell.go_to("mad") if self.shell else None)
        menu.popup_under(self.btn_tools)

    # ------------------------------------------------------------------ External Bridge: SUG / Lin-K / RL
    def _show_external_menu(self) -> None:
        timers = tb.inspect_external_timers(self.ctx)
        sug_st = "已就绪" if timers["sug"]["found"] else "未绑定 · 点击配置或下载"
        lnk_st = "已就绪" if timers["link"]["found"] else "未绑定 · 点击配置或下载"
        rl_st = "已就绪" if timers["rl"]["found"] else "未绑定"

        menu = FrostedMenu(self)
        menu.add_header("外部打轴")
        menu.add_action("启动 StrangeUtaGame (SUG)", lambda: self.launch_external_timer("sug"), sug_st)
        menu.add_action("启动 Lin-K Lyrics", lambda: self.launch_external_timer("link"), lnk_st)
        menu.add_action("启动 RhythmicaLyrics", lambda: self.launch_external_timer("rl"), rl_st)
        menu.add_separator()
        menu.add_action("导入外部成品轴 (.sug / .lrc)…", self.browse_import_external, "保留 @Ruby 注音并同步至工程")
        menu.add_action("仅导出交接包", lambda: self._export_bridge_only("sug"), "{原文||读音} + bridge_manifest.json")
        menu.add_separator()
        menu.add_action("复制 CLI 命令", self._copy_agent_bridge_cli, "供 Agent CLI 调用")
        menu.add_action("软件路径设置…", self._open_external_paths_dialog)
        menu.popup_under(self.btn_external)

    def _current_lyrics_text(self) -> str:
        if self.doc.lines:
            return at.render_lrc_document(self.doc)
        if self.lyrics_path and Path(self.lyrics_path).is_file():
            raw, _ = lyrics_mod.read_draft(self.lyrics_path)
            return raw
        return ""

    def launch_external_timer(self, alias: str) -> None:
        alias = tb.normalize_tool_alias(alias)
        res = tb.launch_external_timer(
            alias,
            ctx=self.ctx,
            lyrics_path=self.lyrics_path,
            audio_path=self.audio_path,
            lyrics_text=self._current_lyrics_text(),
            dry_run=False,
        )
        if res.get("needs_setup"):
            self._prompt_setup_external_timer(alias, res)
            return
        if not res.get("ok"):
            self._toast("启动外部打轴失败", res.get("error", ""), tone="error")
            return
        bundle = res.get("bundle") or {}
        extra_msg = f"交接稿已导出至 {Path(bundle['bridge_dir']).name}" if bundle.get("bridge_dir") else ""
        self._toast(f"已启动 {res['name']}", extra_msg, tone="ok")
        if alias in ("sug", "link") and bundle.get("bridge_dir") and Path(bundle["bridge_dir"]).is_dir():
            try:
                os.startfile(bundle["bridge_dir"])
            except OSError:
                pass

    def _prompt_setup_external_timer(self, alias: str, res: dict[str, Any]) -> None:
        meta = tb.EXTERNAL_TIMERS[alias]
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle(f"接入 {meta['name']}")
        dlg.resize(520, 230)
        lay = QtWidgets.QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(12)

        card = GlassCard(
            f"未检测到本机 {meta['name']}",
            hint="交接包（含 {原文||读音} 与 bridge_manifest.json）已就绪，选择 .exe 后立即启动并持久记住路径。",
            parent=dlg,
        )
        pf = PathField("可执行文件", f"选择 {meta['short_name']} 的 .exe", "open_file", meta["exe_filter"], parent=card)
        card.body.addWidget(pf)

        bundle = res.get("bundle") or {}
        if bundle.get("bridge_dir"):
            b_lbl = QtWidgets.QLabel(f"交接目录：{bundle['bridge_dir']}", card)
            b_lbl.setProperty("role", "muted")
            b_lbl.setWordWrap(True)
            card.body.addWidget(b_lbl)
        lay.addWidget(card)

        btns = QtWidgets.QHBoxLayout()
        b_dl = PillButton("打开 GitHub 下载页", variant="ghost", parent=dlg)
        b_dl.clicked.connect(lambda: webbrowser.open(meta["release_url"]))
        b_cli = PillButton("复制 Agent 命令", variant="default", parent=dlg)
        b_cli.clicked.connect(lambda: (self._copy_agent_bridge_cli(alias), dlg.accept()))
        b_go = PillButton("保存并启动", variant="primary", parent=dlg)

        def _save_and_go():
            chosen = pf.path()
            if not chosen or not Path(chosen).is_file():
                self._toast("请先选择有效的 .exe 文件", "", tone="warn")
                return
            if self.ctx is not None:
                self.ctx.set_tool_path(meta["tool_key"], chosen)
            dlg.accept()
            self.launch_external_timer(alias)

        b_go.clicked.connect(_save_and_go)
        btns.addWidget(b_dl)
        btns.addWidget(b_cli)
        btns.addStretch(1)
        btns.addWidget(b_go)
        lay.addLayout(btns)
        dlg.exec()

    def _open_external_paths_dialog(self) -> None:
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("外部打轴软件路径")
        dlg.resize(620, 320)
        lay = QtWidgets.QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        card = GlassCard("SUG / Lin-K / RhythmicaLyrics 路径", hint="配置后全局生效，步骤 1 环境检测与 Agent CLI 自动共用。", parent=dlg)
        timers = tb.inspect_external_timers(self.ctx)
        fields: dict[str, PathField] = {}
        for alias in ("sug", "link", "rl"):
            meta = tb.EXTERNAL_TIMERS[alias]
            pf = PathField(meta["short_name"], f"选择 {meta['name']} 可执行文件", "open_file", meta["exe_filter"], parent=card)
            if timers[alias]["path"]:
                pf.set_path(timers[alias]["path"], emit=False)
            card.body.addWidget(pf)
            fields[alias] = pf
        lay.addWidget(card)

        foot = QtWidgets.QHBoxLayout()
        b_sug_dl = PillButton("SUG 发布页", variant="ghost", parent=dlg)
        b_sug_dl.clicked.connect(lambda: webbrowser.open(tb.EXTERNAL_TIMERS["sug"]["release_url"]))
        b_lnk_dl = PillButton("Lin-K 发布页", variant="ghost", parent=dlg)
        b_lnk_dl.clicked.connect(lambda: webbrowser.open(tb.EXTERNAL_TIMERS["link"]["release_url"]))
        b_ok = PillButton("保存配置", variant="primary", parent=dlg)

        def _save():
            if self.ctx is not None:
                for alias, pf in fields.items():
                    self.ctx.set_tool_path(tb.EXTERNAL_TIMERS[alias]["tool_key"], pf.path())
            self._toast("外部打轴路径已保存", "", tone="ok")
            dlg.accept()

        b_ok.clicked.connect(_save)
        foot.addWidget(b_sug_dl)
        foot.addWidget(b_lnk_dl)
        foot.addStretch(1)
        foot.addWidget(b_ok)
        lay.addLayout(foot)
        dlg.exec()

    def _export_bridge_only(self, alias: str = "sug") -> None:
        proj_file = str(self.ctx.project_file) if (self.ctx and self.ctx.project_file) else ""
        bundle = tb.prepare_handoff_bundle(
            lyrics_path=self.lyrics_path,
            audio_path=self.audio_path,
            tool_alias=alias,
            project_file=proj_file,
            lyrics_text=self._current_lyrics_text(),
        )
        self._toast("已导出外部打轴交接包", Path(bundle["bridge_dir"]).name, tone="ok")
        try:
            os.startfile(bundle["bridge_dir"])
        except OSError:
            pass

    def _copy_agent_bridge_cli(self, alias: str = "sug") -> None:
        proj_file = str(self.ctx.project_file) if (self.ctx and self.ctx.project_file) else ""
        cmd_sug = tb.build_agent_cli_command("sug", self.lyrics_path, self.audio_path, proj_file)
        cmd_lnk = tb.build_agent_cli_command("link", self.lyrics_path, self.audio_path, proj_file)
        imp = r'.\runtime\python.exe -X utf8 timing_bridge.py import-result "<成品.lrc或.sug>"' + (f' --project "{proj_file}"' if proj_file else "")
        snippet = f"# 启动 StrangeUtaGame (SUG)\n{cmd_sug}\n# 或启动 Lin-K Lyrics\n{cmd_lnk}\n# 回读打轴成品\n{imp}" if alias == "sug" else f"{cmd_lnk}\n{imp}"
        QtWidgets.QApplication.clipboard().setText(snippet)
        self._toast("已复制 Agent 桥接命令", "可直接粘贴给 GPT / Claude / Codex 执行。", tone="ok")

    def browse_import_external(self) -> None:
        init = str(self.ctx.working_dir()) if self.ctx else str(ROOT)
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "回读 SUG / Lin-K / RL 成品轴",
            init,
            "打轴成品 (*.sug *.lrc *.txt);;StrangeUtaGame 工程 (*.sug);;LRC 歌词 (*.lrc *.txt);;所有文件 (*.*)",
        )
        if path:
            self.import_external_file(path)

    def import_external_file(self, path: str | Path) -> None:
        from atomic_files import publish_new_files

        try:
            doc, lrc_text = tb.import_external_timing(path, reference_lyrics_text=self._current_lyrics_text())
            source = Path(path).resolve()
            target = source
            copied_text = None
            if source.suffix.lower() == ".sug":
                copied_text = lrc_text
            else:
                raw, _ = lyrics_mod.read_text(source)
                inline = tb._INLINE_RUBY_RE.search(raw) is not None
                normalized = tb.from_inline_ruby(raw) if inline else raw
                raw_rules = {line for line in raw.splitlines()
                             if line.lstrip().startswith(("@Ruby", "@KMReading"))}
                missing = [rule for rule in doc.trailing_rules if rule not in raw_rules]
                # Keep external timestamps unchanged when only restoring metadata.
                if missing or inline or source.suffix.lower() != ".lrc":
                    seen = set(normalized.splitlines())
                    additions = [rule for rule in missing if rule not in seen]
                    copied_text = normalized.rstrip("\n") + "\n"
                    if additions:
                        copied_text += "\n".join(additions) + "\n"
            if copied_text is not None:
                for seq in range(100):
                    suffix = "" if seq == 0 else f"_{seq + 1}"
                    name = f"{source.stem}_imported{suffix}.lrc"
                    try:
                        with tempfile.TemporaryDirectory(dir=source.parent) as scratch:
                            temp_dir = Path(scratch)
                            (temp_dir / name).write_text(copied_text, encoding="utf-8")
                            publish_new_files(temp_dir, source.parent, [name])
                        target = source.with_name(name)
                        break
                    except FileExistsError:
                        continue
                else:
                    raise FileExistsError("找不到空闲的回读文件名")
        except Exception as exc:
            self._toast("回读外部打轴失败", str(exc), tone="error")
            return
        self._snapshot()
        self.doc = doc
        self._refresh_line_list()
        if self.doc.lines:
            self.select_line(0)
        self.lyrics_path = str(target)
        self._lyrics_mtime_ns = target.stat().st_mtime_ns
        if self.ctx is not None:
            if hasattr(self.ctx, "bind_lyrics"):
                self.ctx.bind_lyrics(target, is_timed=True)
            else:
                self.ctx.update(timed_lrc=str(target))
        self._toast("已回读外部逐字 LRC", f"{target.name}（{len(doc.lines)} 句，已同步至各步骤）", tone="ok")

    # ------------------------------------------------------------------ Multilingual / CTC Auto-Align
    def cancel_auto_align(self) -> None:
        if not self._align_running:
            return
        self._align_cancel.set()
        self.btn_cancel_ai.setEnabled(False)
        self.status_lbl.setVisible(True)
        self.status_lbl.setText("正在取消自动打轴…")

    def run_ctc_auto_align(self) -> None:
        if not self.doc.lines:
            self._toast("请先载入歌词", "", tone="warn")
            return
        if not self.audio_path or not Path(self.audio_path).is_file():
            self._toast("请先选择音频", "推荐传入人声轨 vocals.wav，准确度最高。", tone="warn")
            return

        missing_ctc = model_kit.missing_models([model_kit.KANA, model_kit.VOCAB])
        download_ctc = False
        if missing_ctc:
            mb = model_kit.missing_size_mb(missing_ctc)
            ans = QtWidgets.QMessageBox.question(
                self,
                "缺少本地听音打轴模型",
                f"当前尚未下载本地听音 CTC 模型（约 {mb:.0f} MB，支持国内镜像自动回退与 SHA-256 校验）。\n\n"
                "• 选择「是」：自动下载模型后执行高精度逐字打轴\n"
                "• 选择「否」：暂不下载，直接使用离线声学起音模式粗对齐\n"
                "• 选择「取消」：取消本次打轴",
                QtWidgets.QMessageBox.StandardButton.Yes
                | QtWidgets.QMessageBox.StandardButton.No
                | QtWidgets.QMessageBox.StandardButton.Cancel,
                QtWidgets.QMessageBox.StandardButton.Yes,
            )
            if ans == QtWidgets.QMessageBox.StandardButton.Cancel:
                return
            download_ctc = ans == QtWidgets.QMessageBox.StandardButton.Yes

        self._snapshot()
        self._align_cancel = threading.Event()
        cancel_ev = self._align_cancel
        self._align_running = True
        self._align_downloaded_ctc = download_ctc
        self.btn_ai.setEnabled(False)
        self.btn_cancel_ai.setEnabled(True)
        self.btn_cancel_ai.setVisible(True)
        self.prog_bar.setVisible(True)
        self.prog_bar.setValue(3)
        self.status_lbl.setVisible(True)
        self.status_lbl.setText("正在下载听音模型并准备打轴…" if download_ctc else "正在生成多语种逐字初稿…")

        doc_copy = self.doc.clone()
        aud = self.audio_path
        self._alignment_source = aud
        lang = self.current_lang()
        en_unit = self.en_unit

        def _work():
            try:
                if download_ctc:
                    model_kit.install(
                        missing_ctc,
                        lambda p, m: self._bg_progress.emit(min(45, p * 45 // 100), m),
                        cancelled=cancel_ev.is_set,
                    )
                    if cancel_ev.is_set():
                        raise InterruptedError("已取消自动打轴")
                aligned = at.auto_align(
                    doc_copy,
                    aud,
                    lang=lang,
                    en_unit=en_unit,
                    progress=(
                        (lambda p, m: self._bg_progress.emit(45 + p * 55 // 100, m))
                        if download_ctc
                        else (lambda p, m: self._bg_progress.emit(p, m))
                    ),
                    cancelled=cancel_ev.is_set,
                )
                self._bg_done.emit("ctc", aligned, "")
            except InterruptedError as exc:
                self._bg_done.emit("ctc", {"cancelled": True}, str(exc))
            except Exception as exc:
                self._bg_done.emit("ctc", None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def _on_bg_progress(self, pct: int, msg: str) -> None:
        self.prog_bar.setValue(max(0, min(100, pct)))
        self.status_lbl.setText(msg)

    def _on_bg_done(self, kind: str, payload: Any, err: str) -> None:
        if kind == "waveform":
            if payload and payload.get("path", self.audio_path) != self.audio_path:
                return
            if err:
                self._toast("波形加载失败", err, tone="error")
            else:
                self.waveform = payload
                self.doc.duration_sec = float(payload.get("duration_sec", 0.0))
                self.ribbon.waveform = payload
                self.ribbon.update()
            return
        if kind == "ctc":
            self._align_running = False
            if getattr(self, "_align_downloaded_ctc", False) and self.ctx is not None:
                self._align_downloaded_ctc = False
                self.ctx.environment(refresh=True)
            self.btn_ai.setEnabled(True)
            self.btn_cancel_ai.setVisible(False)
            self.prog_bar.setVisible(False)
            if isinstance(payload, dict) and payload.get("cancelled"):
                self.status_lbl.setText("已取消自动打轴。")
                self._toast("已取消自动打轴", "", tone="warn")
                return
            if getattr(self, "_alignment_source", self.audio_path) != self.audio_path:
                self.status_lbl.setText("已切换音源，未应用原音频的打轴结果。")
                return
            if err:
                self.status_lbl.setText("自动打轴失败：" + err)
                self._toast("AI 自动逐字打轴失败", "可展开查看原因。", tone="error", detail=err)
                return
            if self.doc.lines:
                self._snapshot()
            self.doc = payload
            self._refresh_line_list()
            if self.doc.lines:
                self.select_line(max(0, self.current_line_idx))
            hints = sum(bool(t.boundary_hint) for line in self.doc.lines for t in line.tokens)
            self.status_lbl.setText(
                f"初稿已生成，有 {hints} 处人声边界建议。请打开「打轴疑点导航」复听。"
                if hints else "初稿已生成，琥珀色为低置信度字，拖动边界即可微调。")
            self._toast("初稿已生成", f"共 {len(self.doc.lines)} 句，请在时间轴复核微调。", tone="ok")

    # ------------------------------------------------------------------ Line / Token Editing
    def _snapshot(self) -> None:
        self._undo.append(self.doc.clone())
        if len(self._undo) > 80:
            self._undo.pop(0)
        self._redo.clear()

    def _restore_after_history(
        self,
        prev_line: int,
        prev_sel: int,
        prev_view: tuple[float, float],
        prev_sel_set: set[int] | None = None,
    ) -> None:
        self._refresh_line_list()
        if not self.doc.lines:
            self.select_line(-1)
            return
        idx = max(0, min(prev_line, len(self.doc.lines) - 1))
        self.select_line(idx)
        ln = self.doc.lines[idx]
        if ln.tokens:
            if prev_sel_set:
                valid = {i for i in prev_sel_set if 0 <= i < len(ln.tokens)}
                if valid:
                    prim = prev_sel if prev_sel in valid else min(valid)
                    self.ribbon.set_selection(valid, primary=prim, emit=False)
                else:
                    self.ribbon.selected_idx = max(0, min(prev_sel, len(ln.tokens) - 1))
            else:
                self.ribbon.selected_idx = max(0, min(prev_sel, len(ln.tokens) - 1))
        if prev_view[1] > prev_view[0] + 0.3:
            self.ribbon.view_start, self.ribbon.view_end = prev_view
        self.ribbon.update()
        self._update_tok_info()

    def undo(self) -> None:
        if not self._undo:
            return
        prev_line = self.current_line_idx
        prev_sel = self.ribbon.selected_idx
        prev_sel_set = set(self.ribbon.selected_indices)
        prev_view = (self.ribbon.view_start, self.ribbon.view_end)
        self._redo.append(self.doc.clone())
        self.doc = self._undo.pop()
        self._restore_after_history(prev_line, prev_sel, prev_view, prev_sel_set)

    def redo(self) -> None:
        if not self._redo:
            return
        prev_line = self.current_line_idx
        prev_sel = self.ribbon.selected_idx
        prev_sel_set = set(self.ribbon.selected_indices)
        prev_view = (self.ribbon.view_start, self.ribbon.view_end)
        self._undo.append(self.doc.clone())
        self.doc = self._redo.pop()
        self._restore_after_history(prev_line, prev_sel, prev_view, prev_sel_set)

    def _refresh_line_list(self) -> None:
        cur = self.current_line_idx
        self.line_tree.blockSignals(True)
        self.line_tree.clear()
        ready_n = 0
        review_n = 0
        status_map = {"ready": "已就绪", "review": "待复核", "partial": "部分轴", "untimed": "未打轴", "empty": "空"}
        for idx, ln in enumerate(self.doc.lines):
            st = ln.status
            if st == "ready":
                ready_n += 1
            elif st == "review":
                review_n += 1
            ts = f"{ln.start_sec:.2f}s" if ln.start_sec is not None else "--"
            it = QtWidgets.QTreeWidgetItem([str(idx + 1), ts, status_map.get(st, st), ln.plain])
            it.setData(0, QtCore.Qt.ItemDataRole.UserRole, idx)
            if st == "review":
                it.setForeground(2, QtGui.QBrush(QtGui.QColor("#D97706")))
            elif st == "ready":
                it.setForeground(2, QtGui.QBrush(QtGui.QColor("#127A52")))
            self.line_tree.addTopLevelItem(it)
        self.line_tree.blockSignals(False)
        total = len(self.doc.lines)
        if total == 0:
            self.stats_badge.set_tone("muted", "待载入歌词")
        elif review_n:
            self.stats_badge.set_tone("warn", f"就绪 {ready_n}/{total} · 待复核 {review_n}")
        else:
            self.stats_badge.set_tone("ok", f"已就绪 {ready_n}/{total} 句")
        if 0 <= cur < total:
            self.line_tree.setCurrentItem(self.line_tree.topLevelItem(cur))

    def _on_line_pick(self) -> None:
        it = self.line_tree.currentItem()
        if it is not None:
            idx = int(it.data(0, QtCore.Qt.ItemDataRole.UserRole))
            was_playing = self._play_timer.isActive()
            if was_playing and self.sw_continuous.isChecked() and 0 <= idx < len(self.doc.lines):
                target_ln = self.doc.lines[idx]
                if target_ln.start_sec is None:
                    cur = self._player.current_time()
                    self._focus_line_ui(idx, preserve_playhead=True)
                    self.ribbon.playhead_sec = cur
                    self.ribbon.ensure_playhead_visible(cur)
                    self.ribbon.update()
                    return
            target = self.doc.lines[idx] if 0 <= idx < len(self.doc.lines) else None
            keep_view = (not was_playing and target is not None and target.start_sec is not None
                         and target.start_sec < self.ribbon.view_end
                         and (target.end_sec or target.start_sec) > self.ribbon.view_start)
            self.select_line(idx, keep_view=keep_view)
            if was_playing and (self.sw_continuous.isChecked() or self.sw_auto_next.isChecked()):
                self._start_playback_for_current_mode(from_line_start=True)

    def _focus_line_ui(self, idx: int, *, preserve_playhead: bool = False) -> None:
        if not (0 <= idx < len(self.doc.lines)):
            self.current_line_idx = -1
            self.ribbon.set_line(None)
            return
        self.current_line_idx = idx
        ln = self.doc.lines[idx]
        self.line_tree.blockSignals(True)
        item = self.line_tree.topLevelItem(idx)
        if item is not None:
            self.line_tree.setCurrentItem(item)
            self.line_tree.scrollToItem(item)
        self.line_tree.blockSignals(False)
        self.ribbon.set_document_lines(self.doc.lines, idx)
        self.ribbon.set_line(ln, 0, preserve_playhead=preserve_playhead)
        span = f"{ln.start_sec:.2f}s – {ln.end_sec:.2f}s" if (ln.start_sec is not None and ln.end_sec is not None) else "尚未打轴"
        self.line_title_lbl.setText(f"第 {idx + 1}/{len(self.doc.lines)} 句（{span}）  ·  {ln.plain}")
        self._update_tok_info()

    def _on_neighbor_line_clicked(self, idx: int, token_idx: int) -> None:
        if not (0 <= idx < len(self.doc.lines)):
            return
        tokens = self.doc.lines[idx].tokens
        if not 0 <= token_idx < len(tokens) or tokens[token_idx].start is None:
            return
        import workflow_state as ws

        seek = ws.load_app_settings()["timing_neighbor_seek"]
        was_playing = self._play_timer.isActive()
        view = self.ribbon.view_start, self.ribbon.view_end
        if seek:
            self.stop_play()
        elif was_playing and self._playback_edit_anchor is None:
            self._playback_edit_anchor = self.current_line_idx
        self._focus_line_ui(idx, preserve_playhead=True)
        self.ribbon.view_start, self.ribbon.view_end = view
        if seek:
            self.ribbon.playhead_sec = tokens[token_idx].start
        self.ribbon.set_selection({token_idx}, primary=token_idx, emit=True)
        if seek and was_playing:
            self._start_playback_for_current_mode()

    def select_line(self, idx: int, *, keep_view: bool = False) -> None:
        if not (0 <= idx < len(self.doc.lines)):
            self.current_line_idx = -1
            self.ribbon.set_line(None)
            return
        self.stop_play()
        view = self.ribbon.view_start, self.ribbon.view_end
        start = self.doc.lines[idx].start_sec
        self._focus_line_ui(idx, preserve_playhead=keep_view and start is not None and start < view[0])
        if keep_view:
            self.ribbon.view_start, self.ribbon.view_end = view
            self.ribbon.update()

    def _step_line(self, delta: int) -> None:
        if not self.doc.lines:
            return
        nxt = max(0, min(len(self.doc.lines) - 1, self.current_line_idx + delta))
        self.line_tree.setCurrentItem(self.line_tree.topLevelItem(nxt))

    def _active_line(self) -> at.TimedLine | None:
        if 0 <= self.current_line_idx < len(self.doc.lines):
            return self.doc.lines[self.current_line_idx]
        return None

    def _update_tok_info(self) -> None:
        ln = self._active_line()
        sel = self.ribbon.get_selected_indices()
        if ln is not None and len(sel) > 1:
            timed_sel = [ln.tokens[i] for i in sel if ln.tokens[i].start is not None]
            if timed_sel:
                s0 = min(t.start for t in timed_sel if t.start is not None)
                ends = [t.end for t in timed_sel if t.end is not None]
                e1 = max(ends) if ends else s0
                self.tok_info_lbl.setText(f"已选 {len(sel)} 个音节（{s0:.3f}s – {e1:.3f}s）")
            else:
                self.tok_info_lbl.setText(f"已选 {len(sel)} 个未打轴音节")
            if len(self._nudge_btns) == 4:
                for b, txt in zip(self._nudge_btns, ("整体 -20ms", "整体 +20ms", "末尾 -20ms", "末尾 +20ms")):
                    b.setText(txt)
            return
        if len(self._nudge_btns) == 4:
            for b, txt in zip(self._nudge_btns, ("入点 -20ms", "入点 +20ms", "出点 -20ms", "出点 +20ms")):
                b.setText(txt)
        idx = self.ribbon.selected_idx
        if ln is None or not (0 <= idx < len(ln.tokens)):
            self.tok_info_lbl.setText("选中音节可 ±20ms 精调入出点")
            return
        tok = ln.tokens[idx]
        s = f"{tok.start:.3f}s" if tok.start is not None else "--"
        e = f"{tok.end:.3f}s" if tok.end is not None else "--"
        self.tok_info_lbl.setText(f"字「{tok.text}」  读音：{tok.kana or '—'}  ·  入点 {s}  →  出点 {e}")

    def _update_line_title(self) -> None:
        ln = self._active_line()
        if ln is None:
            return
        span = f"{ln.start_sec:.2f}s – {ln.end_sec:.2f}s" if (ln.start_sec is not None and ln.end_sec is not None) else "尚未打轴"
        self.line_title_lbl.setText(f"第 {self.current_line_idx + 1}/{len(self.doc.lines)} 句（{span}）  ·  {ln.plain}")

    def _on_token_selected(self, _idx: int) -> None:
        self._update_tok_info()

    def _on_selection_changed(self, _indices: list[int]) -> None:
        self._update_tok_info()

    def _on_token_edge_moved(self, tok_idx: int, edge: str, new_sec: float) -> None:
        ln = self._active_line()
        if ln is None or not (0 <= tok_idx < len(ln.tokens)):
            return
        toks = ln.tokens
        tok = toks[tok_idx]
        if tok.start is None:
            return
        prev_idx = next((j for j in range(tok_idx - 1, -1, -1) if toks[j].start is not None), -1)
        next_idx = next((j for j in range(tok_idx + 1, len(toks)) if toks[j].start is not None), -1)
        prev_tok = toks[prev_idx] if prev_idx >= 0 else None
        next_tok = toks[next_idx] if next_idx >= 0 else None

        if edge == "start":
            # Only couple shared boundary when prev_tok is immediately adjacent (no untimed bracket/pause between them)
            linked_prev = (
                prev_tok is not None
                and prev_idx == tok_idx - 1
                and prev_tok.end is not None
                and abs(prev_tok.end - tok.start) <= 0.015
            )
            if linked_prev and prev_tok is not None and prev_tok.start is not None:
                lo = prev_tok.start + 0.03
            elif prev_tok is not None and prev_tok.end is not None:
                lo = prev_tok.end
            else:
                lo = 0.0
            hi = (tok.end - 0.03) if tok.end is not None else max(lo + 0.05, new_sec)
            val = round(max(0.0, max(lo, min(hi, new_sec))), 3)
            tok.start = val
            tok.manual = True
            if linked_prev and prev_tok is not None:
                prev_tok.end = val
                prev_tok.manual = True
        else:
            cur_end = tok.end if (tok.end is not None and tok.end > tok.start) else (
                next_tok.start if (next_tok is not None and next_tok.start is not None and next_tok.start > tok.start) else tok.start + 0.22
            )
            linked_next = (
                next_tok is not None
                and next_idx == tok_idx + 1
                and next_tok.start is not None
                and abs(next_tok.start - cur_end) <= 0.015
            )
            lo = tok.start + 0.03
            if linked_next and next_tok is not None:
                hi = (next_tok.end - 0.03) if next_tok.end is not None else max(lo + 0.1, new_sec)
            elif next_tok is not None and next_tok.start is not None:
                hi = next_tok.start
            else:
                hi = max(lo, new_sec)
            val = round(max(lo, min(hi, new_sec)), 3)
            tok.end = val
            tok.manual = True
            if linked_next and next_tok is not None:
                next_tok.start = val
                next_tok.manual = True
            elif next_tok is None:
                # Keep trailing untimed punctuation / line anchor synced with the final timed syllable
                for tail in toks[tok_idx + 1 :]:
                    if tail.start is None and tail.end is not None:
                        tail.end = val
                ln.anchor_end = val
        self._update_line_title()
        self._update_tok_info()

    def _on_boundary_moved(self, div_idx: int, new_sec: float) -> None:
        ln = self._active_line()
        if ln is None or not ln.tokens:
            return
        if div_idx <= 0:
            self._on_token_edge_moved(0, "start", new_sec)
        elif div_idx >= len(ln.tokens):
            last_i = next((j for j in range(len(ln.tokens) - 1, -1, -1) if ln.tokens[j].start is not None), len(ln.tokens) - 1)
            self._on_token_edge_moved(last_i, "end", new_sec)
        else:
            self._on_token_edge_moved(div_idx, "start", new_sec)

    def _on_capsule_shifted(self, idx: int, delta: float, ripple: bool) -> None:
        ln = self._active_line()
        if ln is None or not (0 <= idx < len(ln.tokens)):
            return
        toks = ln.tokens
        if ripple:
            for k in range(idx, len(toks)):
                t = toks[k]
                if t.start is not None:
                    t.start = round(max(0.0, t.start + delta), 3)
                if t.end is not None:
                    t.end = round(max((t.start or 0.0) + 0.03, t.end + delta), 3)
                t.manual = True
        else:
            t = toks[idx]
            if t.start is None:
                return
            if t.end is None or t.end <= t.start:
                t.end = round(t.start + 0.22, 3)
            dur = max(0.03, t.end - t.start)
            prev_tok = next((toks[j] for j in range(idx - 1, -1, -1) if toks[j].start is not None), None)
            next_tok = next((toks[j] for j in range(idx + 1, len(toks)) if toks[j].start is not None), None)
            lo = (prev_tok.start + 0.03) if (prev_tok is not None and prev_tok.start is not None) else 0.0
            new_s = round(max(lo, t.start + delta), 3)
            new_e = round(new_s + dur, 3)
            if next_tok is not None and next_tok.end is not None and new_e > next_tok.end - 0.03:
                new_e = round(max(lo + 0.03, next_tok.end - 0.03), 3)
                new_s = round(max(lo, new_e - dur), 3)
            t.start = new_s
            t.end = max(round(new_s + 0.03, 3), new_e)
            t.manual = True
            # Prevent overlap with adjacent timed tokens
            if prev_tok is not None and prev_tok.end is not None and prev_tok.end > t.start:
                prev_tok.end = t.start
                prev_tok.manual = True
            if next_tok is not None and next_tok.start is not None and next_tok.start < t.end:
                next_tok.start = t.end
                next_tok.manual = True
            if next_tok is None:
                for tail in toks[idx + 1 :]:
                    if tail.start is None and tail.end is not None:
                        tail.end = t.end
                ln.anchor_end = t.end
        self.ribbon.update()
        self._update_line_title()
        self._update_tok_info()

    def _on_group_shifted(self, indices: list[int], delta: float, ripple: bool) -> None:
        ln = self._active_line()
        if ln is None or not ln.tokens:
            return
        toks = ln.tokens
        sel_timed = sorted({i for i in indices if 0 <= i < len(toks) and toks[i].start is not None})
        if not sel_timed:
            return
        if ripple:
            first_i = sel_timed[0]
            min_s = min(toks[k].start for k in range(first_i, len(toks)) if toks[k].start is not None)
            eff_d = max(-min_s, delta)
            for k in range(first_i, len(toks)):
                t = toks[k]
                if t.start is not None:
                    t.start = round(max(0.0, t.start + eff_d), 3)
                if t.end is not None:
                    t.end = round(max((t.start or 0.0) + 0.03, t.end + eff_d), 3)
                t.manual = True
            last_timed_i = max((k for k in range(len(toks)) if toks[k].start is not None), default=-1)
            if last_timed_i >= first_i and toks[last_timed_i].end is not None:
                ln.anchor_end = toks[last_timed_i].end
            self.ribbon.update()
            self._update_line_title()
            self._update_tok_info()
            return

        sel_set = set(sel_timed)
        # Ensure every selected token has a valid end time
        for i in sel_timed:
            t = toks[i]
            if t.end is None or t.end <= t.start:
                nxt_s = next((toks[j].start for j in range(i + 1, len(toks)) if toks[j].start is not None and toks[j].start > t.start), None)
                t.end = round(min(nxt_s, t.start + 0.35) if nxt_s is not None else (t.start + 0.22), 3)

        # Compute strict rigid shift bounds [min_d, max_d] against non-selected neighbors
        min_d = -min(toks[i].start for i in sel_timed if toks[i].start is not None)
        max_d = float("inf")
        for i in sel_timed:
            ti = toks[i]
            assert ti.start is not None and ti.end is not None
            prev_un = next((toks[j] for j in range(i - 1, -1, -1) if j not in sel_set and toks[j].start is not None), None)
            if prev_un is not None and prev_un.start is not None:
                min_d = max(min_d, (prev_un.start + 0.03) - ti.start)
            next_un = next((toks[j] for j in range(i + 1, len(toks)) if j not in sel_set and toks[j].start is not None), None)
            if next_un is not None and next_un.end is not None:
                max_d = min(max_d, (next_un.end - 0.03) - ti.end)

        if min_d > max_d:
            eff_d = 0.0
        else:
            eff_d = round(max(min_d, min(max_d, delta)), 3)
        if abs(eff_d) < 1e-6:
            return

        for i in sel_timed:
            t = toks[i]
            assert t.start is not None and t.end is not None
            dur = max(0.03, t.end - t.start)
            t.start = round(max(0.0, t.start + eff_d), 3)
            t.end = round(t.start + dur, 3)
            t.manual = True

        # Prevent overlap with any immediately adjacent unselected timed token
        for i in sel_timed:
            t = toks[i]
            assert t.start is not None and t.end is not None
            prev_un = next((toks[j] for j in range(i - 1, -1, -1) if j not in sel_set and toks[j].start is not None), None)
            if prev_un is not None and prev_un.end is not None and prev_un.end > t.start:
                prev_un.end = t.start
                prev_un.manual = True
            next_un = next((toks[j] for j in range(i + 1, len(toks)) if j not in sel_set and toks[j].start is not None), None)
            if next_un is not None and next_un.start is not None and next_un.start < t.end:
                next_un.start = t.end
                next_un.manual = True

        last_timed_i = max((k for k in range(len(toks)) if toks[k].start is not None), default=-1)
        if last_timed_i in sel_set and toks[last_timed_i].end is not None:
            for tail in toks[last_timed_i + 1 :]:
                if tail.start is None and tail.end is not None:
                    tail.end = toks[last_timed_i].end
            ln.anchor_end = toks[last_timed_i].end

        self.ribbon.update()
        self._update_line_title()
        self._update_tok_info()

    def _keyboard_nudge(self, delta: float) -> None:
        if not self.ribbon.hasFocus():
            return
        sel = self.ribbon.get_selected_indices()
        if not sel:
            return
        self._snapshot()
        if len(sel) > 1:
            self._on_group_shifted(sel, delta, False)
        else:
            self._on_capsule_shifted(sel[0], delta, False)

    def _on_seek(self, _sec: float) -> None:
        if self._play_timer.isActive():
            self.stop_play()
            self._resume_after_scrub = self.sw_continuous.isChecked()

    def _on_seek_finished(self, sec: float) -> None:
        if self._resume_after_scrub:
            self._resume_after_scrub = False
            self.ribbon.playhead_sec = sec
            self._start_playback_for_current_mode(from_line_start=False)

    def nudge_selected_token(self, edge: str, delta: float) -> None:
        ln = self._active_line()
        if ln is None:
            return
        sel = self.ribbon.get_selected_indices()
        if len(sel) > 1:
            timed_sel = [i for i in sel if ln.tokens[i].start is not None]
            if not timed_sel:
                return
            self._snapshot()
            if edge == "start":
                self._on_group_shifted(timed_sel, delta, False)
            else:
                last_i = timed_sel[-1]
                tok = ln.tokens[last_i]
                vb = self.ribbon._token_visual_bounds(last_i)
                cur_end = tok.end if (tok.end is not None and tok.end > (tok.start or 0.0)) else (vb[3] if vb else (tok.start or 0.0) + 0.22)
                self._on_token_edge_moved(last_i, "end", cur_end + delta)
            self.ribbon.update()
            return

        idx = self.ribbon.selected_idx
        if not (0 <= idx < len(ln.tokens)):
            return
        tok = ln.tokens[idx]
        if tok.start is None:
            return
        self._snapshot()
        if edge == "start":
            self._on_token_edge_moved(idx, "start", tok.start + delta)
        elif edge == "end":
            vb = self.ribbon._token_visual_bounds(idx)
            cur_end = tok.end if (tok.end is not None and tok.end > tok.start) else (vb[3] if vb else tok.start + 0.22)
            self._on_token_edge_moved(idx, "end", cur_end + delta)
        self.ribbon.update()

    def even_distribute_current(self) -> None:
        ln = self._active_line()
        if ln is None:
            return
        sel = self.ribbon.get_selected_indices()
        self._snapshot()
        if len(sel) > 1:
            sub_toks = [ln.tokens[i] for i in sel]
            timed_sub = [t for t in sub_toks if t.start is not None]
            s = min(t.start for t in timed_sub if t.start is not None) if timed_sub else (ln.start_sec or self.ribbon.view_start + 0.5)
            ends = [t.end for t in timed_sub if t.end is not None and t.end > s]
            e = max(ends) if ends else s + max(0.4, len(sub_toks) * 0.24)
            tmp_line = at.TimedLine(index=ln.index, raw=ln.raw, tokens=sub_toks)
            at.distribute_line_evenly(tmp_line, s, e)
            for t in sub_toks:
                t.manual = True
            self.ribbon.update()
            self._update_line_title()
            self._update_tok_info()
            self._toast("已均分所选音节", f"{len(sel)} 个音节 · {s:.2f}s – {e:.2f}s", tone="ok")
            return
        s = ln.start_sec if ln.start_sec is not None else self.ribbon.view_start + 0.5
        e = ln.end_sec if (ln.end_sec is not None and ln.end_sec > s + 0.2) else s + max(2.0, len(ln.tokens) * 0.28)
        at.distribute_line_evenly(ln, s, e)
        self.ribbon.set_line(ln, 0)
        self._refresh_line_list()
        self._update_tok_info()
        self._toast("已按摩尔数均分本句时间", f"{s:.2f}s – {e:.2f}s", tone="ok")

    def snap_current_line(self) -> None:
        ln = self._active_line()
        if ln is None or not self.waveform or not self.waveform.get("peaks"):
            self._toast("请先绑定音频以加载波形", "", tone="warn")
            return
        sel = self.ribbon.get_selected_indices()
        self._snapshot()
        if len(sel) > 1:
            before = [(ln.tokens[i].start, ln.tokens[i].end) for i in range(len(ln.tokens))]
            n_all = at.snap_line_to_waveform(ln, self.waveform["peaks"], int(self.waveform.get("bins_per_sec", 50)))
            sel_set = set(sel)
            moved = 0
            for i, (bs, be) in enumerate(before):
                if i not in sel_set:
                    # Keep non-selected start untouched (only allow adjacent prev end sync if needed)
                    ln.tokens[i].start = bs
                    if i + 1 not in sel_set:
                        ln.tokens[i].end = be
                elif ln.tokens[i].start != bs:
                    moved += 1
                    ln.tokens[i].manual = True
            self.ribbon.update()
            self._update_tok_info()
            self._toast("所选音节起音吸附完成", f"已微调 {moved} 个音节（共选 {len(sel)} 个）。", tone="ok")
            return
        n = at.snap_line_to_waveform(ln, self.waveform["peaks"], int(self.waveform.get("bins_per_sec", 50)))
        self.ribbon.update()
        self._update_tok_info()
        self._toast("波形起音吸附完成", f"已微调 {n} 个字的起音边界。", tone="ok")

    def _nudge_line(self, delta: float) -> None:
        ln = self._active_line()
        if ln is None:
            return
        self._snapshot()
        at.shift_line(ln, delta)
        self.ribbon.set_line(ln, self.ribbon.selected_idx)
        self._refresh_line_list()

    def _shift_all_dialog(self) -> None:
        val, ok = QtWidgets.QInputDialog.getDouble(self, "整曲平移", "平移秒数（正数延后，负数提前）：", 0.0, -30.0, 30.0, 3)
        if ok and abs(val) >= 0.001:
            self._snapshot()
            at.shift_document(self.doc, val)
            self._refresh_line_list()
            if self._active_line():
                self.ribbon.set_line(self._active_line(), 0)
            self._toast("整曲已平移", f"{val:+.3f} 秒", tone="ok")

    # ------------------------------------------------------------------ Audition & Tap-Stamp
    def _on_continuous_toggled(self, checked: bool) -> None:
        if checked and self.sw_auto_next.isChecked():
            self.sw_auto_next.setChecked(False, animate=True)
        self._sync_play_mode()

    def _on_auto_next_toggled(self, checked: bool) -> None:
        if checked and self.sw_continuous.isChecked():
            self.sw_continuous.setChecked(False, animate=True)
        self._sync_play_mode()

    def _on_speed_combo_changed(self, _index: int = 0) -> None:
        self._sync_play_mode(speed_changed=True)

    def _on_volume_changed(self, val: int) -> None:
        v = max(0, min(100, int(val)))
        self.vol_lbl.setText(f"{'🔇' if v == 0 else '🔊'} {v}%")
        self._player.set_volume(v / 100.0)

    def current_play_speed(self) -> float:
        val = self.speed_combo.currentData() if hasattr(self, "speed_combo") else None
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
        return 1.0

    def _sync_play_mode(self, *, speed_changed: bool = False) -> None:
        if not self._play_timer.isActive():
            self._update_play_btn_label()
            return
        mode = "continuous" if self.sw_continuous.isChecked() else (
            "auto_next" if self.sw_auto_next.isChecked() else "single"
        )
        if speed_changed or mode != self._play_mode:
            edit_anchor = self._playback_edit_anchor
            self.ribbon.playhead_sec = self._player.current_time()
            self.ribbon.ensure_playhead_visible(self.ribbon.playhead_sec)
            self.stop_play()
            if (self._play_mode == "continuous" and self._player.duration_sec > 0
                    and self.ribbon.playhead_sec >= self._player.duration_sec):
                self.ribbon.update()
                return
            self._start_playback_for_current_mode(edit_anchor=edit_anchor)

    def _idle_play_label(self) -> str:
        if self.sw_continuous.isChecked():
            return "▶ 连续播放 (Space)"
        if self.sw_auto_next.isChecked():
            return "▶ 连播各句 (Space)"
        return "▶ 试听 (Space)"

    def _update_play_btn_label(self) -> None:
        if self._play_timer.isActive():
            self.play_btn.setText("⏸ 停止 (Space)")
        else:
            self.play_btn.setText(self._idle_play_label())

    def _line_play_bounds(self, ln: at.TimedLine | None) -> tuple[float, float]:
        if ln is not None and ln.start_sec is not None:
            s = max(0.0, ln.start_sec - 0.08)
            e = (ln.end_sec + 0.16) if (ln.end_sec is not None and ln.end_sec > ln.start_sec) else max(s + 2.5, self.ribbon.view_end)
            return s, e
        return self.ribbon.view_start, self.ribbon.view_end

    def _next_playable_line_index(self, after_idx: int) -> int | None:
        for i in range(after_idx + 1, len(self.doc.lines)):
            ln = self.doc.lines[i]
            if ln.start_sec is not None:
                return i
        return None

    def _start_playback_for_current_mode(
        self, *, from_line_start: bool = False, edit_anchor: int | None = None
    ) -> None:
        self._resume_after_scrub = False
        self._playback_edit_anchor = edit_anchor
        if not self.audio_path:
            self.stop_play()
            self._toast("请先选择音频", "支持播放人声或原唱试听本句。", tone="warn")
            return
        ln = (self.doc.lines[edit_anchor]
              if edit_anchor is not None and 0 <= edit_anchor < len(self.doc.lines)
              else self._active_line())
        speed = self.current_play_speed()

        if self.sw_continuous.isChecked():
            self._play_mode = "continuous"
            if from_line_start and ln is not None and ln.start_sec is not None:
                s = max(0.0, ln.start_sec - 0.08)
            else:
                s = self.ribbon.playhead_sec if self.ribbon.view_start <= self.ribbon.playhead_sec <= self.ribbon.view_end else self.ribbon.view_start
            self._play_stop_sec = None
        elif self.sw_auto_next.isChecked():
            self._play_mode = "auto_next"
            ls, le = self._line_play_bounds(ln)
            if not from_line_start and ls <= self.ribbon.playhead_sec < le - 0.12:
                s = self.ribbon.playhead_sec
            else:
                s = ls
            self._play_stop_sec = le
        else:
            self._play_mode = "single"
            s = self.ribbon.playhead_sec if self.ribbon.view_start <= self.ribbon.playhead_sec < self.ribbon.view_end - 0.1 else self.ribbon.view_start
            self._play_stop_sec = self.ribbon.view_end

        if not self._player.play_window(self.audio_path, s, self._play_stop_sec, speed=speed):
            # An auto-next failure must not keep the previous line's timer alive.
            self.stop_play()
            self._toast("试听已停止", self._player.last_error or "请检查音频和播放位置。", tone="warn")
            return
        self.ribbon.playhead_sec = s
        self._play_timer.start()
        self._update_play_btn_label()

    def toggle_play_line(self) -> None:
        if self._play_timer.isActive():
            self._capture_playhead()
            self.stop_play()
            return
        # Only an explicit Play at the exact end of a continuous run restarts it.
        if (self.sw_continuous.isChecked() and self._play_mode == "continuous"
                and self._player.duration_sec > 0
                and self.ribbon.playhead_sec == self._player.duration_sec):
            self.ribbon.playhead_sec = 0.0
            if self.doc.lines:
                self._focus_line_ui(0, preserve_playhead=True)
            self.ribbon.ensure_playhead_visible(0.0)
        self._start_playback_for_current_mode(from_line_start=False)

    def _capture_playhead(self) -> None:
        # A pause or natural end can fall between two 30 ms timer ticks.
        self.ribbon.playhead_sec = self._player.current_time()
        if self._play_mode == "continuous":
            self.ribbon.ensure_playhead_visible(self.ribbon.playhead_sec)
        self.ribbon.update()

    def _find_line_at_time(self, sec: float) -> int | None:
        for i, ln in enumerate(self.doc.lines):
            if ln.start_sec is None:
                continue
            end_t = ln.end_sec if (ln.end_sec is not None and ln.end_sec > ln.start_sec) else (ln.start_sec + 3.0)
            if ln.start_sec - 0.12 <= sec <= end_t + 0.08:
                return i
        return None

    def _on_play_tick(self) -> None:
        if not self._play_timer.isActive():
            return
        audition_line = self._playback_edit_anchor
        if audition_line is None:
            audition_line = self.current_line_idx
        if not self._player.is_playing:
            if self._play_mode == "auto_next" and self.sw_auto_next.isChecked():
                nxt = self._next_playable_line_index(audition_line)
                if nxt is not None:
                    self._focus_line_ui(nxt, preserve_playhead=False)
                    self._start_playback_for_current_mode(from_line_start=True)
                    return
            self._capture_playhead()
            self.stop_play()
            return

        cur = self._player.current_time()
        self.ribbon.playhead_sec = cur

        if self._play_mode == "continuous":
            hit = self._find_line_at_time(cur)
            if self._playback_edit_anchor is None and hit is not None and hit != self.current_line_idx:
                self._focus_line_ui(hit, preserve_playhead=True)
                self.ribbon.playhead_sec = cur
            self.ribbon.ensure_playhead_visible(cur)
        elif self._play_mode == "auto_next" and self._play_stop_sec is not None and cur >= self._play_stop_sec:
            nxt = self._next_playable_line_index(audition_line)
            if nxt is not None:
                self._focus_line_ui(nxt, preserve_playhead=False)
                self._start_playback_for_current_mode(from_line_start=True)
                return
            self.stop_play()
            return

        self.ribbon.update()

    def stop_play(self) -> None:
        self._play_timer.stop()
        self._resume_after_scrub = False
        self._player.stop()
        self._play_stop_sec = None
        self._playback_edit_anchor = None
        self._update_play_btn_label()

    def stamp_current_token(self) -> None:
        """Click-to-stamp assist: drops playhead timestamp onto active syllable and advances."""
        ln = self._active_line()
        if ln is None or not ln.tokens:
            return
        self._snapshot()
        t = round(self._player.current_time() if self._player.is_playing else self.ribbon.playhead_sec, 3)
        idx = max(0, self.ribbon.selected_idx)
        if idx >= len(ln.tokens):
            ln.tokens[-1].end = max((ln.tokens[-1].start or 0.0) + 0.04, t)
            self.ribbon.update()
            self._update_line_title()
            return
        tok = ln.tokens[idx]
        if idx > 0 and ln.tokens[idx - 1].start is not None:
            t = max(ln.tokens[idx - 1].start + 0.03, t)
            ln.tokens[idx - 1].end = t
        tok.start = t
        tok.end = round(t + 0.25, 3)
        tok.manual = True
        tok.confidence = 1.0
        self.ribbon.selected_idx = min(len(ln.tokens) - 1, idx + 1)
        self.ribbon.update()
        self._update_line_title()
        self._update_tok_info()

    def cleanup(self) -> None:
        self._align_cancel.set()
        if self.ctx is not None and hasattr(self.ctx, "unsubscribe"):
            self.ctx.unsubscribe("context.changed", self._on_ctx_changed)
        self.stop_play()
        self._player.cleanup()
