"""Standalone PySide6 character-timing issue navigator for Utatsumugi (歌紡ぎ) Step 4.

Provides ``collect_timing_issues(document, threshold=0.55)`` and
``TimingReviewDialog(document, threshold=0.55, parent=None)``:
- Strictly read-only inspection of ``auto_timing.TimedDocument`` (seconds-based).
  Never modifies timestamps, tokens, or lines.
- Detects missing timestamps (whole-line and partial), end-before-start, zero-duration
  non-empty singing lyrics, intra-line reversed order or overlap, low confidence
  (exempting manually marked tokens while still checking time legality), out-of-range
  times (skipped when song duration is unknown), and cross-line overlap (advisory
  chorus/duet hint only).
- Whitespace, pure punctuation, and placeholder countdowns are not treated as ordinary
  singing duration/confidence errors.
- Returns ``dialog.location = (line_index, token_index_or_None)`` on accept (or ``None``
  when nothing selected / cancelled). Supports Previous/Next navigation and double-click
  to jump.
"""
from __future__ import annotations

import math
import re
from typing import Any
import unicodedata

from PySide6 import QtCore, QtGui, QtWidgets

from qt_ui.theme import THEME, apply_windows_backdrop, build_stylesheet, mono_font, qcolor, ui_font
from qt_ui.widgets import GlassCard, PillButton

_EPS = 1e-6

_COUNTDOWN_TEXT_RE = re.compile(
    r"^(?:[0-9０-９\s,，.．・·•●○◎◆◇■□▲▼★☆♪♫\-~〜～…!！?？()（）\[\]【】]+|"
    r"[（(\[]?\s*(?:間奏|间奏|inst|instrumental|intro|outro|solo)\s*[）)\]]?)$",
    re.IGNORECASE,
)

SEVERITY_RANK: dict[str, int] = {"error": 0, "warn": 1, "review": 2}
SEVERITY_LABELS: dict[str, str] = {
    "error": "错误",
    "warn": "警告",
    "review": "待复核",
}
SEVERITY_TONES: dict[str, str] = {
    "error": "err",
    "warn": "warn",
    "review": "info",
}
CODE_LABELS: dict[str, str] = {
    "missing_time": "时间缺失",
    "end_before_start": "结束早于起点",
    "zero_duration": "零时长歌词",
    "order_reversed": "同行时间倒序",
    "overlap": "同行相邻重叠",
    "out_of_range": "超出歌曲时长",
    "low_confidence": "低置信度",
    "boundary_hint": "人声边界复核",
    "cross_line_overlap": "跨行重叠（可能合唱）",
    "phrase_timed": "整句/词组时标",
}

FILTER_SPECS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("error", "错误"),
    ("warn", "警告"),
    ("review", "待复核"),
)


# --------------------------------------------------------------------------- Pure Analysis
def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _is_punct_or_symbol_only(text: str) -> bool:
    """True when every non-whitespace char is Unicode punctuation or symbol (keeps 'ー' U+30FC as sung)."""
    stripped = text.strip()
    if not stripped:
        return True
    for ch in stripped:
        if ch.isspace():
            continue
        cat = unicodedata.category(ch)
        if not cat or cat[0] not in ("P", "S", "Z", "C"):
            return False
    return True


def _is_placeholder_line(plain_text: str) -> bool:
    stripped = (plain_text or "").strip()
    if not stripped:
        return True
    if _is_punct_or_symbol_only(stripped):
        return True
    return bool(_COUNTDOWN_TEXT_RE.fullmatch(stripped))


def _is_ignorable_singing_token(text: str, line_is_placeholder: bool) -> bool:
    """Whitespace, pure punctuation/symbols, and countdown placeholders are not ordinary singing errors."""
    if line_is_placeholder:
        return True
    if not (text or "").strip():
        return True
    if _is_punct_or_symbol_only(text):
        return True
    if _COUNTDOWN_TEXT_RE.fullmatch(text.strip()):
        return True
    return False


