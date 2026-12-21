"""Standalone PySide6 lyric-cue & shot comparison dialog for Utatsumugi (歌紡ぎ) MAD Step 6.

Provides ``CueReviewDialog(project, library, report, parent=None)``:
- Read-only inspection of ``project``, ``library`` (``library.json['shots']``), and ``report``
  (``quality.json`` / ``qc.json``). Never mutates caller dicts or writes any files.
- Left pane: chronological list of ``report['lyric_cues']`` with timestamp, frame, word, tag,
  current shot, precision (``word`` / ``line`` / ``manual``), explicit ``标签命中`` badge,
  user veto action, unmatched-only toggle, tag filter, and keyword search.
- Right pane: current clip status (including lock/track-lock/non-default-speed read-only guards
  and multi-cue-per-clip indicator) + eligible same-tag candidates ranked with character-marked
  shots first and nearby repetitions pushed down, skipping ``vision.skip``, insufficient length,
  and dedicated asset role conflicts.
- Thumbnails lazily cropped from existing storyboard sheets via ``qt_ui.shot_review.resolve_thumbnail_spec``
  with text fallback when caches are absent (no FFmpeg decoding).
- On accept returns ``dialog.replacements`` (``dict[str, str]``, e.g. ``{"c020": "1-153"}``) and
  ``dialog.selected_frame`` (``int | None``). Supports jump-only without replacing shots.
  On cancel/close returns ``{}`` and ``None``.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import math
from pathlib import Path
import re
from typing import Any

from PySide6 import QtCore, QtGui, QtWidgets

from qt_ui.shot_review import (
    THUMB_HEIGHT,
    THUMB_WIDTH,
    resolve_thumbnail_spec,
)
from qt_ui.theme import THEME, apply_windows_backdrop, build_stylesheet, mono_font, qcolor, ui_font
from qt_ui.widgets import GlassCard, PillButton

DEFAULT_FPS = 24000.0 / 1001.0
NEARBY_CLIP_WINDOW = 5
NEARBY_TIME_SEC = 15.0
DEDICATED_ASSET_ROLES = frozenset({"intro", "outro", "at"})

_SHOT_KEY_RE = re.compile(r"^(\d+)-(\d+)$")
_TAG_SPLIT_RE = re.compile(r"[,，、;；\s]+")

PRECISION_LABELS: dict[str, str] = {
    "word": "逐字时刻",
    "line": "行首时刻",
    "manual": "手动指定",
}

FILTER_SPECS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("unmatched", "仅未匹配"),
    ("vetoed", "已否决"),
    ("replaced", "已选替换"),
)


# --------------------------------------------------------------------------- Pure helpers
def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _normalize_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = _TAG_SPLIT_RE.split(raw.strip())
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(item).strip() for item in raw if item is not None]
    else:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        c = p.strip()
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def _shot_sort_key(shot_id: str) -> tuple[int, int, int, str]:
    m = _SHOT_KEY_RE.match(shot_id)
    if m:
        return (0, int(m.group(1)), int(m.group(2)), shot_id)
    return (1, 0, 0, shot_id)


def _format_sec(sec: float | None) -> str:
    if sec is None or not math.isfinite(sec):
        return "--:--.--"
    val = max(0.0, float(sec))
    mins = int(val // 60)
    rem = val - mins * 60
    return f"{mins:02d}:{rem:05.2f}"


def _norm_path_key(path_str: str) -> str:
    s = (path_str or "").strip()
    if not s:
        return ""
    return s.replace("\\", "/").rstrip("/").casefold()


def _parse_asset_time_sec(value: Any) -> float | None:
    text = str(value or "").strip().replace("：", ":")
    if not text:
        return None
    parts = text.split(":")
    if not re.fullmatch(r"(?:\d+:){0,2}\d+(?:\.\d+)?", text):
        return None
    total = 0.0
    for idx, part in enumerate(parts):
        num = _parse_float(part)
        if num is None or (idx > 0 and num >= 60.0):
            return None
        total = total * 60.0 + num
    return total


def _hash_similar(a: str, b: str) -> bool:
    if not a or not b:
        return False
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count() <= 5
    except ValueError:
        return False


def _extract_project_fps(project: dict[str, Any]) -> float:
    fps_raw = project.get("fps")
    if isinstance(fps_raw, dict):
        num = _parse_float(fps_raw.get("num"))
        den = _parse_float(fps_raw.get("den"))
        if num and den and num > 0 and den > 0:
            return num / den
    else:
        val = _parse_float(fps_raw)
        if val and val > 0:
            return val
    return DEFAULT_FPS


def _unwrap_library(library: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(library, dict):
        return {}
    if isinstance(library.get("shots"), dict) and set(library.keys()).issubset({"sources", "shots"}):
        raw = library["shots"]
    else:
        raw = library
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def _extract_videos_and_roles(project: dict[str, Any], default_fps: float) -> list[dict[str, Any]]:
    media = project.get("media")
    raw_videos: Any = None
    if isinstance(media, dict) and isinstance(media.get("videos"), list):
        raw_videos = media.get("videos")
    elif isinstance(project.get("sources"), list):
        raw_videos = project.get("sources")
    if not isinstance(raw_videos, list):
        raw_videos = []

    meta = project.get("metadata") if isinstance(project.get("metadata"), dict) else {}
    raw_assets = meta.get("assets") if isinstance(meta.get("assets"), list) else []

    asset_by_path: dict[str, dict[str, Any]] = {}
    active_assets: list[dict[str, Any]] = []
    for row in raw_assets:
        if not isinstance(row, dict):
            continue
        p_key = _norm_path_key(str(row.get("path") or ""))
        if p_key:
            asset_by_path[p_key] = row
        if str(row.get("role") or "auto").strip().lower() != "skip":
            active_assets.append(row)

    videos: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_videos):
        if isinstance(entry, dict):
            path_str = str(entry.get("path") or "").strip()
            orig_str = str(entry.get("original") or path_str).strip()
            vfps = _parse_float(entry.get("fps"))
            direct_role = str(entry.get("role") or "").strip().lower()
            direct_time = entry.get("time")
        elif isinstance(entry, str):
            path_str = entry.strip()
            orig_str = path_str
            vfps = None
            direct_role = ""
            direct_time = ""
        else:
            path_str = orig_str = ""
            vfps = None
            direct_role = ""
            direct_time = ""

        matched_asset: dict[str, Any] | None = None
        for candidate_path in (orig_str, path_str):
            pk = _norm_path_key(candidate_path)
            if pk and pk in asset_by_path:
                matched_asset = asset_by_path[pk]
                break
        if matched_asset is None:
            if idx < len(raw_assets) and isinstance(raw_assets[idx], dict):
                matched_asset = raw_assets[idx]
            elif idx < len(active_assets):
                matched_asset = active_assets[idx]

        role = direct_role or (str(matched_asset.get("role") or "auto").strip().lower() if matched_asset else "auto")
        time_str = str(direct_time if direct_time else (matched_asset.get("time") or "" if matched_asset else "")).strip()
        videos.append(
            {
                "id": str(entry.get("id") if isinstance(entry, dict) else f"v{idx + 1}") or f"v{idx + 1}",
                "path": path_str,
                "original": orig_str,
                "fps": vfps if (vfps and vfps > 0) else default_fps,
                "role": role or "auto",
                "role_time": _parse_asset_time_sec(time_str),
            }
        )
    return videos


# --------------------------------------------------------------------------- Data records
@dataclass
class _ClipInfo:
    clip_id: str
    track_id: str
    track_index: int
    clip_index: int
    track_clip_count: int
    shot_id: str
    source: int
    start: int
    length: int
    speed: float
    clip_locked: bool
    track_locked: bool
    lyric: str
    note: str

    @property
    def has_non_default_speed(self) -> bool:
        return (not math.isfinite(self.speed)) or self.speed <= 0 or abs(self.speed - 1.0) > 1e-6

    @property
    def readonly_reasons(self) -> list[str]:
        reasons: list[str] = []
        if self.clip_locked:
            reasons.append("片段已锁定")
        if self.track_locked:
            reasons.append(f"轨道 {self.track_id} 已锁定")
        if self.has_non_default_speed:
            spd_txt = f"{self.speed:g}×" if math.isfinite(self.speed) else "无效"
            reasons.append(f"非默认速度（{spd_txt}）")
        return reasons

    @property
    def is_readonly(self) -> bool:
        return bool(self.readonly_reasons)


@dataclass
class _CueEvent:
    event_index: int
    seconds: float
    frame: int
    word: str
    tag: str
    clip_id: str
    orig_shot: str
    orig_matched: bool
    precision: str
    vetoed: bool = False

    @property
    def precision_label(self) -> str:
        return PRECISION_LABELS.get(self.precision, self.precision or "行首时刻")

    @property
    def display_word(self) -> str:
        if self.word:
            return self.word
        return "（手动指定）" if self.precision == "manual" else "（无原词）"


@dataclass
class _ShotInfo:
    shot_id: str
    source: int
    video_path: str
    source_name: str
    fps: float
    start: int | None
    end: int | None
    role: str
    role_time: float | None
    tags: list[str]
    target: bool | None
    manual: bool
    skip: bool
    similarity: float | None
    other_similarity: float | None
    character: str
    visual_hash: str
    has_text: bool
    is_blank: bool

    @property
    def span_frames(self) -> int:
        if self.start is None or self.end is None:
            return 0
        return max(0, self.end - self.start)

    @property
    def duration_sec(self) -> float | None:
        if self.start is None or self.end is None or self.end <= self.start:
            return None
        rate = self.fps if self.fps > 0 else DEFAULT_FPS
        return (self.end - self.start) / rate


@dataclass
class _CandidateEntry:
    shot: _ShotInfo
    use_count: int
    min_clip_distance: int | None
    near_exact: bool
    near_similar: bool
    is_staged_choice: bool

    @property
    def is_nearby_repeat(self) -> bool:
        return self.near_exact or self.near_similar


# --------------------------------------------------------------------------- Thumbnail LRU
class _CueThumbCache:
    """Lazy bounded LRU thumbnail loader delegating crop geometry to ``shot_review.resolve_thumbnail_spec``."""

    MAX_SHEETS = 8
    MAX_PIXMAPS = 256

    def __init__(self) -> None:
        self._sheets: OrderedDict[Path, QtGui.QImage] = OrderedDict()
        self._pixmaps: OrderedDict[tuple[str, str], QtGui.QPixmap | None] = OrderedDict()
        self._missing_sheets: set[Path] = set()

    def get_pixmap(self, video_path: str, shot_key: str) -> QtGui.QPixmap | None:
        cache_key = (video_path, shot_key)
        if cache_key in self._pixmaps:
            self._pixmaps.move_to_end(cache_key)
            return self._pixmaps[cache_key]

        spec = resolve_thumbnail_spec(video_path, shot_key)
        if spec is None:
            self._put_pixmap(cache_key, None)
            return None

        sheet_path, x, y, _page = spec
        if sheet_path in self._missing_sheets:
            self._put_pixmap(cache_key, None)
            return None

        sheet = self._sheets.get(sheet_path)
        if sheet is not None:
            self._sheets.move_to_end(sheet_path)
        else:
            if not sheet_path.is_file():
                self._missing_sheets.add(sheet_path)
                self._put_pixmap(cache_key, None)
                return None
            img = QtGui.QImage(str(sheet_path))
            if img.isNull():
                self._missing_sheets.add(sheet_path)
                self._put_pixmap(cache_key, None)
                return None
            sheet = img
            self._sheets[sheet_path] = sheet
            while len(self._sheets) > self.MAX_SHEETS:
                self._sheets.popitem(last=False)

        if x < 0 or y < 0 or x + THUMB_WIDTH > sheet.width() or y + THUMB_HEIGHT > sheet.height():
            self._put_pixmap(cache_key, None)
            return None

        tile = sheet.copy(x, y, THUMB_WIDTH, THUMB_HEIGHT)
        if tile.isNull():
            self._put_pixmap(cache_key, None)
            return None
        pm = QtGui.QPixmap.fromImage(tile)
        if pm.isNull():
            self._put_pixmap(cache_key, None)
            return None
        self._put_pixmap(cache_key, pm)
        return pm

    def _put_pixmap(self, key: tuple[str, str], pm: QtGui.QPixmap | None) -> None:
        self._pixmaps[key] = pm
        self._pixmaps.move_to_end(key)
        while len(self._pixmaps) > self.MAX_PIXMAPS:
            self._pixmaps.popitem(last=False)


# --------------------------------------------------------------------------- Reusable local chrome
class _FlowLayout(QtWidgets.QLayout):
    """Compact wrapping layout so filter pills never clip at 125% scaling."""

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
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QtWidgets.QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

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
        x = eff.x()
        y = eff.y()
        line_h = 0
        sp = max(0, self.spacing())
        for item in self._items:
            w = item.widget()
            if w is not None and not w.isVisibleTo(self.parentWidget()):
                continue
            sz = item.sizeHint()
            nxt_x = x + sz.width() + sp
            if nxt_x - sp > eff.right() and line_h > 0:
                x = eff.x()
                y += line_h + sp
                nxt_x = x + sz.width() + sp
                line_h = 0
            if not test_only:
                item.setGeometry(QtCore.QRect(QtCore.QPoint(x, y), sz))
            x = nxt_x
            line_h = max(line_h, sz.height())
        return y + line_h - rect.y() + m.bottom()


class _BadgePill(QtWidgets.QLabel):
    """Dialog-owned status pill restyled safely without leaking THEME.changed connections."""

    def __init__(self, text: str = "", tone: str = "info", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._tone = tone
        self.setObjectName("CueBadgePill")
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
            f"#CueBadgePill {{ background-color: {bg}; color: {fg}; border-radius: 10px; "
            f"padding: 3px 10px; font-size: 8.5pt; font-weight: 600; }}"
        )


class _HintBadge(QtWidgets.QLabel):
    """Dialog-owned '!' hover hint icon safely restyled via dialog lifecycle."""

    def __init__(self, tip: str, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__("!", parent)
        self._tip = tip
        self._hovered = False
        self.setObjectName("CueHintBadge")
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
            f"#CueHintBadge {{ background-color: {bg}; color: {fg}; border: 1px solid {t.border_subtle}; "
            f"border-radius: 9px; font-size: 8pt; font-weight: 700; padding: 0px; }}"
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


# --------------------------------------------------------------------------- Models & Delegates
class _CueListModel(QtCore.QAbstractListModel):
    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._events: list[_CueEvent] = []

    def rowCount(self, parent: QtCore.QModelIndex = QtCore.QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._events)

    def data(self, index: QtCore.QModelIndex, role: int = QtCore.Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._events)):
            return None
        ev = self._events[index.row()]
        if role == QtCore.Qt.ItemDataRole.UserRole:
            return ev
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return f"{_format_sec(ev.seconds)} {ev.display_word} -> {ev.tag}"
        return None

    def set_events(self, events: list[_CueEvent]) -> None:
        self.beginResetModel()
        self._events = list(events)
        self.endResetModel()

    def event_at(self, row: int) -> _CueEvent | None:
        if 0 <= row < len(self._events):
            return self._events[row]
        return None

    def row_of_event_index(self, event_index: int) -> int:
        for i, ev in enumerate(self._events):
            if ev.event_index == event_index:
                return i
        return -1

    def notify_all_changed(self) -> None:
        if self._events:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._events) - 1, 0))


class _CueItemDelegate(QtWidgets.QStyledItemDelegate):
    ROW_HEIGHT = 76

    def __init__(self, owner: "CueReviewDialog", parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._owner = owner

    def sizeHint(self, _option: QtWidgets.QStyleOptionViewItem, _index: QtCore.QModelIndex) -> QtCore.QSize:
        return QtCore.QSize(260, self.ROW_HEIGHT)

    def paint(
        self,
        painter: QtGui.QPainter,
        option: QtWidgets.QStyleOptionViewItem,
        index: QtCore.QModelIndex,
    ) -> None:
        ev: _CueEvent | None = index.data(QtCore.Qt.ItemDataRole.UserRole)
        if ev is None:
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

        status_text, status_tone = self._owner._event_status_summary(ev)
        staged_shot = self._owner._staged_replacements.get(ev.clip_id)
        clip = self._owner._clips.get(ev.clip_id)
        is_ro = (clip is None) or clip.is_readonly
        sibling_count = self._owner._clip_event_counts.get(ev.clip_id, 1)

        pad_x = card.left() + 10
        right_edge = card.right() - 10

        # Top row: timestamp (mono) + precision pill + status pill on right
        top_y = card.top() + 8
        badge_bg_map = {
            "ok": (t.ok_bg, t.ok),
            "warn": (t.warn_bg, t.warn),
            "err": (t.err_bg, t.err),
            "info": (t.soft_bg, t.soft_fg),
            "muted": (t.surface_input, t.ink_muted),
        }
        s_bg, s_fg = badge_bg_map.get(status_tone, (t.soft_bg, t.soft_fg))
        f_pill = ui_font(8, bold=True)
        fm_pill = QtGui.QFontMetrics(f_pill)
        s_w = fm_pill.horizontalAdvance(status_text) + 14
        s_rect = QtCore.QRectF(right_edge - s_w, top_y, s_w, 19)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(qcolor(s_bg))
        painter.drawRoundedRect(s_rect, 9.0, 9.0)
        painter.setFont(f_pill)
        painter.setPen(qcolor(s_fg))
        painter.drawText(s_rect, QtCore.Qt.AlignmentFlag.AlignCenter, status_text)

        # Left side of top row: time + frame + precision tag
        f_mono = mono_font(9)
        f_mono.setWeight(QtGui.QFont.Weight.DemiBold)
        painter.setFont(f_mono)
        painter.setPen(qcolor(t.ink_primary))
        time_str = f"{_format_sec(ev.seconds)} (F{ev.frame})"
        fm_mono = QtGui.QFontMetrics(f_mono)
        time_w = min(fm_mono.horizontalAdvance(time_str) + 4, int(s_rect.left() - pad_x - 6))
        painter.drawText(
            QtCore.QRectF(pad_x, top_y, max(0, time_w), 19),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_mono.elidedText(time_str, QtCore.Qt.TextElideMode.ElideRight, max(0, time_w)),
        )

        prec_x = pad_x + time_w + 6
        prec_txt = ev.precision_label
        prec_w = fm_pill.horizontalAdvance(prec_txt) + 12
        if prec_x + prec_w < s_rect.left() - 4:
            p_rect = QtCore.QRectF(prec_x, top_y, prec_w, 19)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(qcolor(t.surface_input))
            painter.drawRoundedRect(p_rect, 8.5, 8.5)
            painter.setFont(f_pill)
            painter.setPen(qcolor(t.ink_muted))
            painter.drawText(p_rect, QtCore.Qt.AlignmentFlag.AlignCenter, prec_txt)

        # Middle row: word -> tag
        mid_y = top_y + 23
        f_main = ui_font(9, bold=True)
        fm_main = QtGui.QFontMetrics(f_main)
        painter.setFont(f_main)
        painter.setPen(qcolor(t.ink_primary))
        tag_disp = ev.tag if ev.tag else "无标签"
        cue_line = f"「{ev.display_word}」 → {tag_disp}"
        avail_w = max(20, right_edge - pad_x)
        painter.drawText(
            QtCore.QRectF(pad_x, mid_y, avail_w, 19),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_main.elidedText(cue_line, QtCore.Qt.TextElideMode.ElideRight, avail_w),
        )

        # Bottom row: clip + shot (-> replacement) + readonly / multi-event hint
        bot_y = mid_y + 20
        f_sub = ui_font(8, bold=False)
        fm_sub = QtGui.QFontMetrics(f_sub)
        painter.setFont(f_sub)
        parts = [f"片段 {ev.clip_id or '—'}"]
        if staged_shot:
            parts.append(f"镜头 {ev.orig_shot or '—'} → {staged_shot}")
        else:
            parts.append(f"镜头 {ev.orig_shot or '—'}")
        if sibling_count > 1:
            parts.append(f"同片段×{sibling_count}")
        if is_ro:
            parts.append("只读")
        sub_text = " · ".join(parts)
        painter.setPen(qcolor(t.accent if staged_shot else t.ink_muted))
        painter.drawText(
            QtCore.QRectF(pad_x, bot_y, avail_w, 17),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_sub.elidedText(sub_text, QtCore.Qt.TextElideMode.ElideRight, avail_w),
        )

        painter.restore()


class _CandidateListModel(QtCore.QAbstractListModel):
    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._items: list[_CandidateEntry] = []

    def rowCount(self, parent: QtCore.QModelIndex = QtCore.QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def data(self, index: QtCore.QModelIndex, role: int = QtCore.Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        entry = self._items[index.row()]
        if role == QtCore.Qt.ItemDataRole.UserRole:
            return entry
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return entry.shot.shot_id
        return None

    def set_items(self, items: list[_CandidateEntry]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def entry_at(self, row: int) -> _CandidateEntry | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def row_of_shot(self, shot_id: str) -> int:
        for i, item in enumerate(self._items):
            if item.shot.shot_id == shot_id:
                return i
        return -1

    def notify_all_changed(self) -> None:
        if self._items:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._items) - 1, 0))


class _CandidateItemDelegate(QtWidgets.QStyledItemDelegate):
    ROW_HEIGHT = 86

    def __init__(self, thumbs: _CueThumbCache, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._thumbs = thumbs

    def sizeHint(self, _option: QtWidgets.QStyleOptionViewItem, _index: QtCore.QModelIndex) -> QtCore.QSize:
        return QtCore.QSize(340, self.ROW_HEIGHT)

    def paint(
        self,
        painter: QtGui.QPainter,
        option: QtWidgets.QStyleOptionViewItem,
        index: QtCore.QModelIndex,
    ) -> None:
        entry: _CandidateEntry | None = index.data(QtCore.Qt.ItemDataRole.UserRole)
        if entry is None:
            return

        shot = entry.shot
        t = THEME.tokens
        painter.save()
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)

        card = option.rect.adjusted(3, 3, -3, -3)
        selected = bool(option.state & QtWidgets.QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QtWidgets.QStyle.StateFlag.State_MouseOver)

        if entry.is_staged_choice:
            bg = qcolor(t.ok_bg)
            border = qcolor(t.ok)
        elif selected:
            bg = qcolor(t.surface_active)
            border = qcolor(t.border_focus)
        elif hovered:
            bg = qcolor(t.surface_hover)
            border = qcolor(t.border_glass)
        else:
            bg = qcolor(t.glass_card)
            border = qcolor(t.border_subtle)

        painter.setBrush(bg)
        painter.setPen(QtGui.QPen(border, 1.5 if (selected or entry.is_staged_choice) else 1.0))
        painter.drawRoundedRect(QtCore.QRectF(card), 10.0, 10.0)

        # Left thumbnail (112x63, 16:9) with graceful text fallback when storyboard cache absent
        tw, th = 112, 63
        tx = card.left() + 8
        ty = card.top() + (card.height() - th) // 2
        trect = QtCore.QRect(tx, ty, tw, th)

        pm = self._thumbs.get_pixmap(shot.video_path, shot.shot_id)
        clip_path = QtGui.QPainterPath()
        clip_path.addRoundedRect(QtCore.QRectF(trect), 7.0, 7.0)
        painter.save()
        painter.setClipPath(clip_path)
        if pm is not None and not pm.isNull():
            painter.drawPixmap(trect, pm)
        else:
            painter.fillRect(trect, qcolor(t.surface_input))
            painter.setFont(mono_font(8))
            painter.setPen(qcolor(t.ink_muted))
            painter.drawText(
                trect.adjusted(4, 4, -4, -4),
                QtCore.Qt.AlignmentFlag.AlignCenter | QtCore.Qt.TextFlag.TextWordWrap,
                f"{shot.shot_id}\n无缩略图",
            )
        painter.restore()
        painter.setPen(QtGui.QPen(qcolor(t.border_subtle), 1.0))
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QtCore.QRectF(trect), 7.0, 7.0)

        # Text region right of thumbnail
        left_x = trect.right() + 10
        right_x = card.right() - 10
        avail_w = max(40, right_x - left_x)

        # Row 1: shot ID + badges (staged / character / nearby repeat)
        y1 = card.top() + 8
        f_id = mono_font(9)
        f_id.setWeight(QtGui.QFont.Weight.Bold)
        fm_id = QtGui.QFontMetrics(f_id)
        painter.setFont(f_id)
        painter.setPen(qcolor(t.ink_primary))
        id_w = fm_id.horizontalAdvance(shot.shot_id) + 4
        painter.drawText(
            QtCore.QRectF(left_x, y1, id_w, 19),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            shot.shot_id,
        )

        # Badges from left to right after shot_id
        pill_x = left_x + id_w + 6
        f_pill = ui_font(8, bold=True)
        fm_pill = QtGui.QFontMetrics(f_pill)
        pills: list[tuple[str, str, str]] = []
        if entry.is_staged_choice:
            pills.append(("已选替换", t.ok_bg, t.ok))
        if shot.target is True:
            char_lbl = shot.character or "主角"
            if shot.manual:
                char_lbl = f"{char_lbl}·人工"
            pills.append((char_lbl, t.ok_bg, t.ok))
        if entry.near_exact:
            dist_txt = f"隔{entry.min_clip_distance}段" if entry.min_clip_distance is not None else "临近"
            pills.append((f"临近重复·{dist_txt}", t.warn_bg, t.warn))
        elif entry.near_similar:
            pills.append(("临近相似", t.warn_bg, t.warn))
        if shot.has_text:
            pills.append(("疑似文字", t.err_bg, t.err))

        for label, bg_hex, fg_hex in pills:
            pw = fm_pill.horizontalAdvance(label) + 12
            if pill_x + pw > right_x:
                break
            pr = QtCore.QRectF(pill_x, y1, pw, 18)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(qcolor(bg_hex))
            painter.drawRoundedRect(pr, 8.5, 8.5)
            painter.setFont(f_pill)
            painter.setPen(qcolor(fg_hex))
            painter.drawText(pr, QtCore.Qt.AlignmentFlag.AlignCenter, label)
            pill_x += pw + 5

        # Row 2: source filename + duration
        y2 = y1 + 22
        f_sub = ui_font(8, bold=False)
        fm_sub = QtGui.QFontMetrics(f_sub)
        painter.setFont(f_sub)
        painter.setPen(qcolor(t.ink_secondary))
        dur_str = f"{shot.duration_sec:.2f}s ({shot.span_frames}帧)" if shot.duration_sec is not None else "时长未知"
        row2 = f"{shot.source_name} · {dur_str}"
        painter.drawText(
            QtCore.QRectF(left_x, y2, avail_w, 18),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_sub.elidedText(row2, QtCore.Qt.TextElideMode.ElideMiddle, avail_w),
        )

        # Row 3: similarity + usage count + tags
        y3 = y2 + 19
        sim_str = f"相似度 {shot.similarity:.3f}" if shot.similarity is not None else "相似度 —"
        use_str = f"已用 {entry.use_count} 次" if entry.use_count > 0 else "未使用"
        tag_str = " / ".join(shot.tags[:4])
        row3_parts = [sim_str, use_str]
        if tag_str:
            row3_parts.append(tag_str)
        row3 = " · ".join(row3_parts)
        painter.setPen(qcolor(t.ink_muted))
        painter.drawText(
            QtCore.QRectF(left_x, y3, avail_w, 17),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_sub.elidedText(row3, QtCore.Qt.TextElideMode.ElideRight, avail_w),
        )

        painter.restore()


# --------------------------------------------------------------------------- Main Dialog
class CueReviewDialog(QtWidgets.QDialog):
    """Lyric-cue to shot comparison & non-destructive replacement staging dialog.

    Parameters
    ----------
    project:
        Read-only ``mad_project.json`` dict (legacy ``timeline.json`` also tolerated).
    library:
        Read-only ``library.json['shots']`` dict.
    report:
        Read-only ``quality.json`` / ``qc.json`` dict containing optional ``lyric_cues``.
    parent:
        Optional parent widget.
    """

    frame_selected = QtCore.Signal(object)

    def __init__(
        self,
        project: dict[str, Any] | None,
        library: dict[str, dict[str, Any]] | None,
        report: dict[str, Any] | None,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("歌词与镜头对照 · 歌紡ぎ")
        self.resize(1220, 740)
        self.setMinimumSize(860, 540)

        # Public outputs populated on accept() / cleared on reject()
        self.replacements: dict[str, str] = {}
        self.selected_frame: int | None = None

        proj = project if isinstance(project, dict) else {}
        rep = report if isinstance(report, dict) else {}
        raw_lib = _unwrap_library(library)

        self._fps: float = _extract_project_fps(proj)
        self._videos: list[dict[str, Any]] = _extract_videos_and_roles(proj, self._fps)
        self._thumbs = _CueThumbCache()

        # Parse clips & video tracks (read-only snapshot)
        self._clips: dict[str, _ClipInfo] = {}
        self._tracks_clips: list[list[_ClipInfo]] = []
        self._parse_project_clips(proj)

        # Parse shot library (read-only snapshot)
        default_char = ""
        vmeta = (proj.get("metadata") or {}).get("vision") if isinstance(proj.get("metadata"), dict) else None
        if isinstance(vmeta, dict):
            default_char = str(vmeta.get("character") or "").strip()
        self._shots: dict[str, _ShotInfo] = {}
        self._parse_library(raw_lib, default_char)

        # Parse lyric_cues sorted chronologically
        self._events: list[_CueEvent] = []
        self._clip_event_counts: dict[str, int] = {}
        self._clip_events: dict[str, list[_CueEvent]] = {}
        self._parse_events(rep)

        # Working session state (never mutates caller inputs)
        self._staged_replacements: dict[str, str] = {}  # clip_id -> new_shot_id
        self._undo_stack: list[dict[str, str]] = []
        self._filter_mode: str = "all"
        self._tag_filter: str = ""
        self._current_event: _CueEvent | None = None
        self._current_candidates: list[_CandidateEntry] = []
        self._last_excluded_summary: dict[str, int] = {}

        # Theme & widget registries
        self._theme_connected: bool = False
        self._owns_local_qss: bool = False
        self._themed_badges: list[_BadgePill] = []
        self._themed_hints: list[_HintBadge] = []

        self._build_ui()
        self._apply_theme_styles()
        THEME.changed.connect(self._on_theme_changed)
        self._theme_connected = True

        self._refresh_event_list(preserve_event_index=None)

    # ------------------------------------------------------------------ Parsing
    def _parse_project_clips(self, proj: dict[str, Any]) -> None:
        raw_tracks: list[tuple[str, bool, list[Any]]] = []
        tracks = proj.get("tracks")
        if isinstance(tracks, dict) and isinstance(tracks.get("video"), list):
            for idx, tr in enumerate(tracks["video"]):
                if not isinstance(tr, dict):
                    continue
                tid = str(tr.get("id") or f"V{idx + 1}")
                tlocked = bool(tr.get("locked", False))
                clips = tr.get("clips") if isinstance(tr.get("clips"), list) else []
                raw_tracks.append((tid, tlocked, clips))
        elif isinstance(proj.get("cuts"), list):
            raw_tracks.append(("V1", False, proj["cuts"]))

        for t_idx, (tid, tlocked, raw_clips) in enumerate(raw_tracks):
            sorted_raw = sorted(
                [c for c in raw_clips if isinstance(c, dict)],
                key=lambda c: (_parse_int(c.get("start")) or 0),
            )
            track_list: list[_ClipInfo] = []
            total = len(sorted_raw)
            for c_idx, c in enumerate(sorted_raw):
                cid = str(c.get("id") or f"c{c_idx + 1:03d}")
                src = _parse_int(c.get("source"))
                speed_val = _parse_float(c.get("speed"))
                if speed_val is None:
                    speed_val = 1.0
                info = _ClipInfo(
                    clip_id=cid,
                    track_id=tid,
                    track_index=t_idx,
                    clip_index=c_idx,
                    track_clip_count=total,
                    shot_id=str(c.get("shot") or "").strip(),
                    source=src if src is not None else -1,
                    start=max(0, _parse_int(c.get("start")) or 0),
                    length=max(1, _parse_int(c.get("length")) or 1),
                    speed=speed_val,
                    clip_locked=bool(c.get("locked", False)),
                    track_locked=tlocked,
                    lyric=str(c.get("lyric") or "").strip(),
                    note=str(c.get("note") or "").strip(),
                )
                self._clips[cid] = info
                track_list.append(info)
            self._tracks_clips.append(track_list)

    def _parse_library(self, raw_lib: dict[str, dict[str, Any]], default_char: str) -> None:
        for shot_id in sorted(raw_lib.keys(), key=_shot_sort_key):
            raw = raw_lib[shot_id]
            src_idx = _parse_int(raw.get("source"))
            if src_idx is None:
                m = _SHOT_KEY_RE.match(shot_id)
                src_idx = (int(m.group(1)) - 1) if m else -1
            video = self._videos[src_idx] if 0 <= src_idx < len(self._videos) else None
            vpath = video["path"] if video else ""
            orig = (video["original"] or video["path"]) if video else ""
            if orig:
                sname = Path(orig).name or orig
            elif src_idx >= 0:
                sname = f"素材 #{src_idx + 1}"
            else:
                sname = "未知素材"

            vision = raw.get("vision") if isinstance(raw.get("vision"), dict) else {}
            raw_target = vision.get("target")
            target = raw_target if isinstance(raw_target, bool) else None
            self._shots[shot_id] = _ShotInfo(
                shot_id=shot_id,
                source=src_idx,
                video_path=vpath,
                source_name=sname,
                fps=video["fps"] if video else self._fps,
                start=_parse_int(raw.get("start")),
                end=_parse_int(raw.get("end")),
                role=video["role"] if video else "auto",
                role_time=video["role_time"] if video else None,
                tags=_normalize_tags(vision.get("tags")),
                target=target,
                manual=bool(vision.get("manual", False)),
                skip=bool(vision.get("skip", False)),
                similarity=_parse_float(vision.get("similarity")),
                other_similarity=_parse_float(vision.get("other_similarity")),
                character=str(vision.get("character") or default_char).strip(),
                visual_hash=str(vision.get("hash") or "").strip(),
                has_text=bool(vision.get("text", False)),
                is_blank=bool(vision.get("blank", False)),
            )

    def _parse_events(self, rep: dict[str, Any]) -> None:
        raw_cues = rep.get("lyric_cues")
        if not isinstance(raw_cues, list):
            return
        parsed: list[tuple[float, int, int, _CueEvent]] = []
        for idx, item in enumerate(raw_cues):
            if not isinstance(item, dict):
                continue
            sec = _parse_float(item.get("seconds"))
            frame = _parse_int(item.get("frame"))
            if sec is None and frame is not None:
                sec = max(0.0, frame / self._fps)
            elif frame is None and sec is not None:
                frame = max(0, int(math.floor(sec * self._fps + 1e-7)))
            if sec is None:
                sec = 0.0
            if frame is None:
                frame = 0
            precision = str(item.get("precision") or "line").strip().lower()
            if precision not in ("word", "line", "manual"):
                precision = "line"
            clip_id = str(item.get("clip") or "").strip()
            shot_id = str(item.get("shot") or "").strip()
            if not shot_id and clip_id in self._clips:
                shot_id = self._clips[clip_id].shot_id
            ev = _CueEvent(
                event_index=idx,
                seconds=max(0.0, sec),
                frame=max(0, frame),
                word=str(item.get("word") or "").strip(),
                tag=str(item.get("tag") or "").strip(),
                clip_id=clip_id,
                orig_shot=shot_id,
                orig_matched=bool(item.get("matched", False)),
                precision=precision,
            )
            parsed.append((ev.seconds, ev.frame, idx, ev))

        parsed.sort(key=lambda row: (row[0], row[1], row[2]))
        for order_idx, (_, _, _, ev) in enumerate(parsed):
            ev.event_index = order_idx
            self._events.append(ev)
            if ev.clip_id:
                self._clip_event_counts[ev.clip_id] = self._clip_event_counts.get(ev.clip_id, 0) + 1
                self._clip_events.setdefault(ev.clip_id, []).append(ev)

    # ------------------------------------------------------------------ Candidate logic
    def _effective_clip_shot(self, clip: _ClipInfo) -> str:
        return self._staged_replacements.get(clip.clip_id, clip.shot_id)

    def _effective_shot_usage(self) -> tuple[dict[str, int], dict[str, list[_ClipInfo]]]:
        counts: dict[str, int] = {}
        placements: dict[str, list[_ClipInfo]] = {}
        for tr_clips in self._tracks_clips:
            for c in tr_clips:
                sid = self._effective_clip_shot(c)
                if not sid:
                    continue
                counts[sid] = counts.get(sid, 0) + 1
                placements.setdefault(sid, []).append(c)
        return counts, placements

    def _has_asset_role_conflict(self, cand: _ShotInfo, clip: _ClipInfo) -> bool:
        if cand.role == "skip":
            return True

        clip_video = self._videos[clip.source] if 0 <= clip.source < len(self._videos) else None
        clip_role = clip_video["role"] if clip_video else "auto"

        def _is_designated_slot_for(role: str, role_time: float | None) -> bool:
            if role == "intro":
                return clip.clip_index == 0
            if role == "outro":
                return clip.clip_index == max(0, clip.track_clip_count - 1)
            if role == "at":
                if role_time is not None:
                    c0 = clip.start / self._fps
                    c1 = (clip.start + clip.length) / self._fps
                    return (c0 - 1e-6) <= role_time < (c1 + 1e-6)
                return "指定用途" in clip.note
            return False

        # Candidate comes from a dedicated asset (intro / outro / at)
        if cand.role in DEDICATED_ASSET_ROLES:
            if cand.source != clip.source:
                return True
            if not _is_designated_slot_for(cand.role, cand.role_time):
                return True

        # Clip itself is pinned to a dedicated asset slot: cannot pull from another source
        if clip_role in DEDICATED_ASSET_ROLES:
            clip_role_time = clip_video["role_time"] if clip_video else None
            if _is_designated_slot_for(clip_role, clip_role_time) and cand.source != clip.source:
                return True

        return False

    def _required_source_frames(self, clip: _ClipInfo, cand: _ShotInfo) -> int:
        rate = cand.fps if cand.fps > 0 else self._fps
        speed = clip.speed if (math.isfinite(clip.speed) and clip.speed > 0) else 1.0
        return max(1, int(math.ceil(clip.length * rate * speed / self._fps - 1e-7)))

    def compute_candidates(self, event: _CueEvent) -> tuple[list[_CandidateEntry], dict[str, int]]:
        """Compute eligible, ranked same-tag candidate shots for ``event`` (pure read-only query)."""
        excluded = {"skip": 0, "short": 0, "role": 0, "current": 0}
        tag = event.tag.strip()
        if not tag or not self._shots:
            return [], excluded

        clip = self._clips.get(event.clip_id)
        usage_counts, placements = self._effective_shot_usage()

        # Gather visual hashes of nearby clips on the same video track
        nearby_hashes: list[str] = []
        if clip is not None and 0 <= clip.track_index < len(self._tracks_clips):
            tr_clips = self._tracks_clips[clip.track_index]
            lo = max(0, clip.clip_index - NEARBY_CLIP_WINDOW)
            hi = min(len(tr_clips), clip.clip_index + NEARBY_CLIP_WINDOW + 1)
            for other in tr_clips[lo:hi]:
                if other.clip_id == clip.clip_id:
                    continue
                oshot = self._shots.get(self._effective_clip_shot(other))
                if oshot is not None and oshot.visual_hash:
                    nearby_hashes.append(oshot.visual_hash)

        staged_for_clip = self._staged_replacements.get(event.clip_id)
        orig_clip_shot = clip.shot_id if clip is not None else event.orig_shot

        ranked: list[tuple[tuple[Any, ...], _CandidateEntry]] = []
        for shot in self._shots.values():
            if tag not in shot.tags:
                continue
            if shot.shot_id == orig_clip_shot:
                excluded["current"] += 1
                continue
            if shot.skip:
                excluded["skip"] += 1
                continue
            if clip is not None:
                req_frames = self._required_source_frames(clip, shot)
                if shot.span_frames < req_frames:
                    excluded["short"] += 1
                    continue
                if self._has_asset_role_conflict(shot, clip):
                    excluded["role"] += 1
                    continue
            else:
                # Even without a clip reference, skip shots with no valid frame range or skip role
                if shot.span_frames <= 0:
                    excluded["short"] += 1
                    continue
                if shot.role == "skip" or shot.role in DEDICATED_ASSET_ROLES:
                    excluded["role"] += 1
                    continue

            other_uses = [c for c in placements.get(shot.shot_id, []) if clip is None or c.clip_id != clip.clip_id]
            min_dist: int | None = None
            min_time_gap: float | None = None
            if clip is not None and other_uses:
                same_track_dists = [
                    abs(c.clip_index - clip.clip_index)
                    for c in other_uses
                    if c.track_index == clip.track_index
                ]
                if same_track_dists:
                    min_dist = min(same_track_dists)
                time_gaps = [abs(c.start - clip.start) / self._fps for c in other_uses]
                if time_gaps:
                    min_time_gap = min(time_gaps)

            near_exact = bool(
                (min_dist is not None and min_dist <= NEARBY_CLIP_WINDOW)
                or (min_time_gap is not None and min_time_gap <= NEARBY_TIME_SEC)
            )
            near_similar = bool(shot.visual_hash and any(_hash_similar(shot.visual_hash, h) for h in nearby_hashes))
            use_count = usage_counts.get(shot.shot_id, 0)
            closeness = (1.0 / (min_dist + 0.1)) if min_dist is not None else (
                (1.0 / (min_time_gap + 0.1)) if min_time_gap is not None else 0.0
            )
            is_target = shot.target is True
            sort_key = (
                1 if near_exact else 0,
                1 if near_similar else 0,
                0 if is_target else 1,
                0 if (is_target and shot.manual) else 1,
                len(other_uses),
                closeness,
                1 if (shot.has_text or shot.is_blank) else 0,
                -(shot.similarity if shot.similarity is not None else -1.0),
                _shot_sort_key(shot.shot_id),
            )
            entry = _CandidateEntry(
                shot=shot,
                use_count=use_count,
                min_clip_distance=min_dist,
                near_exact=near_exact,
                near_similar=near_similar,
                is_staged_choice=(staged_for_clip == shot.shot_id),
            )
            ranked.append((sort_key, entry))

        ranked.sort(key=lambda pair: pair[0])
        return [entry for _, entry in ranked], excluded

    # ------------------------------------------------------------------ Event status helpers
    def _event_effective_matched(self, ev: _CueEvent) -> bool:
        staged = self._staged_replacements.get(ev.clip_id)
        if staged:
            sh = self._shots.get(staged)
            return bool(sh is not None and ev.tag and ev.tag in sh.tags)
        if ev.vetoed:
            return False
        return ev.orig_matched

    def _event_status_summary(self, ev: _CueEvent) -> tuple[str, str]:
        staged = self._staged_replacements.get(ev.clip_id)
        if staged:
            sh = self._shots.get(staged)
            if sh is not None and ev.tag and ev.tag in sh.tags:
                return f"将换为 {staged}", "info"
            return f"已选 {staged}", "warn"
        if ev.vetoed:
            return "已否决命中", "err"
        if ev.orig_matched:
            return "标签命中", "ok"
        return "标签未命中", "warn"

    def _matches_event_filters(self, ev: _CueEvent, search_tokens: list[str]) -> bool:
        if self._tag_filter and ev.tag != self._tag_filter:
            return False
        if self._filter_mode == "unmatched":
            if self._event_effective_matched(ev):
                return False
        elif self._filter_mode == "vetoed":
            if not ev.vetoed:
                return False
        elif self._filter_mode == "replaced":
            if ev.clip_id not in self._staged_replacements:
                return False

        if search_tokens:
            staged = self._staged_replacements.get(ev.clip_id, "")
            hay = " ".join(
                filter(
                    None,
                    [ev.tag, ev.word, ev.orig_shot, staged, ev.clip_id, ev.precision, ev.precision_label],
                )
            ).lower()
            if not all(tok in hay for tok in search_tokens):
                return False
        return True

    # ------------------------------------------------------------------ UI construction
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

    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header
        header = QtWidgets.QHBoxLayout()
        header.setSpacing(8)
        title_lbl = QtWidgets.QLabel("歌词与镜头对照", self)
        title_lbl.setProperty("role", "page-title")
        header.addWidget(title_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(
            self._make_hint(
                "对照歌词意象时刻与当前时间线镜头。标注「标签命中」仅表示视觉标签匹配，仍需人工目检画面，可否决并从同标签候选中暂存换镜。\n"
                "同一片段仅保留一个替换，已锁定片段、锁定轨道或变速片段只读；所有换镜在点击「确认」后返回给主界面，不会直接修改工程。\n"
                "支持「仅跳转不换镜」直接定位时间线帧；Ctrl+Z 撤销上一步换镜，Esc 取消。",
                self,
            ),
            0,
            QtCore.Qt.AlignmentFlag.AlignVCenter,
        )
        header.addStretch(1)

        self.summary_badge = self._make_badge("共 0 事件", "info", self)
        self.staged_badge = self._make_badge("暂存 0 处换镜", "muted", self)
        header.addWidget(self.summary_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.staged_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # Filter bar card
        filter_card = GlassCard(parent=self)
        filter_card.body.setSpacing(7)
        if filter_card.layout() is not None:
            filter_card.layout().setContentsMargins(14, 10, 14, 10)

        top_filter = QtWidgets.QHBoxLayout()
        top_filter.setSpacing(8)
        self.search_edit = QtWidgets.QLineEdit(filter_card)
        self.search_edit.setPlaceholderText("按原词、标签、镜头号或片段 ID 搜索…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_filter_changed)
        top_filter.addWidget(self.search_edit, 1)

        self.tag_combo = QtWidgets.QComboBox(filter_card)
        self.tag_combo.setMinimumWidth(140)
        self.tag_combo.addItem("全部标签", "")
        unique_tags = sorted({ev.tag for ev in self._events if ev.tag})
        for tg in unique_tags:
            self.tag_combo.addItem(tg, tg)
        self.tag_combo.currentIndexChanged.connect(self._on_tag_combo_changed)
        top_filter.addWidget(self.tag_combo, 0)

        self.btn_reset_filters = PillButton("重置筛选", variant="ghost", parent=filter_card)
        self.btn_reset_filters.clicked.connect(self.reset_filters)
        self.btn_reset_filters.setVisible(False)
        top_filter.addWidget(self.btn_reset_filters, 0)
        filter_card.body.addLayout(top_filter)

        self._chips_host = QtWidgets.QWidget(filter_card)
        self._chips_host.setObjectName("CueReviewChipsHost")
        self._chips_host.setStyleSheet("#CueReviewChipsHost { background: transparent; }")
        self._chips_layout = _FlowLayout(self._chips_host, spacing=6)
        self.filter_buttons: dict[str, PillButton] = {}
        for mode_key, label in FILTER_SPECS:
            btn = PillButton(label, variant="primary" if mode_key == "all" else "default", parent=self._chips_host)
            btn.clicked.connect(lambda _c=False, mk=mode_key: self.set_filter(mk))
            self.filter_buttons[mode_key] = btn
            self._chips_layout.addWidget(btn)
        filter_card.body.addWidget(self._chips_host)
        root.addWidget(filter_card)

        # Main splitter: Left cues | Right detail + candidates
        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter, 1)

        # Left pane
        left_card = GlassCard("歌词事件", parent=splitter)
        self._attach_card_hint(left_card, "按时间顺序展示 report['lyric_cues']；双击事件可直接定位到时间线帧。")
        self.left_count_lbl = QtWidgets.QLabel("", left_card)
        self.left_count_lbl.setProperty("role", "muted")
        left_card.body.addWidget(self.left_count_lbl)

        self._left_stack = QtWidgets.QStackedWidget(left_card)
        left_card.body.addWidget(self._left_stack, 1)

        self._cue_model = _CueListModel(self)
        self._cue_delegate = _CueItemDelegate(self, self)
        self.cue_list = QtWidgets.QListView(self._left_stack)
        self.cue_list.setModel(self._cue_model)
        self.cue_list.setItemDelegate(self._cue_delegate)
        self.cue_list.setUniformItemSizes(True)
        self.cue_list.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.cue_list.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.cue_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.cue_list.setMouseTracking(True)
        self.cue_list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.cue_list.selectionModel().currentChanged.connect(self._on_cue_selection_changed)
        self.cue_list.doubleClicked.connect(lambda _idx: self.jump_to_current())
        self._left_stack.addWidget(self.cue_list)

        left_empty = QtWidgets.QWidget(self._left_stack)
        le_lay = QtWidgets.QVBoxLayout(left_empty)
        le_lay.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        le_lay.setSpacing(8)
        self.left_empty_title = QtWidgets.QLabel("暂无歌词意象事件", left_empty)
        self.left_empty_title.setProperty("role", "card-title")
        self.left_empty_title.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.left_empty_sub = QtWidgets.QLabel("", left_empty)
        self.left_empty_sub.setProperty("role", "muted")
        self.left_empty_sub.setWordWrap(True)
        self.left_empty_sub.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.left_empty_reset_btn = PillButton("显示全部事件", variant="soft", parent=left_empty)
        self.left_empty_reset_btn.clicked.connect(self.reset_filters)
        le_lay.addWidget(self.left_empty_title)
        le_lay.addWidget(self.left_empty_sub)
        le_lay.addWidget(self.left_empty_reset_btn, 0, QtCore.Qt.AlignmentFlag.AlignCenter)
        self._left_stack.addWidget(left_empty)

        splitter.addWidget(left_card)

        # Right pane
        right_host = QtWidgets.QWidget(splitter)
        right_host.setObjectName("CueReviewRightHost")
        right_host.setStyleSheet("#CueReviewRightHost { background: transparent; }")
        r_lay = QtWidgets.QVBoxLayout(right_host)
        r_lay.setContentsMargins(0, 0, 0, 0)
        r_lay.setSpacing(8)

        # Current event summary card
        self.detail_status_badge = self._make_badge("未选中", "muted", right_host)
        current_card = GlassCard("当前镜头", badge=self.detail_status_badge, parent=right_host)
        self._attach_card_hint(
            current_card,
            "「标签命中」仅代表镜头包含该视觉标签；若实际画面不符，可点击「否决命中」并在下方挑选替代镜头。",
        )
        current_card.body.setSpacing(7)

        top_info = QtWidgets.QHBoxLayout()
        top_info.setSpacing(12)

        self.current_thumb_lbl = QtWidgets.QLabel("无预览", current_card)
        self.current_thumb_lbl.setFixedSize(128, 72)
        self.current_thumb_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.current_thumb_lbl.setWordWrap(True)
        top_info.addWidget(self.current_thumb_lbl, 0, QtCore.Qt.AlignmentFlag.AlignTop)

        meta_col = QtWidgets.QVBoxLayout()
        meta_col.setContentsMargins(0, 0, 0, 0)
        meta_col.setSpacing(4)

        self.detail_headline_lbl = QtWidgets.QLabel("请选择左侧歌词意象事件", current_card)
        self.detail_headline_lbl.setStyleSheet("font-size: 10.5pt; font-weight: 600;")
        self.detail_headline_lbl.setWordWrap(True)
        meta_col.addWidget(self.detail_headline_lbl)

        self.detail_basis_lbl = QtWidgets.QLabel("", current_card)
        self.detail_basis_lbl.setProperty("role", "subtitle")
        self.detail_basis_lbl.setWordWrap(True)
        meta_col.addWidget(self.detail_basis_lbl)

        self.detail_clip_lbl = QtWidgets.QLabel("", current_card)
        self.detail_clip_lbl.setProperty("role", "muted")
        self.detail_clip_lbl.setWordWrap(True)
        meta_col.addWidget(self.detail_clip_lbl)

        top_info.addLayout(meta_col, 1)
        current_card.body.addLayout(top_info)

        # Banner for read-only lock / speed / multi-event notice
        self.notice_lbl = QtWidgets.QLabel("", current_card)
        self.notice_lbl.setWordWrap(True)
        self.notice_lbl.setVisible(False)
        current_card.body.addWidget(self.notice_lbl)

        # Action buttons row for current event
        act_row = QtWidgets.QHBoxLayout()
        act_row.setSpacing(8)
        self.btn_veto = PillButton("否决命中", variant="danger", parent=current_card)
        self.btn_veto.clicked.connect(self._toggle_veto_current)
        act_row.addWidget(self.btn_veto, 0)

        self.btn_revert_clip = PillButton("撤回本片段换镜", variant="soft", parent=current_card)
        self.btn_revert_clip.clicked.connect(self.revert_current_clip)
        act_row.addWidget(self.btn_revert_clip, 0)

        self.btn_jump_only = PillButton("仅跳转不换镜", variant="default", parent=current_card)
        self.btn_jump_only.setToolTip("不返回任何换镜改动，仅以当前事件的帧号确认返回，供主界面跳转定位")
        self.btn_jump_only.clicked.connect(self.jump_to_current)
        act_row.addWidget(self.btn_jump_only, 0)
        act_row.addStretch(1)
        current_card.body.addLayout(act_row)
        r_lay.addWidget(current_card, 0)

        # Candidate list card
        self.cand_count_badge = self._make_badge("0 候选", "muted", right_host)
        cand_card = GlassCard("候选镜头", badge=self.cand_count_badge, parent=right_host)
        self._attach_card_hint(
            cand_card,
            "排序规则：已有角色标记优先，临近重复与相似构图自动排后；自动跳过 vision.skip、长度不足和指定素材用途冲突的镜头。",
        )
        cand_card.body.setSpacing(6)

        self.cand_excluded_lbl = QtWidgets.QLabel("", cand_card)
        self.cand_excluded_lbl.setProperty("role", "muted")
        self.cand_excluded_lbl.setWordWrap(True)
        cand_card.body.addWidget(self.cand_excluded_lbl)

        self._cand_stack = QtWidgets.QStackedWidget(cand_card)
        cand_card.body.addWidget(self._cand_stack, 1)

        self._cand_model = _CandidateListModel(self)
        self._cand_delegate = _CandidateItemDelegate(self._thumbs, self)
        self.candidate_list = QtWidgets.QListView(self._cand_stack)
        self.candidate_list.setModel(self._cand_model)
        self.candidate_list.setItemDelegate(self._cand_delegate)
        self.candidate_list.setUniformItemSizes(True)
        self.candidate_list.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.candidate_list.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.candidate_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.candidate_list.setMouseTracking(True)
        self.candidate_list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.candidate_list.selectionModel().currentChanged.connect(self._on_cand_selection_changed)
        self.candidate_list.doubleClicked.connect(lambda _idx: self.stage_selected_candidate())
        self._cand_stack.addWidget(self.candidate_list)

        cand_empty = QtWidgets.QWidget(self._cand_stack)
        ce_lay = QtWidgets.QVBoxLayout(cand_empty)
        ce_lay.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        ce_lay.setSpacing(6)
        self.cand_empty_title = QtWidgets.QLabel("暂无可用候选镜头", cand_empty)
        self.cand_empty_title.setProperty("role", "card-title")
        self.cand_empty_title.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.cand_empty_sub = QtWidgets.QLabel("", cand_empty)
        self.cand_empty_sub.setProperty("role", "muted")
        self.cand_empty_sub.setWordWrap(True)
        self.cand_empty_sub.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        ce_lay.addWidget(self.cand_empty_title)
        ce_lay.addWidget(self.cand_empty_sub)
        self._cand_stack.addWidget(cand_empty)

        cand_bar = QtWidgets.QHBoxLayout()
        cand_bar.setSpacing(8)
        self.btn_stage_cand = PillButton("暂存替换", variant="primary", parent=cand_card)
        self.btn_stage_cand.clicked.connect(self.stage_selected_candidate)
        cand_bar.addWidget(self.btn_stage_cand, 0)

        self.btn_undo_replace = PillButton("撤销上一步", variant="ghost", parent=cand_card)
        self.btn_undo_replace.clicked.connect(self.undo_replacement)
        self.btn_undo_replace.setEnabled(False)
        cand_bar.addWidget(self.btn_undo_replace, 0)

        self.btn_clear_all = PillButton("撤回全部换镜", variant="ghost", parent=cand_card)
        self.btn_clear_all.clicked.connect(self.clear_all_replacements)
        self.btn_clear_all.setEnabled(False)
        cand_bar.addWidget(self.btn_clear_all, 0)
        cand_bar.addStretch(1)
        cand_card.body.addLayout(cand_bar)

        r_lay.addWidget(cand_card, 1)

        splitter.addWidget(right_host)
        splitter.setStretchFactor(0, 44)
        splitter.setStretchFactor(1, 56)
        splitter.setSizes([510, 670])

        # Footer
        footer = QtWidgets.QHBoxLayout()
        footer.setSpacing(8)
        self.footer_info_lbl = QtWidgets.QLabel("", self)
        self.footer_info_lbl.setProperty("role", "muted")
        self.footer_info_lbl.setWordWrap(True)
        footer.addWidget(self.footer_info_lbl, 1)

        self.btn_cancel = PillButton("取消", variant="ghost", parent=self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_confirm = PillButton("确认", variant="primary", parent=self)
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
        transparent_list = "QListView { background: transparent; border: none; outline: none; padding: 0px; }"
        self.cue_list.setStyleSheet(transparent_list)
        self.candidate_list.setStyleSheet(transparent_list)
        self.current_thumb_lbl.setStyleSheet(
            f"background-color: {t.surface_input}; color: {t.ink_muted}; "
            f"border: 1px solid {t.border_subtle}; border-radius: 8px; font-size: 8.2pt;"
        )
        for badge in self._themed_badges:
            badge.restyle()
        for hint in self._themed_hints:
            hint.restyle()
        self._style_notice_banner()
        self.cue_list.viewport().update()
        self.candidate_list.viewport().update()
        self.update()

    def _style_notice_banner(self) -> None:
        t = THEME.tokens
        tone = self.notice_lbl.property("notice_tone") or "info"
        if tone == "err":
            bg, fg = t.err_bg, t.err
        elif tone == "warn":
            bg, fg = t.warn_bg, t.warn
        else:
            bg, fg = t.soft_bg, t.soft_fg
        self.notice_lbl.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border-radius: 9px; "
            f"padding: 6px 10px; font-size: 8.5pt; font-weight: 500;"
        )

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
        if not in_text and event.matches(QtGui.QKeySequence.StandardKey.Undo):
            self.undo_replacement()
            return
        super().keyPressEvent(event)

    def accept(self) -> None:
        self.replacements = self.collect_replacements()
        self.selected_frame = int(self._current_event.frame) if self._current_event is not None else None
        super().accept()

    def reject(self) -> None:
        self.replacements = {}
        self.selected_frame = None
        super().reject()

    def done(self, result: int) -> None:
        if result != int(QtWidgets.QDialog.DialogCode.Accepted):
            self.replacements = {}
            self.selected_frame = None
        if self._theme_connected:
            try:
                THEME.changed.disconnect(self._on_theme_changed)
            except (RuntimeError, TypeError):
                pass
            self._theme_connected = False
        super().done(result)

    # ------------------------------------------------------------------ Public API
    def collect_replacements(self) -> dict[str, str]:
        """Return a JSON-serializable copy of staged clip->shot replacements."""
        out: dict[str, str] = {}
        for clip_id, shot_id in self._staged_replacements.items():
            clip = self._clips.get(clip_id)
            if clip is None or clip.is_readonly:
                continue
            if shot_id and shot_id != clip.shot_id:
                out[str(clip_id)] = str(shot_id)
        return out

    def visible_events(self) -> list[dict[str, Any]]:
        """Return lightweight summaries of currently visible cue rows."""
        result: list[dict[str, Any]] = []
        for i in range(self._cue_model.rowCount()):
            ev = self._cue_model.event_at(i)
            if ev is not None:
                result.append(
                    {
                        "event_index": ev.event_index,
                        "seconds": ev.seconds,
                        "frame": ev.frame,
                        "word": ev.word,
                        "tag": ev.tag,
                        "clip": ev.clip_id,
                        "shot": ev.orig_shot,
                        "matched": ev.orig_matched,
                        "precision": ev.precision,
                        "vetoed": ev.vetoed,
                    }
                )
        return result

    def visible_candidates(self) -> list[str]:
        """Return shot IDs currently displayed in the right candidate list (in ranked order)."""
        return [entry.shot.shot_id for entry in self._current_candidates]

    def set_filter(self, mode: str) -> None:
        if mode not in self.filter_buttons:
            mode = "all"
        self._filter_mode = mode
        for key, btn in self.filter_buttons.items():
            btn.set_variant("primary" if key == mode else "default")
        cur_idx = self._current_event.event_index if self._current_event is not None else None
        self._refresh_event_list(preserve_event_index=cur_idx)

    def set_only_unmatched(self, enabled: bool) -> None:
        self.set_filter("unmatched" if enabled else "all")

    def set_tag_filter(self, tag: str) -> None:
        target = (tag or "").strip()
        idx = self.tag_combo.findData(target)
        if idx < 0:
            idx = 0
            target = ""
        self._tag_filter = target
        with QtCore.QSignalBlocker(self.tag_combo):
            self.tag_combo.setCurrentIndex(idx)
        cur_idx = self._current_event.event_index if self._current_event is not None else None
        self._refresh_event_list(preserve_event_index=cur_idx)

    def set_search_text(self, text: str) -> None:
        self.search_edit.setText(text)

    def reset_filters(self) -> None:
        self._filter_mode = "all"
        self._tag_filter = ""
        for key, btn in self.filter_buttons.items():
            btn.set_variant("primary" if key == "all" else "default")
        with QtCore.QSignalBlocker(self.search_edit):
            self.search_edit.clear()
        with QtCore.QSignalBlocker(self.tag_combo):
            self.tag_combo.setCurrentIndex(0)
        cur_idx = self._current_event.event_index if self._current_event is not None else None
        self._refresh_event_list(preserve_event_index=cur_idx)

    def select_event(self, row: int) -> bool:
        if not (0 <= row < self._cue_model.rowCount()):
            return False
        idx = self._cue_model.index(row, 0)
        self.cue_list.setCurrentIndex(idx)
        self.cue_list.scrollTo(idx, QtWidgets.QAbstractItemView.ScrollHint.PositionAtCenter)
        return True

    def veto_current(self, vetoed: bool = True) -> bool:
        ev = self._current_event
        if ev is None or not ev.orig_matched:
            return False
        ev.vetoed = bool(vetoed)
        self._cue_model.notify_all_changed()
        self._render_current_event()
        self._update_summary_badges()
        return True

    def stage_replacement(self, clip_id: str, shot_id: str) -> bool:
        """Stage a replacement for ``clip_id`` with ``shot_id`` if clip is editable and shot is eligible."""
        clip = self._clips.get(clip_id)
        if clip is None or clip.is_readonly:
            return False
        shot = self._shots.get(shot_id)
        if shot is None or shot.skip:
            return False
        if shot.span_frames < self._required_source_frames(clip, shot):
            return False
        if self._has_asset_role_conflict(shot, clip):
            return False

        self._push_undo()
        if shot_id == clip.shot_id:
            self._staged_replacements.pop(clip_id, None)
        else:
            self._staged_replacements[clip_id] = shot_id
        self._after_replacement_changed()
        return True

    def stage_selected_candidate(self) -> bool:
        ev = self._current_event
        if ev is None:
            return False
        idx = self.candidate_list.currentIndex()
        if not idx.isValid():
            return False
        entry = self._cand_model.entry_at(idx.row())
        if entry is None:
            return False
        return self.stage_replacement(ev.clip_id, entry.shot.shot_id)

    def revert_current_clip(self) -> bool:
        ev = self._current_event
        if ev is None or ev.clip_id not in self._staged_replacements:
            return False
        self._push_undo()
        self._staged_replacements.pop(ev.clip_id, None)
        self._after_replacement_changed()
        return True

    def undo_replacement(self) -> bool:
        if not self._undo_stack:
            return False
        self._staged_replacements = self._undo_stack.pop()
        self._after_replacement_changed()
        return True

    def clear_all_replacements(self) -> bool:
        if not self._staged_replacements:
            return False
        self._push_undo()
        self._staged_replacements.clear()
        self._after_replacement_changed()
        return True

    def jump_to_current(self) -> None:
        """Accept dialog with jump frame only (returns empty ``replacements``)."""
        if self._current_event is None:
            return
        self.replacements = {}
        self.selected_frame = int(self._current_event.frame)
        QtWidgets.QDialog.accept(self)

    # ------------------------------------------------------------------ Internal slots
    def _push_undo(self) -> None:
        self._undo_stack.append(dict(self._staged_replacements))
        if len(self._undo_stack) > 64:
            self._undo_stack.pop(0)

    def _after_replacement_changed(self) -> None:
        self._cue_model.notify_all_changed()
        self._render_current_event()
        self._update_summary_badges()

    def _on_filter_changed(self, _text: str) -> None:
        cur_idx = self._current_event.event_index if self._current_event is not None else None
        self._refresh_event_list(preserve_event_index=cur_idx)

    def _on_tag_combo_changed(self, _index: int) -> None:
        self._tag_filter = str(self.tag_combo.currentData() or "")
        cur_idx = self._current_event.event_index if self._current_event is not None else None
        self._refresh_event_list(preserve_event_index=cur_idx)

    def _toggle_veto_current(self) -> None:
        ev = self._current_event
        if ev is None:
            return
        self.veto_current(not ev.vetoed)

    def _refresh_event_list(self, preserve_event_index: int | None) -> None:
        tokens = [tok for tok in self.search_edit.text().strip().lower().split() if tok]
        filtered = [ev for ev in self._events if self._matches_event_filters(ev, tokens)]
        self._cue_model.set_events(filtered)

        has_filter = bool(tokens) or bool(self._tag_filter) or self._filter_mode != "all"
        self.btn_reset_filters.setVisible(has_filter)
        self.left_count_lbl.setText(f"显示 {len(filtered)} / {len(self._events)} 条意象事件")

        if not filtered:
            self._left_stack.setCurrentIndex(1)
            if not self._events:
                self.left_empty_title.setText("暂无歌词意象事件")
                self.left_empty_sub.setText(
                    "当前质检报告未包含 lyric_cues（可能是旧工程或未启用歌词意象识别）。"
                )
                self.left_empty_reset_btn.setVisible(False)
            else:
                self.left_empty_title.setText("没有符合筛选条件的事件")
                self.left_empty_sub.setText("可调整关键词、标签过滤或切回「全部」查看全部意象事件。")
                self.left_empty_reset_btn.setVisible(True)
            self._current_event = None
            self._render_current_event()
        else:
            self._left_stack.setCurrentIndex(0)
            target_row = 0
            if preserve_event_index is not None:
                found = self._cue_model.row_of_event_index(preserve_event_index)
                if found >= 0:
                    target_row = found
            idx = self._cue_model.index(target_row, 0)
            self.cue_list.setCurrentIndex(idx)
            self._current_event = self._cue_model.event_at(target_row)
            self._render_current_event()

        self._update_summary_badges()

    def _on_cue_selection_changed(
        self, current: QtCore.QModelIndex, _previous: QtCore.QModelIndex
    ) -> None:
        ev = self._cue_model.event_at(current.row()) if current.isValid() else None
        self._current_event = ev
        self.frame_selected.emit(int(ev.frame) if ev is not None else None)
        self._render_current_event()
        self._update_summary_badges()

    def _on_cand_selection_changed(
        self, _current: QtCore.QModelIndex, _previous: QtCore.QModelIndex
    ) -> None:
        self._update_candidate_buttons()

    def _render_current_event(self) -> None:
        ev = self._current_event
        if ev is None:
            self.detail_status_badge.set_tone("muted", "未选中")
            self.detail_headline_lbl.setText("未选中歌词意象事件")
            self.detail_basis_lbl.setText("请在左侧列表选择一条意象事件查看已用镜头与同标签候选。")
            self.detail_clip_lbl.setText("")
            self.current_thumb_lbl.setPixmap(QtGui.QPixmap())
            self.current_thumb_lbl.setText("无预览")
            self.notice_lbl.setVisible(False)
            self.btn_veto.setEnabled(False)
            self.btn_veto.setText("否决命中")
            self.btn_revert_clip.setEnabled(False)
            self.btn_jump_only.setEnabled(False)
            self._current_candidates = []
            self._cand_model.set_items([])
            self._cand_stack.setCurrentIndex(1)
            self.cand_count_badge.set_tone("muted", "0 候选")
            self.cand_excluded_lbl.setText("")
            self.cand_empty_title.setText("暂无可展示候选")
            self.cand_empty_sub.setText("选择左侧歌词意象事件后，此处将按优先级列出同标签可用镜头。")
            self._update_candidate_buttons()
            return

        clip = self._clips.get(ev.clip_id)
        staged_shot_id = self._staged_replacements.get(ev.clip_id)
        active_shot_id = staged_shot_id or ev.orig_shot
        active_shot = self._shots.get(active_shot_id)

        # Status badge
        s_text, s_tone = self._event_status_summary(ev)
        self.detail_status_badge.set_tone(s_tone, s_text)

        # Thumbnail of active shot (or text fallback)
        pm = self._thumbs.get_pixmap(active_shot.video_path, active_shot.shot_id) if active_shot else None
        if pm is not None and not pm.isNull():
            self.current_thumb_lbl.setText("")
            self.current_thumb_lbl.setPixmap(
                pm.scaled(
                    128,
                    72,
                    QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                )
            )
        else:
            self.current_thumb_lbl.setPixmap(QtGui.QPixmap())
            self.current_thumb_lbl.setText(f"{active_shot_id or '—'}\n无缩略图缓存")

        tag_text = ev.tag if ev.tag else "无意象标签"
        self.detail_headline_lbl.setText(
            f"{_format_sec(ev.seconds)} (F{ev.frame}) · 「{ev.display_word}」 → {tag_text}"
        )

        # Explicit basis text emphasizing tag-hit vs visual confirmation
        orig_shot_info = self._shots.get(ev.orig_shot)
        orig_tags_str = "、".join(orig_shot_info.tags) if (orig_shot_info and orig_shot_info.tags) else "无标签"
        if staged_shot_id:
            basis = (
                f"已暂存换镜：{ev.orig_shot or '—'} → {staged_shot_id} · "
                f"定位依据：{ev.precision_label}（原词「{ev.display_word}」），确认后由主界面应用。"
            )
        elif ev.vetoed:
            basis = (
                f"已否决原标签命中 · 原镜头 {ev.orig_shot or '—'}（标签：{orig_tags_str}）· "
                f"依据：{ev.precision_label}，请在下方选择替换镜头。"
            )
        elif ev.orig_matched:
            basis = (
                f"标签命中（仅标签一致，请目检画面；可点「否决命中」）· "
                f"依据：{ev.precision_label} · 镜头标签：{orig_tags_str}"
            )
        else:
            basis = (
                f"标签未命中 · 依据：{ev.precision_label} · "
                f"当前镜头 {ev.orig_shot or '—'} 标签：{orig_tags_str}"
            )
        self.detail_basis_lbl.setText(basis)

        # Clip metadata line
        if clip is not None:
            clip_dur = clip.length / self._fps
            clip_parts = [
                f"片段 {clip.clip_id}（轨道 {clip.track_id}）",
                f"区间 {_format_sec(clip.start / self._fps)}–{_format_sec((clip.start + clip.length) / self._fps)} ({clip_dur:.2f}s / {clip.length}帧)",
                f"速度 {clip.speed:g}×",
            ]
            if clip.lyric:
                clip_parts.append(f"歌词：{clip.lyric}")
            elif clip.note:
                clip_parts.append(f"备注：{clip.note}")
            self.detail_clip_lbl.setText(" · ".join(clip_parts))
        else:
            self.detail_clip_lbl.setText(f"片段 {ev.clip_id or '未知'}（未在当前时间线找到对应片段，只读）")

        # Read-only and/or multi-event notice banner
        notices: list[str] = []
        notice_tone = "info"
        if clip is None:
            notices.append("只读：时间线中未找到对应片段，仅支持查看与跳转。")
            notice_tone = "err"
        elif clip.is_readonly:
            notices.append(f"只读不可换镜：{'、'.join(clip.readonly_reasons)}（仍支持查看候选与仅跳转定位）。")
            notice_tone = "warn"

        siblings = [s for s in self._clip_events.get(ev.clip_id, []) if s.event_index != ev.event_index]
        if siblings:
            sib_desc = "、".join(f"「{s.display_word}」→{s.tag or '无标签'}" for s in siblings[:4])
            if len(siblings) > 4:
                sib_desc += f" 等 {len(siblings)} 项"
            notices.append(f"同一片段 {ev.clip_id} 共享 {len(siblings) + 1} 个歌词事件（另含 {sib_desc}）；本片段最多保留 1 个换镜替换。")

        if notices:
            self.notice_lbl.setText("\n".join(notices))
            self.notice_lbl.setProperty("notice_tone", notice_tone)
            self.notice_lbl.setVisible(True)
            self._style_notice_banner()
        else:
            self.notice_lbl.setVisible(False)

        # Buttons on current event card
        self.btn_veto.setEnabled(ev.orig_matched)
        if ev.vetoed:
            self.btn_veto.setText("取消否决")
            self.btn_veto.set_variant("soft")
        else:
            self.btn_veto.setText("否决命中")
            self.btn_veto.set_variant("danger")
        self.btn_revert_clip.setEnabled(ev.clip_id in self._staged_replacements)
        self.btn_jump_only.setEnabled(True)

        # Compute and display candidates
        cands, excluded = self.compute_candidates(ev)
        self._current_candidates = cands
        self._last_excluded_summary = excluded
        self._cand_model.set_items(cands)
        self.cand_count_badge.set_tone("ok" if cands else "muted", f"{len(cands)} 候选")

        excl_parts: list[str] = []
        if excluded["skip"]:
            excl_parts.append(f"已跳过标记 {excluded['skip']}")
        if excluded["short"]:
            excl_parts.append(f"长度不足 {excluded['short']}")
        if excluded["role"]:
            excl_parts.append(f"素材用途冲突 {excluded['role']}")
        if excl_parts:
            self.cand_excluded_lbl.setText("自动排除同标签镜头：" + " · ".join(excl_parts))
            self.cand_excluded_lbl.setVisible(True)
        else:
            self.cand_excluded_lbl.setText("")
            self.cand_excluded_lbl.setVisible(False)

        if not cands:
            self._cand_stack.setCurrentIndex(1)
            if not self._shots:
                self.cand_empty_title.setText("镜头库为空")
                self.cand_empty_sub.setText("当前未加载任何镜头库数据，无法检索替换候选。")
            elif not ev.tag:
                self.cand_empty_title.setText("当前事件无意象标签")
                self.cand_empty_sub.setText("该歌词事件缺少 tag 字段，无法按标签匹配候选镜头。")
            else:
                self.cand_empty_title.setText(f"暂无标签「{ev.tag}」的可用替代镜头")
                if excl_parts:
                    self.cand_empty_sub.setText("同标签镜头均因跳过标记、长度不足或素材用途限制被排除。")
                else:
                    self.cand_empty_sub.setText("镜头库中暂无其他包含该标签的镜头。")
        else:
            self._cand_stack.setCurrentIndex(0)
            target_row = 0
            if staged_shot_id:
                found = self._cand_model.row_of_shot(staged_shot_id)
                if found >= 0:
                    target_row = found
            self.candidate_list.setCurrentIndex(self._cand_model.index(target_row, 0))

        self._update_candidate_buttons()

    def _update_candidate_buttons(self) -> None:
        ev = self._current_event
        clip = self._clips.get(ev.clip_id) if ev is not None else None
        editable = clip is not None and not clip.is_readonly
        has_cand_sel = self.candidate_list.currentIndex().isValid() and bool(self._current_candidates)
        self.btn_stage_cand.setEnabled(editable and has_cand_sel)
        self.btn_undo_replace.setEnabled(bool(self._undo_stack))
        self.btn_clear_all.setEnabled(bool(self._staged_replacements))

    def _update_summary_badges(self) -> None:
        total = len(self._events)
        unmatched = sum(1 for ev in self._events if not self._event_effective_matched(ev))
        vetoed = sum(1 for ev in self._events if ev.vetoed)
        staged = len(self.collect_replacements())

        self.summary_badge.set_tone(
            "warn" if unmatched else ("ok" if total else "muted"),
            f"共 {total} 事件 · 未匹配 {unmatched}",
        )
        if staged > 0:
            self.staged_badge.set_tone("info", f"暂存 {staged} 处换镜")
            self.btn_confirm.setText(f"确认换镜 ({staged})")
        else:
            self.staged_badge.set_tone("muted", "暂存 0 处换镜")
            self.btn_confirm.setText("确认跳转" if self._current_event is not None else "确认")

        # Update filter button counts
        counts = {
            "all": total,
            "unmatched": unmatched,
            "vetoed": vetoed,
            "replaced": sum(1 for ev in self._events if ev.clip_id in self._staged_replacements),
        }
        for key, label in FILTER_SPECS:
            self.filter_buttons[key].setText(f"{label} ({counts[key]})")

        if self._current_event is not None:
            self.footer_info_lbl.setText(
                f"当前定位帧：F{self._current_event.frame} ({_format_sec(self._current_event.seconds)}) · "
                f"待返回换镜 {staged} 项（取消不改动原工程）"
            )
        else:
            self.footer_info_lbl.setText("取消或关闭窗口不会修改任何工程或时间线。")


# --------------------------------------------------------------------------- Standalone Demo
def _build_demo_data(tmp_dir: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]]:
    """Build synthetic project, library, report, and storyboard contact sheet for standalone preview."""
    video1 = tmp_dir / "ep01.mp4"
    video2 = tmp_dir / "ep02_intro.mp4"
    video1.write_bytes(b"")
    video2.write_bytes(b"")

    # Generate a synthetic 10x8 storyboard contact sheet for ep01_1.jpg
    sheet = QtGui.QImage(1280, 704, QtGui.QImage.Format.Format_RGB32)
    sheet.fill(QtGui.QColor("#E8F1FC"))
    painter = QtGui.QPainter(sheet)
    palette = ["#2574EA", "#0EA5E9", "#10B981", "#F59E0B", "#8B5CF6", "#EC4899"]
    for slot in range(12):
        x = (slot % 10) * 128
        y = (slot // 10) * 88
        color = QtGui.QColor(palette[slot % len(palette)])
        painter.fillRect(x, y, 128, 72, color)
        painter.setPen(QtGui.QColor("#FFFFFF"))
        painter.drawText(QtCore.QRect(x + 4, y + 4, 120, 64), QtCore.Qt.AlignmentFlag.AlignCenter, f"1-{slot + 1}")
    painter.end()
    sheet.save(str(tmp_dir / "ep01_1.jpg"), "JPG")

    project = {
        "schema": "utatsumugi.timeline.v1",
        "fps": {"num": 24000, "den": 1001},
        "media": {
            "videos": [
                {"id": "v1", "path": str(video1), "original": str(video1), "fps": DEFAULT_FPS},
                {"id": "v2", "path": str(video2), "original": str(video2), "fps": DEFAULT_FPS},
            ]
        },
        "tracks": {
            "video": [
                {
                    "id": "V1",
                    "name": "主视频轨",
                    "locked": False,
                    "muted": False,
                    "clips": [
                        {"id": "c001", "shot": "2-1", "source": 1, "start": 0, "length": 48, "frame": 0, "speed": 1.0, "locked": False, "lyric": "夢見鳥の恋", "note": "指定用途"},
                        {"id": "c002", "shot": "1-1", "source": 0, "start": 48, "length": 48, "frame": 100, "speed": 1.0, "locked": False, "lyric": "木陰で微睡む", "note": "歌词匹配"},
                        {"id": "c003", "shot": "1-2", "source": 0, "start": 96, "length": 60, "frame": 200, "speed": 1.0, "locked": False, "lyric": "蝶が舞う夜空", "note": ""},
                        {"id": "c004", "shot": "1-3", "source": 0, "start": 156, "length": 48, "frame": 300, "speed": 1.0, "locked": True, "lyric": "星を見上げて", "note": "已锁定"},
                        {"id": "c005", "shot": "1-4", "source": 0, "start": 204, "length": 48, "frame": 400, "speed": 1.5, "locked": False, "lyric": "駆け出す背中", "note": "变速片段"},
                    ],
                }
            ]
        },
        "metadata": {
            "assets": [
                {"path": str(video1), "role": "auto", "kind": "video"},
                {"path": str(video2), "role": "intro", "kind": "video"},
            ],
            "vision": {"character": "空门苍", "threshold": 0.88},
        },
    }

    library = {
        "1-1": {"source": 0, "start": 100, "end": 180, "vision": {"tags": ["树荫", "人物"], "target": False, "similarity": 0.72}},
        "1-2": {"source": 0, "start": 200, "end": 280, "vision": {"tags": ["人物", "特写"], "target": False, "similarity": 0.79}},
        "1-3": {"source": 0, "start": 300, "end": 390, "vision": {"tags": ["星空"], "target": True, "similarity": 0.91}},
        "1-4": {"source": 0, "start": 400, "end": 490, "vision": {"tags": ["背影"], "target": False, "similarity": 0.65}},
        "1-5": {"source": 0, "start": 500, "end": 620, "vision": {"tags": ["蝴蝶", "特写"], "target": True, "manual": True, "similarity": 0.94, "character": "空门苍"}},
        "1-6": {"source": 0, "start": 640, "end": 730, "vision": {"tags": ["蝴蝶"], "target": False, "similarity": 0.71}},
        "1-7": {"source": 0, "start": 740, "end": 765, "vision": {"tags": ["蝴蝶"], "target": True, "similarity": 0.93}},  # too short for c003 (60f)
        "1-8": {"source": 0, "start": 800, "end": 900, "vision": {"tags": ["蝴蝶"], "target": True, "skip": True, "similarity": 0.95}},  # skipped
        "1-9": {"source": 0, "start": 920, "end": 1020, "vision": {"tags": ["树荫", "睡眠"], "target": True, "similarity": 0.90, "character": "空门苍"}},
        "2-1": {"source": 1, "start": 0, "end": 120, "vision": {"tags": ["蝴蝶"], "target": True, "similarity": 0.92}},  # intro role
    }

    report = {
        "lyric_cues": [
            {"tag": "树荫", "seconds": 2.1, "frame": 50, "word": "木陰", "precision": "word", "clip": "c002", "shot": "1-1", "matched": True},
            {"tag": "睡眠", "seconds": 2.9, "frame": 70, "word": "微睡む", "precision": "word", "clip": "c002", "shot": "1-1", "matched": False},
            {"tag": "蝴蝶", "seconds": 4.4, "frame": 105, "word": "蝶", "precision": "word", "clip": "c003", "shot": "1-2", "matched": False},
            {"tag": "星空", "seconds": 6.8, "frame": 163, "word": "星", "precision": "line", "clip": "c004", "shot": "1-3", "matched": True},
            {"tag": "背影", "seconds": 8.9, "frame": 213, "word": "", "precision": "manual", "clip": "c005", "shot": "1-4", "matched": True},
        ]
    }
    return project, library, report


if __name__ == "__main__":
    import json
    import sys
    import tempfile

    app = QtWidgets.QApplication(sys.argv)
    THEME.apply_to_app()
    with tempfile.TemporaryDirectory(prefix="utatsumugi_cue_demo_") as tmp:
        demo_project, demo_library, demo_report = _build_demo_data(Path(tmp))
        dlg = CueReviewDialog(demo_project, demo_library, demo_report)
        accepted = dlg.exec() == int(QtWidgets.QDialog.DialogCode.Accepted)
        print(
            json.dumps(
                {
                    "accepted": accepted,
                    "replacements": dlg.replacements,
                    "selected_frame": dlg.selected_frame,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