def _format_sec(sec: float | None) -> str:
    if sec is None or not math.isfinite(sec):
        return "--:--.---"
    sign = "-" if sec < 0 else ""
    val = abs(float(sec))
    mins = int(val // 60)
    rem = val - mins * 60
    return f"{sign}{mins:02d}:{rem:06.3f}"


def collect_timing_issues(document: Any, threshold: float = 0.55) -> list[dict[str, Any]]:
    """Inspect a read-only ``auto_timing.TimedDocument`` and return structured timing issues.

    Each returned item has the exact schema::

        {
            "line": int,           # 0-based index into document.lines
            "token": int | None,   # 0-based index into line.tokens, or None for line-level
            "code": str,
            "severity": str,       # "error" | "warn" | "review"
            "seconds": float | None,
            "message": str,
        }
    """
    if document is None:
        return []
    lines = getattr(document, "lines", None)
    if not lines:
        return []

    raw_dur = _finite_float(getattr(document, "duration_sec", None))
    known_duration = raw_dur is not None and raw_dur > _EPS
    dur_sec = float(raw_dur) if known_duration else 0.0

    thr = _finite_float(threshold)
    if thr is None:
        thr = 0.55

    issues: list[dict[str, Any]] = []

    def add_issue(
        line_idx: int,
        tok_idx: int | None,
        code: str,
        severity: str,
        seconds: float | None,
        message: str,
    ) -> None:
        sec_val = round(float(seconds), 4) if (seconds is not None and math.isfinite(seconds)) else None
        issues.append(
            {
                "line": int(line_idx),
                "token": None if tok_idx is None else int(tok_idx),
                "code": str(code),
                "severity": str(severity),
                "seconds": sec_val,
                "message": str(message),
            }
        )

    # Track preceding timed lines for cross-line overlap advisory checks
    max_prev_end: float | None = None
    max_prev_line_idx: int = -1

    for li, line in enumerate(lines):
        tokens = getattr(line, "tokens", None) or []
        if not tokens:
            continue

        plain_text = "".join(str(getattr(t, "text", "") or "") for t in tokens)
        line_is_placeholder = _is_placeholder_line(plain_text)

        # Skip pure-whitespace lines that have no timestamps at all
        any_time = any(
            (getattr(t, "start", None) is not None or getattr(t, "end", None) is not None)
            for t in tokens
        )
        if not plain_text.strip() and not any_time:
            continue

        # Whole-line untimed check (skip empty/placeholder lines without timestamps)
        if not any_time:
            if not line_is_placeholder:
                anchor_s = _finite_float(getattr(line, "anchor_start", None))
                add_issue(
                    li,
                    None,
                    "missing_time",
                    "error",
                    anchor_s,
                    f"第 {li + 1} 行整行缺少逐字时间轴（共 {len(tokens)} 字）",
                )
                if known_duration and anchor_s is not None and anchor_s > dur_sec + _EPS:
                    add_issue(
                        li,
                        None,
                        "out_of_range",
                        "error",
                        anchor_s,
                        f"第 {li + 1} 行锚点起点 {anchor_s:.3f}s 超出歌曲总时长 {dur_sec:.3f}s",
                    )
            continue

        # Identify valid contiguous phrase-timed [start]multi-char[end] runs
        # (e.g. title/credit lines parsed by auto_timing.parse_lrc_document) so they
        # report one clear advisory instead of flooding missing_time errors per char.
        phrase_spans: dict[int, int] = {}
        phrase_covered: set[int] = set()
        scan_i = 0
        while scan_i < len(tokens):
            rs = getattr(tokens[scan_i], "start", None)
            re_ = getattr(tokens[scan_i], "end", None)
            if rs is not None and re_ is None:
                k = scan_i + 1
                while (
                    k < len(tokens)
                    and getattr(tokens[k], "start", None) is None
                    and getattr(tokens[k], "end", None) is None
                ):
                    k += 1
                if (
                    k < len(tokens)
                    and getattr(tokens[k], "start", None) is None
                    and getattr(tokens[k], "end", None) is not None
                ):
                    phrase_spans[scan_i] = k
                    phrase_covered.update(range(scan_i + 1, k + 1))
                    scan_i = k + 1
                    continue
            scan_i += 1

        # Per-token validation & intra-line ordering/overlap
        prev_timed: tuple[int, str, float, float | None] | None = None
        line_starts: list[float] = []
        line_ends: list[float] = []

        for ti, tok in enumerate(tokens):
            if ti in phrase_covered:
                continue
            if ti in phrase_spans:
                end_idx = phrase_spans[ti]
                phrase_text = "".join(str(getattr(tokens[j], "text", "") or "") for j in range(ti, end_idx + 1))
                disp_ph = phrase_text.strip()[:24] or "空白"
                s = _finite_float(getattr(tokens[ti], "start", None))
                e = _finite_float(getattr(tokens[end_idx], "end", None))
                if s is None:
                    add_issue(li, ti, "out_of_range", "error", None, f"词组「{disp_ph}」起点时间非有限数值")
                if e is None:
                    add_issue(li, end_idx, "out_of_range", "error", s, f"词组「{disp_ph}」结束时间非有限数值")

                start_oob = False
                if s is not None:
                    if s < -_EPS:
                        add_issue(li, ti, "out_of_range", "error", s, f"词组「{disp_ph}」起点时间 {s:.3f}s 为负值")
                        start_oob = True
                    elif known_duration and s > dur_sec + _EPS:
                        add_issue(
                            li,
                            ti,
                            "out_of_range",
                            "error",
                            s,
                            f"词组「{disp_ph}」起点 {s:.3f}s 超出歌曲总时长 {dur_sec:.3f}s",
                        )
                        start_oob = True
                if e is not None:
                    if e < -_EPS:
                        add_issue(li, end_idx, "out_of_range", "error", s if s is not None else e, f"词组「{disp_ph}」结束时间 {e:.3f}s 为负值")
                    elif known_duration and e > dur_sec + _EPS and not start_oob:
                        add_issue(
                            li,
                            end_idx,
                            "out_of_range",
                            "error",
                            s if s is not None else e,
                            f"词组「{disp_ph}」结束 {e:.3f}s 超出歌曲总时长 {dur_sec:.3f}s",
                        )

                span_valid = False
                if s is not None and e is not None:
                    if e < s - _EPS:
                        add_issue(
                            li,
                            ti,
                            "end_before_start",
                            "error",
                            s,
                            f"词组「{disp_ph}」结束时间 ({e:.3f}s) 早于起点 ({s:.3f}s)，差值 {e - s:+.3f}s",
                        )
                    else:
                        span_valid = True
                        if abs(e - s) <= _EPS and not line_is_placeholder and phrase_text.strip():
                            add_issue(
                                li,
                                ti,
                                "zero_duration",
                                "error",
                                s,
                                f"词组「{disp_ph}」时长为 0.000s（起点与结束均为 {s:.3f}s）",
                            )
                if s is not None:
                    line_starts.append(s)
                    if e is not None and e >= s - _EPS:
                        line_ends.append(e)
                    if prev_timed is not None:
                        _pi, prev_ch, prev_s, prev_e = prev_timed
                        if s < prev_s - _EPS:
                            add_issue(
                                li,
                                ti,
                                "order_reversed",
                                "error",
                                s,
                                f"词组「{disp_ph}」起点 ({s:.3f}s) 早于前一字「{prev_ch}」起点 ({prev_s:.3f}s)，倒序 {prev_s - s:.3f}s",
                            )
                        elif prev_e is not None and prev_e >= prev_s - _EPS and s < prev_e - _EPS:
                            ov = prev_e - s
                            add_issue(
                                li,
                                ti,
                                "overlap",
                                "warn",
                                s,
                                f"词组「{disp_ph}」起点 ({s:.3f}s) 与前一字「{prev_ch}」结束 ({prev_e:.3f}s) 重叠 {ov:.3f}s",
                            )
                    prev_timed = (end_idx, disp_ph, s, e)

                singing_count = sum(
                    1
                    for j in range(ti, end_idx + 1)
                    if not _is_ignorable_singing_token(str(getattr(tokens[j], "text", "") or ""), line_is_placeholder)
                )
                if span_valid and not line_is_placeholder and singing_count >= 2:
                    add_issue(
                        li,
                        ti,
                        "phrase_timed",
                        "review",
                        s,
                        f"词组/整句「{disp_ph}」仅有起止时标（{s:.3f}s–{e:.3f}s，共 {end_idx - ti + 1} 字），非逐字打轴；如为片头/署名可忽略，如需逐字扫色请拆分",
                    )
                continue

            text = str(getattr(tok, "text", "") or "")
            raw_s = getattr(tok, "start", None)
            raw_e = getattr(tok, "end", None)
            s = _finite_float(raw_s)
            e = _finite_float(raw_e)
            conf = _finite_float(getattr(tok, "confidence", 1.0))
            if conf is None:
                conf = 1.0
            is_manual = bool(getattr(tok, "manual", False))
            ignorable = _is_ignorable_singing_token(text, line_is_placeholder)
            disp_ch = text if text.strip() else "空白"

            # 1) Missing timestamps (partial line timing)
            if raw_s is None and raw_e is None:
                if not ignorable:
                    add_issue(
                        li,
                        ti,
                        "missing_time",
                        "error",
                        None,
                        f"字符「{disp_ch}」缺少起点与结束时间",
                    )
                continue

            if raw_s is not None and s is None:
                add_issue(li, ti, "out_of_range", "error", None, f"字符「{disp_ch}」起点时间非有限数值")
            if raw_e is not None and e is None:
                add_issue(li, ti, "out_of_range", "error", s, f"字符「{disp_ch}」结束时间非有限数值")

            if raw_s is None and raw_e is not None:
                add_issue(
                    li,
                    ti,
                    "missing_time",
                    "error",
                    None,
                    f"字符「{disp_ch}」缺少起点时间（仅有结束 {e:.3f}s）" if e is not None else f"字符「{disp_ch}」缺少起点时间",
                )
            elif raw_s is not None and raw_e is None:
                add_issue(
                    li,
                    ti,
                    "missing_time",
                    "error",
                    s,
                    f"字符「{disp_ch}」缺少结束时间（起点 {s:.3f}s）" if s is not None else f"字符「{disp_ch}」缺少结束时间",
                )

            # 2) Negative or out-of-range bounds (only when song duration > 0 for upper bound)
            start_oob = False
            if s is not None:
                if s < -_EPS:
                    add_issue(
                        li,
                        ti,
                        "out_of_range",
                        "error",
                        s,
                        f"字符「{disp_ch}」起点时间 {s:.3f}s 为负值",
                    )
                    start_oob = True
                elif known_duration and s > dur_sec + _EPS:
                    add_issue(
                        li,
                        ti,
                        "out_of_range",
                        "error",
                        s,
                        f"字符「{disp_ch}」起点 {s:.3f}s 超出歌曲总时长 {dur_sec:.3f}s",
                    )
                    start_oob = True

            if e is not None:
                if e < -_EPS:
                    add_issue(
                        li,
                        ti,
                        "out_of_range",
                        "error",
                        s if s is not None else e,
                        f"字符「{disp_ch}」结束时间 {e:.3f}s 为负值",
                    )
                elif known_duration and e > dur_sec + _EPS and not start_oob:
                    add_issue(
                        li,
                        ti,
                        "out_of_range",
                        "error",
                        s if s is not None else e,
                        f"字符「{disp_ch}」结束 {e:.3f}s 超出歌曲总时长 {dur_sec:.3f}s",
                    )

            # 3) End earlier than start / zero duration
            interval_valid = False
            if s is not None and e is not None:
                if e < s - _EPS:
                    add_issue(
                        li,
                        ti,
                        "end_before_start",
                        "error",
                        s,
                        f"字符「{disp_ch}」结束时间 ({e:.3f}s) 早于起点 ({s:.3f}s)，差值 {e - s:+.3f}s",
                    )
                else:
                    interval_valid = True
                    if abs(e - s) <= _EPS and not ignorable:
                        add_issue(
                            li,
                            ti,
                            "zero_duration",
                            "error",
                            s,
                            f"非空歌词「{disp_ch}」时长为 0.000s（起点与结束均为 {s:.3f}s）",
                        )

            # 4) Intra-line adjacent order reversal or overlap
            if s is not None:
                line_starts.append(s)
                if e is not None and e >= s - _EPS:
                    line_ends.append(e)
                if prev_timed is not None:
                    _pi, prev_ch, prev_s, prev_e = prev_timed
                    if s < prev_s - _EPS:
                        add_issue(
                            li,
                            ti,
                            "order_reversed",
                            "error",
                            s,
                            f"字符「{disp_ch}」起点 ({s:.3f}s) 早于前一字「{prev_ch}」起点 ({prev_s:.3f}s)，倒序 {prev_s - s:.3f}s",
                        )
                    elif prev_e is not None and prev_e >= prev_s - _EPS and s < prev_e - _EPS:
                        ov = prev_e - s
                        add_issue(
                            li,
                            ti,
                            "overlap",
                            "warn",
                            s,
                            f"字符「{disp_ch}」起点 ({s:.3f}s) 与前一字「{prev_ch}」结束 ({prev_e:.3f}s) 重叠 {ov:.3f}s",
                        )
                prev_timed = (ti, disp_ch, s, e)

            hint = getattr(tok, "boundary_hint", "")
            if interval_valid and not is_manual and hint:
                add_issue(li, ti, "boundary_hint", "review", s, hint)
            # 5) Low confidence (manual=True exempts low confidence; whitespace/punct/placeholder exempt)
            if interval_valid and not is_manual and not ignorable and conf < thr - 1e-12:
                add_issue(
                    li,
                    ti,
                    "low_confidence",
                    "review",
                    s,
                    f"字符「{disp_ch}」置信度 {conf:.2f} 低于阈值 {thr:.2f}，建议人工核对",
                )

        # 6) Cross-line overlap -> advisory chorus/duet review hint only
        if line_starts:
            cur_start = min(line_starts)
            cur_end = max(line_ends) if line_ends else max(line_starts)
            if max_prev_end is not None and cur_start < max_prev_end - _EPS:
                ov = max_prev_end - cur_start
                add_issue(
                    li,
                    None,
                    "cross_line_overlap",
                    "review",
                    cur_start,
                    f"第 {li + 1} 行起点 ({cur_start:.3f}s) 与第 {max_prev_line_idx + 1} 行结束 ({max_prev_end:.3f}s) 重叠 {ov:.3f}s，可能为合唱或重唱",
                )
            if max_prev_end is None or cur_end > max_prev_end:
                max_prev_end = cur_end
                max_prev_line_idx = li

    issues.sort(
        key=lambda item: (
            item["line"],
            -1 if item["token"] is None else item["token"],
            SEVERITY_RANK.get(item["severity"], 9),
            item["code"],
        )
    )
    return issues


# --------------------------------------------------------------------------- Local Chrome
class _FlowLayout(QtWidgets.QLayout):
    def __init__(self, parent: QtWidgets.QWidget | None = None, spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list[QtWidgets.QLayoutItem] = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(spacing)

    def addItem(self, item: QtWidgets.QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QtWidgets.QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QtWidgets.QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> QtCore.Qt.Orientation:
        return QtCore.Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QtCore.QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QtCore.QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QtCore.QSize:
        return self.minimumSize()

    def minimumSize(self) -> QtCore.QSize:
        size = QtCore.QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        size += QtCore.QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def _do_layout(self, rect: QtCore.QRect, test_only: bool) -> int:
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x, y, line_h = eff.x(), eff.y(), 0
        sp = max(0, self.spacing())
        for item in self._items:
            w = item.widget()
            if w is not None and not w.isVisibleTo(self.parentWidget()):
                continue
            sz = item.sizeHint()
            nxt = x + sz.width() + sp
            if nxt - sp > eff.right() and line_h > 0:
                x = eff.x()
                y += line_h + sp
                nxt = x + sz.width() + sp
                line_h = 0
            if not test_only:
                item.setGeometry(QtCore.QRect(QtCore.QPoint(x, y), sz))
            x = nxt
            line_h = max(line_h, sz.height())
        return y + line_h - rect.y() + m.bottom()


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


# --------------------------------------------------------------------------- Virtual Model & Delegate
class _IssueListModel(QtCore.QAbstractListModel):
    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._items: list[dict[str, Any]] = []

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
            return item["message"]
        return None

    def set_items(self, items: list[dict[str, Any]]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def item_at(self, row: int) -> dict[str, Any] | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None


class _IssueItemDelegate(QtWidgets.QStyledItemDelegate):
    ROW_HEIGHT = 72

    def __init__(self, owner: "TimingReviewDialog", parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._owner = owner

    def sizeHint(self, _option: QtWidgets.QStyleOptionViewItem, _index: QtCore.QModelIndex) -> QtCore.QSize:
        return QtCore.QSize(300, self.ROW_HEIGHT)

    def paint(
        self,
        painter: QtGui.QPainter,
        option: QtWidgets.QStyleOptionViewItem,
        index: QtCore.QModelIndex,
    ) -> None:
        item: dict[str, Any] | None = index.data(QtCore.Qt.ItemDataRole.UserRole)
        if item is None:
            return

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

        sev = item["severity"]
        tone_map = {
            "error": (t.err_bg, t.err),
            "warn": (t.warn_bg, t.warn),
            "review": (t.soft_bg, t.soft_fg),
        }
        s_bg, s_fg = tone_map.get(sev, (t.soft_bg, t.soft_fg))

        # Left severity indicator strip
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(qcolor(s_fg))
        painter.drawRoundedRect(QtCore.QRectF(card.left() + 5, card.top() + 8, 4.0, card.height() - 16), 2.0, 2.0)

        left_x = card.left() + 15
        right_x = card.right() - 10

        # Top row: severity pill + code label + time on right
        top_y = card.top() + 7
        f_pill = ui_font(8, bold=True)
        fm_pill = QtGui.QFontMetrics(f_pill)
        sev_label = SEVERITY_LABELS.get(sev, sev)
        sw = fm_pill.horizontalAdvance(sev_label) + 14
        s_rect = QtCore.QRectF(left_x, top_y, sw, 18)
        painter.setBrush(qcolor(s_bg))
        painter.drawRoundedRect(s_rect, 8.5, 8.5)
        painter.setFont(f_pill)
        painter.setPen(qcolor(s_fg))
        painter.drawText(s_rect, QtCore.Qt.AlignmentFlag.AlignCenter, sev_label)

        f_mono = mono_font(8)
        fm_mono = QtGui.QFontMetrics(f_mono)
        time_txt = _format_sec(item["seconds"]) if item["seconds"] is not None else "缺起点"
        tw = fm_mono.horizontalAdvance(time_txt) + 4
        painter.setFont(f_mono)
        painter.setPen(qcolor(t.ink_muted))
        painter.drawText(
            QtCore.QRectF(right_x - tw, top_y, tw, 18),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignRight,
            time_txt,
        )

        # Position + code label
        loc_txt = f"行 {item['line'] + 1}" + (f" · 字 {item['token'] + 1}" if item["token"] is not None else " · 整行")
        code_txt = CODE_LABELS.get(item["code"], item["code"])
        mid_head = f"{loc_txt} · {code_txt}"
        mh_x = left_x + sw + 7
        mh_w = max(20, int(right_x - tw - 6 - mh_x))
        f_head = ui_font(8, bold=True)
        fm_head = QtGui.QFontMetrics(f_head)
        painter.setFont(f_head)
        painter.setPen(qcolor(t.ink_primary))
        painter.drawText(
            QtCore.QRectF(mh_x, top_y, mh_w, 18),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_head.elidedText(mid_head, QtCore.Qt.TextElideMode.ElideRight, mh_w),
        )

        # Bottom message (2-line safe / elided)
        avail_w = max(20, right_x - left_x)
        f_msg = ui_font(9, bold=False)
        fm_msg = QtGui.QFontMetrics(f_msg)
        painter.setFont(f_msg)
        painter.setPen(qcolor(t.ink_secondary))
        painter.drawText(
            QtCore.QRectF(left_x, top_y + 22, avail_w, 20),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_msg.elidedText(item["message"], QtCore.Qt.TextElideMode.ElideRight, avail_w),
        )

        # Subtle snippet of line text below message
        snippet = self._owner._line_snippet(item["line"])
        f_sub = ui_font(8, bold=False)
        fm_sub = QtGui.QFontMetrics(f_sub)
        painter.setFont(f_sub)
        painter.setPen(qcolor(t.ink_muted))
        painter.drawText(
            QtCore.QRectF(left_x, top_y + 42, avail_w, 16),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_sub.elidedText(snippet, QtCore.Qt.TextElideMode.ElideRight, avail_w),
        )

        painter.restore()


# --------------------------------------------------------------------------- Main Dialog
class TimingReviewDialog(QtWidgets.QDialog):
    """Read-only timing-issue inspection & navigation dialog for Step 4.

    Parameters
    ----------
    document:
        Read-only ``auto_timing.TimedDocument`` instance. Never mutated.
    threshold:
        Confidence review threshold (default ``0.55``).
    parent:
        Optional parent widget.
    """

    location_changed = QtCore.Signal(object)

    def __init__(
        self,
        document: Any,
        threshold: float = 0.55,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("打轴疑点 · 歌紡ぎ")
        self.resize(1160, 700)
        self.setMinimumSize(840, 520)

        self._document = document
        self._threshold: float = float(threshold) if _finite_float(threshold) is not None else 0.55

        # Public outputs
        self.location: tuple[int, int | None] | None = None
        self.issues: list[dict[str, Any]] = collect_timing_issues(document, threshold=self._threshold)

        # Filter state
        self._severity_filter: str = "all"
        self._line_filter: int | None = None
        self._time_min: float | None = None
        self._time_max: float | None = None
        self._current_issue: dict[str, Any] | None = None

        # Theme & widget registries
        self._theme_connected: bool = False
        self._owns_local_qss: bool = False
        self._themed_badges: list[_BadgePill] = []
        self._themed_hints: list[_HintBadge] = []

        self._build_ui()
        self._apply_theme_styles()
        THEME.changed.connect(self._on_theme_changed)
        self._theme_connected = True

        self._refresh_list(preserve_row=0)

    # ------------------------------------------------------------------ Helpers
    def _doc_lines(self) -> list[Any]:
        if self._document is None:
            return []
        return list(getattr(self._document, "lines", None) or [])

    def _line_snippet(self, line_idx: int) -> str:
        lines = self._doc_lines()
        if 0 <= line_idx < len(lines):
            ln = lines[line_idx]
            plain = "".join(str(getattr(t, "text", "") or "") for t in (getattr(ln, "tokens", None) or []))
            return plain or str(getattr(ln, "raw", "") or "")
        return ""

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
        title_lbl = QtWidgets.QLabel("打轴疑点", self)
        title_lbl.setProperty("role", "page-title")
        header.addWidget(title_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(
            self._make_hint(
                "只读检查当前逐字打轴文档，识别时间缺失、结束早于起点、非空歌词零时长、同行倒序/重叠、低置信度、超歌曲时长与跨行合唱提示。\n"
                "本弹窗严禁自动改轴；双击条目或点击「定位到此位置」将返回 (line_index, token_index_or_None) 交由编辑器跳转。",
                self,
            ),
            0,
            QtCore.Qt.AlignmentFlag.AlignVCenter,
        )
        header.addStretch(1)

        self.summary_badge = self._make_badge("0 疑点", "ok", self)
        self.threshold_badge = self._make_badge(f"置信阈值 {self._threshold:.2f}", "muted", self)
        header.addWidget(self.summary_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.threshold_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # Filter card
        filter_card = GlassCard(parent=self)
        filter_card.body.setSpacing(7)
        if filter_card.layout() is not None:
            filter_card.layout().setContentsMargins(14, 10, 14, 10)

        row1 = QtWidgets.QHBoxLayout()
        row1.setSpacing(8)
        self.search_edit = QtWidgets.QLineEdit(filter_card)
        self.search_edit.setPlaceholderText("按歌词内容、错误说明或错误码检索…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(lambda _t: self._refresh_list(preserve_row=0))
        row1.addWidget(self.search_edit, 1)

        self.line_combo = QtWidgets.QComboBox(filter_card)
        self.line_combo.setMinimumWidth(148)
        self._populate_line_combo()
        self.line_combo.currentIndexChanged.connect(self._on_line_combo_changed)
        row1.addWidget(self.line_combo, 0)

        time_lbl = QtWidgets.QLabel("时间(秒)", filter_card)
        time_lbl.setProperty("role", "muted")
        row1.addWidget(time_lbl, 0)

        self.time_min_edit = QtWidgets.QLineEdit(filter_card)
        self.time_min_edit.setFixedWidth(74)
        self.time_min_edit.setPlaceholderText("起始")
        self.time_min_edit.textChanged.connect(self._on_time_filter_changed)
        row1.addWidget(self.time_min_edit, 0)

        dash_lbl = QtWidgets.QLabel("–", filter_card)
        dash_lbl.setProperty("role", "muted")
        row1.addWidget(dash_lbl, 0)

        self.time_max_edit = QtWidgets.QLineEdit(filter_card)
        self.time_max_edit.setFixedWidth(74)
        self.time_max_edit.setPlaceholderText("结束")
        self.time_max_edit.textChanged.connect(self._on_time_filter_changed)
        row1.addWidget(self.time_max_edit, 0)

        self.btn_reset_filter = PillButton("重置筛选", variant="ghost", parent=filter_card)
        self.btn_reset_filter.clicked.connect(self.reset_filters)
        self.btn_reset_filter.setVisible(False)
        row1.addWidget(self.btn_reset_filter, 0)
        filter_card.body.addLayout(row1)

        # Severity pills in wrapping flow layout
        self._chips_host = QtWidgets.QWidget(filter_card)
        self._chips_host.setObjectName("TimingReviewChipsHost")
        self._chips_host.setStyleSheet("#TimingReviewChipsHost { background: transparent; }")
        self._chips_layout = _FlowLayout(self._chips_host, spacing=6)
        self.severity_buttons: dict[str, PillButton] = {}
        for key, label in FILTER_SPECS:
            btn = PillButton(label, variant="primary" if key == "all" else "default", parent=self._chips_host)
            btn.clicked.connect(lambda _c=False, k=key: self.set_severity_filter(k))
            self.severity_buttons[key] = btn
            self._chips_layout.addWidget(btn)
        filter_card.body.addWidget(self._chips_host)
        root.addWidget(filter_card)

        # Splitter: Left issue list | Right context & metrics
        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter, 1)

        # Left pane
        left_card = GlassCard("疑点列表", parent=splitter)
        self._attach_card_hint(left_card, "单击查看前后文、时间差、置信度与人工状态；双击或回车直接返回定位坐标。")
        left_card.body.setSpacing(6)

        nav_row = QtWidgets.QHBoxLayout()
        nav_row.setSpacing(6)
        self.btn_prev = PillButton("← 上一个", variant="soft", parent=left_card)
        self.btn_prev.clicked.connect(self.select_previous)
        nav_row.addWidget(self.btn_prev, 0)

        self.btn_next = PillButton("下一个 →", variant="soft", parent=left_card)
        self.btn_next.clicked.connect(self.select_next)
        nav_row.addWidget(self.btn_next, 0)

        nav_row.addStretch(1)
        self.list_count_lbl = QtWidgets.QLabel("", left_card)
        self.list_count_lbl.setProperty("role", "muted")
        nav_row.addWidget(self.list_count_lbl, 0)
        left_card.body.addLayout(nav_row)

        self._left_stack = QtWidgets.QStackedWidget(left_card)
        left_card.body.addWidget(self._left_stack, 1)

        self._model = _IssueListModel(self)
        self._delegate = _IssueItemDelegate(self, self)
        self.issue_list = QtWidgets.QListView(self._left_stack)
        self.issue_list.setModel(self._model)
        self.issue_list.setItemDelegate(self._delegate)
        self.issue_list.setUniformItemSizes(True)
        self.issue_list.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.issue_list.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.issue_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.issue_list.setMouseTracking(True)
        self.issue_list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.issue_list.selectionModel().currentChanged.connect(self._on_issue_current_changed)
        self.issue_list.doubleClicked.connect(lambda _idx: self.accept())
        self._left_stack.addWidget(self.issue_list)

        empty_box = QtWidgets.QWidget(self._left_stack)
        e_lay = QtWidgets.QVBoxLayout(empty_box)
        e_lay.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        e_lay.setSpacing(6)
        self.empty_title_lbl = QtWidgets.QLabel("未发现打轴疑点", empty_box)
        self.empty_title_lbl.setProperty("role", "card-title")
        self.empty_title_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.empty_sub_lbl = QtWidgets.QLabel("", empty_box)
        self.empty_sub_lbl.setProperty("role", "muted")
        self.empty_sub_lbl.setWordWrap(True)
        self.empty_sub_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.empty_reset_btn = PillButton("显示全部疑点", variant="soft", parent=empty_box)
        self.empty_reset_btn.clicked.connect(self.reset_filters)
        e_lay.addWidget(self.empty_title_lbl)
        e_lay.addWidget(self.empty_sub_lbl)
        e_lay.addWidget(self.empty_reset_btn, 0, QtCore.Qt.AlignmentFlag.AlignCenter)
        self._left_stack.addWidget(empty_box)

        splitter.addWidget(left_card)

        # Right pane: detail & context
        right_scroll = QtWidgets.QScrollArea(splitter)
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        right_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        right_host = QtWidgets.QWidget(right_scroll)
        right_host.setObjectName("TimingReviewRightHost")
        right_host.setStyleSheet("#TimingReviewRightHost { background: transparent; }")
        right_scroll.setWidget(right_host)
        r_lay = QtWidgets.QVBoxLayout(right_host)
        r_lay.setContentsMargins(0, 0, 4, 0)
        r_lay.setSpacing(8)

        self.detail_sev_badge = self._make_badge("未选中", "muted", right_host)
        detail_card = GlassCard("疑点详情", badge=self.detail_sev_badge, parent=right_host)
        detail_card.body.setSpacing(8)

        self.detail_msg_lbl = QtWidgets.QLabel("请选择左侧疑点条目", detail_card)
        self.detail_msg_lbl.setStyleSheet("font-size: 10.5pt; font-weight: 600;")
        self.detail_msg_lbl.setWordWrap(True)
        detail_card.body.addWidget(self.detail_msg_lbl)

        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)

        def _add_row(r: int, label_txt: str) -> QtWidgets.QLabel:
            k = QtWidgets.QLabel(label_txt, detail_card)
            k.setProperty("role", "muted")
            v = QtWidgets.QLabel("—", detail_card)
            v.setWordWrap(True)
            grid.addWidget(k, r, 0, QtCore.Qt.AlignmentFlag.AlignTop)
            grid.addWidget(v, r, 1)
            return v

        self.meta_loc_lbl = _add_row(0, "列表下标")
        self.meta_time_lbl = _add_row(1, "时间区间")
        self.meta_delta_lbl = _add_row(2, "时间差")
        self.meta_conf_lbl = _add_row(3, "置信度")
        self.meta_manual_lbl = _add_row(4, "人工状态")
        grid.setColumnStretch(1, 1)
        detail_card.body.addLayout(grid)
        r_lay.addWidget(detail_card)

        # Context card
        ctx_card = GlassCard("前后文对照", parent=right_host)
        self._attach_card_hint(ctx_card, "展示当前疑点所在行及前后相邻行，并高亮目标字及其紧邻字符的时间标注。")
        ctx_card.body.setSpacing(6)

        self.ctx_prev_lbl = QtWidgets.QLabel("", ctx_card)
        self.ctx_prev_lbl.setProperty("role", "muted")
        self.ctx_prev_lbl.setWordWrap(True)
        ctx_card.body.addWidget(self.ctx_prev_lbl)

        self.ctx_curr_lbl = QtWidgets.QLabel("", ctx_card)
        self.ctx_curr_lbl.setTextFormat(QtCore.Qt.TextFormat.RichText)
        self.ctx_curr_lbl.setWordWrap(True)
        ctx_card.body.addWidget(self.ctx_curr_lbl)

        self.ctx_next_lbl = QtWidgets.QLabel("", ctx_card)
        self.ctx_next_lbl.setProperty("role", "muted")
        self.ctx_next_lbl.setWordWrap(True)
        ctx_card.body.addWidget(self.ctx_next_lbl)

        self.ctx_neighbors_lbl = QtWidgets.QLabel("", ctx_card)
        self.ctx_neighbors_lbl.setProperty("role", "mono")
        self.ctx_neighbors_lbl.setWordWrap(True)
        ctx_card.body.addWidget(self.ctx_neighbors_lbl)
        r_lay.addWidget(ctx_card)

        self.readonly_note_lbl = QtWidgets.QLabel(
            "只读定位，请回主界面微调。",
            right_host,
        )
        self.readonly_note_lbl.setProperty("role", "muted")
        self.readonly_note_lbl.setWordWrap(True)
        r_lay.addWidget(self.readonly_note_lbl)
        r_lay.addStretch(1)

        splitter.addWidget(right_scroll)
        splitter.setStretchFactor(0, 48)
        splitter.setStretchFactor(1, 52)
        splitter.setSizes([540, 580])

        # Footer
        footer = QtWidgets.QHBoxLayout()
        footer.setSpacing(8)
        self.footer_info_lbl = QtWidgets.QLabel("", self)
        self.footer_info_lbl.setProperty("role", "muted")
        self.footer_info_lbl.setWordWrap(True)
        footer.addWidget(self.footer_info_lbl, 1)

        self.btn_cancel = PillButton("关闭", variant="ghost", parent=self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_locate = PillButton("定位到此处", variant="primary", parent=self)
        self.btn_locate.clicked.connect(self.accept)
        footer.addWidget(self.btn_cancel, 0)
        footer.addWidget(self.btn_locate, 0)
        root.addLayout(footer)

    def _populate_line_combo(self) -> None:
        self.line_combo.clear()
        self.line_combo.addItem("全部歌词行", None)
        lines = self._doc_lines()
        issue_lines = sorted({item["line"] for item in self.issues})
        for li in issue_lines:
            snippet = self._line_snippet(li)
            short = (snippet[:16] + "…") if len(snippet) > 16 else snippet
            self.line_combo.addItem(f"第 {li + 1} 行 · {short}" if short else f"第 {li + 1} 行", li)
        # Also include total count tooltip
        self.line_combo.setToolTip(f"文档共 {len(lines)} 行，其中 {len(issue_lines)} 行存在疑点")

    # ------------------------------------------------------------------ Theming & Lifecycle
    def _apply_theme_styles(self) -> None:
        t = THEME.tokens
        app = QtWidgets.QApplication.instance()
        if app is not None and not app.styleSheet().strip():
            self._owns_local_qss = True
        if self._owns_local_qss:
            self.setStyleSheet(build_stylesheet(t))
        self.issue_list.setStyleSheet(
            "QListView { background: transparent; border: none; outline: none; padding: 0px; }"
        )
        self.ctx_curr_lbl.setStyleSheet(
            f"background-color: {t.surface_input}; border: 1px solid {t.border_subtle}; "
            f"border-radius: 10px; padding: 10px 12px; font-size: 11pt;"
        )
        for badge in self._themed_badges:
            badge.restyle()
        for hint in self._themed_hints:
            hint.restyle()
        self._render_detail()
        self.issue_list.viewport().update()
        self.update()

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
        glow = QtGui.QRadialGradient(self.width() * 0.85, self.height() * 0.12, max(240, self.width() * 0.42))
        glow.setColorAt(0.0, QtGui.QColor(37, 116, 234, 22 if not t.is_dark else 34))
        glow.setColorAt(1.0, QtGui.QColor(37, 116, 234, 0))
        p.fillRect(self.rect(), glow)
        p.end()

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        focus = QtWidgets.QApplication.focusWidget()
        in_text = isinstance(focus, (QtWidgets.QLineEdit, QtWidgets.QPlainTextEdit, QtWidgets.QTextEdit))
        if not in_text:
            if event.key() == QtCore.Qt.Key.Key_F3:
                if event.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier:
                    self.select_previous()
                else:
                    self.select_next()
                return
            if event.key() in (QtCore.Qt.Key.Key_Return, QtCore.Qt.Key.Key_Enter):
                if self._current_issue is not None:
                    self.accept()
                    return
        super().keyPressEvent(event)

    def accept(self) -> None:
        if self._current_issue is not None:
            li = int(self._current_issue["line"])
            ti = self._current_issue["token"]
            self.location = (li, None if ti is None else int(ti))
        else:
            self.location = None
        super().accept()

    def reject(self) -> None:
        self.location = None
        super().reject()

    def done(self, result: int) -> None:
        if result != int(QtWidgets.QDialog.DialogCode.Accepted):
            self.location = None
        if self._theme_connected:
            try:
                THEME.changed.disconnect(self._on_theme_changed)
            except (RuntimeError, TypeError):
                pass
            self._theme_connected = False
        super().done(result)

    # ------------------------------------------------------------------ Public API
    def visible_issues(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for i in range(self._model.rowCount()):
            it = self._model.item_at(i)
            if it is not None:
                out.append(dict(it))
        return out

    def set_severity_filter(self, severity: str) -> None:
        if severity not in self.severity_buttons:
            severity = "all"
        self._severity_filter = severity
        for key, btn in self.severity_buttons.items():
            btn.set_variant("primary" if key == severity else "default")
        self._refresh_list(preserve_row=0)

    def set_line_filter(self, line_index: int | None) -> None:
        self._line_filter = line_index
        idx = self.line_combo.findData(line_index)
        with QtCore.QSignalBlocker(self.line_combo):
            self.line_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._refresh_list(preserve_row=0)

    def set_time_range(self, min_sec: float | None = None, max_sec: float | None = None) -> None:
        self._time_min = _finite_float(min_sec)
        self._time_max = _finite_float(max_sec)
        with QtCore.QSignalBlocker(self.time_min_edit):
            self.time_min_edit.setText("" if self._time_min is None else f"{self._time_min:g}")
        with QtCore.QSignalBlocker(self.time_max_edit):
            self.time_max_edit.setText("" if self._time_max is None else f"{self._time_max:g}")
        self._refresh_list(preserve_row=0)

    def reset_filters(self) -> None:
        self._severity_filter = "all"
        self._line_filter = None
        self._time_min = None
        self._time_max = None
        for key, btn in self.severity_buttons.items():
            btn.set_variant("primary" if key == "all" else "default")
        with QtCore.QSignalBlocker(self.search_edit):
            self.search_edit.clear()
        with QtCore.QSignalBlocker(self.line_combo):
            self.line_combo.setCurrentIndex(0)
        with QtCore.QSignalBlocker(self.time_min_edit):
            self.time_min_edit.clear()
        with QtCore.QSignalBlocker(self.time_max_edit):
            self.time_max_edit.clear()
        self._refresh_list(preserve_row=0)

    def select_row(self, row: int) -> bool:
        count = self._model.rowCount()
        if not (0 <= row < count):
            return False
        idx = self._model.index(row, 0)
        self.issue_list.setCurrentIndex(idx)
        self.issue_list.scrollTo(idx, QtWidgets.QAbstractItemView.ScrollHint.PositionAtCenter)
        return True

    def select_next(self) -> bool:
        count = self._model.rowCount()
        if count <= 0:
            return False
        cur = self.issue_list.currentIndex().row()
        nxt = (cur + 1) % count if cur >= 0 else 0
        return self.select_row(nxt)

    def select_previous(self) -> bool:
        count = self._model.rowCount()
        if count <= 0:
            return False
        cur = self.issue_list.currentIndex().row()
        prv = (cur - 1) % count if cur >= 0 else count - 1
        return self.select_row(prv)

    # ------------------------------------------------------------------ Internal Filtering & Rendering
    def _on_line_combo_changed(self, _idx: int) -> None:
        data = self.line_combo.currentData()
        self._line_filter = None if data is None else int(data)
        self._refresh_list(preserve_row=0)

    def _on_time_filter_changed(self, _text: str) -> None:
        t0 = self.time_min_edit.text().strip()
        t1 = self.time_max_edit.text().strip()
        self._time_min = _finite_float(t0) if t0 else None
        self._time_max = _finite_float(t1) if t1 else None
        self._refresh_list(preserve_row=0)

    def _matches_filters(self, item: dict[str, Any], tokens: list[str]) -> bool:
        if self._severity_filter != "all" and item["severity"] != self._severity_filter:
            return False
        if self._line_filter is not None and item["line"] != self._line_filter:
            return False
        sec = item["seconds"]
        if self._time_min is not None:
            if sec is None or sec < self._time_min - _EPS:
                return False
        if self._time_max is not None:
            if sec is None or sec > self._time_max + _EPS:
                return False
        if tokens:
            snippet = self._line_snippet(item["line"])
            code_lbl = CODE_LABELS.get(item["code"], item["code"])
            hay = f"{item['message']} {item['code']} {code_lbl} {snippet} 行{item['line'] + 1}".lower()
            if not all(tok in hay for tok in tokens):
                return False
        return True

    def _refresh_list(self, preserve_row: int = 0) -> None:
        tokens = [tok for tok in self.search_edit.text().strip().lower().split() if tok]
        filtered = [item for item in self.issues if self._matches_filters(item, tokens)]
        self._model.set_items(filtered)

        has_filter = (
            self._severity_filter != "all"
            or self._line_filter is not None
            or self._time_min is not None
            or self._time_max is not None
            or bool(tokens)
        )
        self.btn_reset_filter.setVisible(has_filter)
        self.list_count_lbl.setText(f"显示 {len(filtered)} / {len(self.issues)} 条")

        # Update counts on badges & severity filter buttons
        err_c = sum(1 for i in self.issues if i["severity"] == "error")
        warn_c = sum(1 for i in self.issues if i["severity"] == "warn")
        rev_c = sum(1 for i in self.issues if i["severity"] == "review")
        counts = {"all": len(self.issues), "error": err_c, "warn": warn_c, "review": rev_c}
        for key, label in FILTER_SPECS:
            self.severity_buttons[key].setText(f"{label} ({counts[key]})")

        if err_c:
            self.summary_badge.set_tone("err", f"错误 {err_c} · 警告 {warn_c} · 待复核 {rev_c}")
        elif warn_c:
            self.summary_badge.set_tone("warn", f"警告 {warn_c} · 待复核 {rev_c}")
        elif rev_c:
            self.summary_badge.set_tone("info", f"待复核 {rev_c}")
        else:
            self.summary_badge.set_tone("ok", "0 疑点")

        if not filtered:
            self._left_stack.setCurrentIndex(1)
            if not self.issues:
                self.empty_title_lbl.setText("未发现逐字打轴疑点")
                self.empty_sub_lbl.setText("当前文档内未检测到时间异常或低于阈值的疑点。")
                self.empty_reset_btn.setVisible(False)
            else:
                self.empty_title_lbl.setText("当前筛选条件下无疑点")
                self.empty_sub_lbl.setText("请放宽严重程度、行号、时间范围或关键词筛选。")
                self.empty_reset_btn.setVisible(True)
            self._current_issue = None
            self._render_detail()
        else:
            self._left_stack.setCurrentIndex(0)
            row = max(0, min(preserve_row, len(filtered) - 1))
            self.issue_list.setCurrentIndex(self._model.index(row, 0))
            self._current_issue = self._model.item_at(row)
            self._render_detail()

        has_items = bool(filtered)
        self.btn_prev.setEnabled(has_items)
        self.btn_next.setEnabled(has_items)
        self.btn_locate.setEnabled(self._current_issue is not None)

    def _on_issue_current_changed(
        self, current: QtCore.QModelIndex, _previous: QtCore.QModelIndex
    ) -> None:
        item = self._model.item_at(current.row()) if current.isValid() else None
        self._current_issue = item
        loc = (int(item["line"]), None if item["token"] is None else int(item["token"])) if item is not None else None
        self.location_changed.emit(loc)
        self.btn_locate.setEnabled(item is not None)
        self._render_detail()

    def _render_detail(self) -> None:
        item = self._current_issue
        if item is None:
            self.detail_sev_badge.set_tone("muted", "未选中")
            self.detail_msg_lbl.setText("当前无选中疑点")
            self.meta_loc_lbl.setText("—")
            self.meta_time_lbl.setText("—")
            self.meta_delta_lbl.setText("—")
            self.meta_conf_lbl.setText("—")
            self.meta_manual_lbl.setText("—")
            self.ctx_prev_lbl.setText("")
            self.ctx_curr_lbl.setText("（选择左侧疑点后显示当前行上下文与字符高亮）")
            self.ctx_next_lbl.setText("")
            self.ctx_neighbors_lbl.setText("")
            self.footer_info_lbl.setText("未选中疑点；确认或关闭将返回 None。")
            return

        sev = item["severity"]
        self.detail_sev_badge.set_tone(SEVERITY_TONES.get(sev, "info"), f"{SEVERITY_LABELS.get(sev, sev)} · {CODE_LABELS.get(item['code'], item['code'])}")
        self.detail_msg_lbl.setText(item["message"])

        li = int(item["line"])
        ti = item["token"]
        lines = self._doc_lines()
        ln = lines[li] if 0 <= li < len(lines) else None
        tokens = list(getattr(ln, "tokens", None) or []) if ln is not None else []

        self.meta_loc_lbl.setText(
            f"line={li}（第 {li + 1} 行）, token={ti}" + (f"（第 {ti + 1} 字）" if ti is not None else "（整行级）")
        )

        # Compute time range, deltas, confidence, manual status
        if ln is not None and ti is not None and 0 <= ti < len(tokens):
            tok = tokens[ti]
            s = _finite_float(getattr(tok, "start", None))
            e = _finite_float(getattr(tok, "end", None))
            conf = _finite_float(getattr(tok, "confidence", 1.0))
            manual = bool(getattr(tok, "manual", False))

            self.meta_time_lbl.setText(f"{_format_sec(s)}  →  {_format_sec(e)}")

            deltas: list[str] = []
            if s is not None and e is not None:
                deltas.append(f"字长 {e - s:+.3f}s")
            if ti > 0:
                p_end = _finite_float(getattr(tokens[ti - 1], "end", None))
                p_start = _finite_float(getattr(tokens[ti - 1], "start", None))
                if s is not None and p_end is not None:
                    deltas.append(f"距前字结束 {s - p_end:+.3f}s")
                elif s is not None and p_start is not None:
                    deltas.append(f"距前字起点 {s - p_start:+.3f}s")
            if ti + 1 < len(tokens):
                n_start = _finite_float(getattr(tokens[ti + 1], "start", None))
                if e is not None and n_start is not None:
                    deltas.append(f"距后字起点 {n_start - e:+.3f}s")
            self.meta_delta_lbl.setText(" · ".join(deltas) if deltas else "无法计算（缺少端点）")

            if conf is not None:
                c_note = f"{conf:.3f}"
                if manual:
                    c_note += "（人工已确认，免除低置信度提示）"
                elif conf < self._threshold:
                    c_note += f"（低于阈值 {self._threshold:.2f}）"
                self.meta_conf_lbl.setText(c_note)
            else:
                self.meta_conf_lbl.setText("未知")
            self.meta_manual_lbl.setText("人工已标记（manual=True）" if manual else "自动打轴（manual=False）")
        else:
            # Line-level issue
            ls = _finite_float(getattr(ln, "start_sec", None)) if ln is not None else None
            le = _finite_float(getattr(ln, "end_sec", None)) if ln is not None else None
            self.meta_time_lbl.setText(f"{_format_sec(ls)}  →  {_format_sec(le)}")
            if ls is not None and le is not None:
                span_txt = f"行时长 {le - ls:+.3f}s"
            else:
                span_txt = "缺少完整行时间"
            if li > 0 and ls is not None:
                prev_e = _finite_float(getattr(lines[li - 1], "end_sec", None))
                if prev_e is not None:
                    span_txt += f" · 距前一行结束 {ls - prev_e:+.3f}s"
            self.meta_delta_lbl.setText(span_txt)
            confs = [_finite_float(getattr(tk, "confidence", None)) for tk in tokens]
            valid_confs = [c for c in confs if c is not None]
            self.meta_conf_lbl.setText(
                f"最低 {min(valid_confs):.2f} / 平均 {sum(valid_confs) / len(valid_confs):.2f}" if valid_confs else "—"
            )
            m_count = sum(1 for tk in tokens if bool(getattr(tk, "manual", False)))
            self.meta_manual_lbl.setText(f"本行人工标记 {m_count} / {len(tokens)} 字")

        # Context lines (previous, current with rich highlight, next)
        if li > 0:
            self.ctx_prev_lbl.setText(f"上一行（第 {li} 行）：{self._line_snippet(li - 1) or '（空行）'}")
        else:
            self.ctx_prev_lbl.setText("上一行：（曲首）")

        if li + 1 < len(lines):
            self.ctx_next_lbl.setText(f"下一行（第 {li + 2} 行）：{self._line_snippet(li + 1) or '（空行）'}")
        else:
            self.ctx_next_lbl.setText("下一行：（曲尾）")

        self.ctx_curr_lbl.setText(self._build_highlighted_line_html(tokens, ti, sev))

        # Neighboring token timestamps
        if tokens:
            center = ti if (ti is not None and 0 <= ti < len(tokens)) else 0
            lo = max(0, center - 2)
            hi = min(len(tokens), center + 3)
            parts: list[str] = []
            for k in range(lo, hi):
                tk = tokens[k]
                ch = str(getattr(tk, "text", "") or "")
                ch_disp = ch if ch.strip() else "␣"
                ts = _finite_float(getattr(tk, "start", None))
                te = _finite_float(getattr(tk, "end", None))
                mark = "▶" if (ti is not None and k == ti) else " "
                parts.append(f"{mark}[{k}]「{ch_disp}」{(_format_sec(ts) if ts is not None else '缺')}–{(_format_sec(te) if te is not None else '缺')}")
            self.ctx_neighbors_lbl.setText("\n".join(parts))
        else:
            self.ctx_neighbors_lbl.setText("")

        self.footer_info_lbl.setText(
            f"将定位至 (line={li}, token={ti}) · 双击列表项或按 Enter 立即定位，关闭返回 None"
        )

    def _build_highlighted_line_html(self, tokens: list[Any], target_idx: int | None, severity: str) -> str:
        t = THEME.tokens
        hi_bg = t.err_bg if severity == "error" else (t.warn_bg if severity == "warn" else t.soft_bg)
        hi_fg = t.err if severity == "error" else (t.warn if severity == "warn" else t.accent)

        def _esc(s: str) -> str:
            return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

        if not tokens:
            return "（空行）"
        chunks: list[str] = []
        for idx, tok in enumerate(tokens):
            ch = str(getattr(tok, "text", "") or "")
            disp = _esc(ch) if ch.strip() else "&nbsp;"
            if target_idx is not None and idx == target_idx:
                chunks.append(
                    f'<span style="background-color:{hi_bg}; color:{hi_fg}; '
                    f'font-weight:700; padding:1px 4px; border-radius:4px;">{disp}</span>'
                )
            else:
                chunks.append(disp)
        return "".join(chunks)


# --------------------------------------------------------------------------- Standalone Demo
if __name__ == "__main__":
    import json
    import sys
    import auto_timing as at

    demo_doc = at.TimedDocument(
        duration_sec=12.0,
        lines=[
            at.TimedLine(
                index=0,
                raw="3 2 1",
                tokens=[
                    at.TimedToken("3", 0.5, 0.5, confidence=0.2),
                    at.TimedToken(" ", 0.5, 0.5, confidence=0.2),
                    at.TimedToken("2", 1.0, 1.0, confidence=0.2),
                    at.TimedToken(" ", 1.0, 1.0, confidence=0.2),
                    at.TimedToken("1", 1.5, 1.5, confidence=0.2),
                ],
            ),
            at.TimedLine(
                index=1,
                raw="夢見鳥の恋ー",
                tokens=[
                    at.TimedToken("夢", 2.0, 2.5, confidence=0.92),
                    at.TimedToken("見", 2.4, 2.9, confidence=0.88),  # overlap
                    at.TimedToken("鳥", 2.9, 3.3, confidence=0.41, manual=False),  # low conf
                    at.TimedToken("の", 3.3, 3.8, confidence=0.30, manual=True),   # manual -> exempt low conf
                    at.TimedToken("恋", 3.8, 3.8, confidence=0.90),  # zero duration
                    at.TimedToken("ー", 3.8, 6.2, confidence=0.95),  # long note -> valid
                ],
            ),
            at.TimedLine(
                index=2,
                raw="ふたりで歌おう",
                tokens=[
                    at.TimedToken("ふ", 5.8, 6.4, confidence=0.91),  # cross-line overlap (chorus)
                    at.TimedToken("た", 6.4, 6.1, confidence=0.91),  # end < start
                    at.TimedToken("り", None, None, confidence=0.0), # missing time
                ],
            ),
            at.TimedLine(
                index=3,
                raw="空へ",
                tokens=[
                    at.TimedToken("空", 11.5, 12.6, confidence=0.9),  # exceeds duration_sec=12.0
                ],
            ),
        ],
    )

    app = QtWidgets.QApplication(sys.argv)
    THEME.apply_to_app()
    dlg = TimingReviewDialog(demo_doc, threshold=0.55)
    accepted = dlg.exec() == int(QtWidgets.QDialog.DialogCode.Accepted)
    print(
        json.dumps(
            {
                "accepted": accepted,
                "location": dlg.location,
                "issue_count": len(dlg.issues),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
