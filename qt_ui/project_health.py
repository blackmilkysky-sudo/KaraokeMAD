"""Standalone PySide6 single-song file & output health checker for Utatsumugi (歌紡ぎ) Steps 1 & 7.

Provides ``inspect_manifest(manifest, base_dir)`` and
``ProjectHealthDialog(manifest, base_dir, parent=None)``:
- Strictly read-only inspection of ``workflow_state.ProjectContext.to_dict()`` snapshots
  (including legacy manifests missing newer fields). Only inspects paths declared in the
  manifest; never traverses disks or modifies ``ProjectContext`` or any files.
- Reports ``source_audio``, ``instrumental_audio``, ``vocals_audio``, ``chorus_audio``,
  ``lyrics_file``, ``reference_json``, ``timed_lrc``, ``nicokara_project``,
  ``cue_font_file``, ``mad_project_file``, ``mad_videos.<idx>``, and ``exports.<key>``.
- Distinguishes ``ok``, ``missing``, ``empty``, ``unset``, and ``inaccessible`` statuses
  alongside ``optional`` flags and file sizes.
- Runs path probing asynchronously on a background worker inside the dialog so slow or
  network paths never freeze the UI; safely discards stale results if closed early.
- Supports relative path resolution against ``base_dir``, Windows case/slash canonical
  duplicate detection, duplicate folding, status/keyword filtering, clipboard path copy,
  and staged relinking of missing/broken items with existence & file-category validation
  (output directories are strictly read-only and never replaced).
- On accept returns ``dialog.relinks`` (changed keys only, e.g.
  ``{"source_audio": "...", "exports.karaoke_on": "...", "mad_videos.0": "..."}``).
  On cancel/close returns ``{}``.
"""
from __future__ import annotations

from dataclasses import dataclass
import errno
import os
from pathlib import Path
import stat
import threading
from typing import Any, Callable

from PySide6 import QtCore, QtGui, QtWidgets

from qt_ui.theme import THEME, apply_windows_backdrop, build_stylesheet, mono_font, qcolor, ui_font
from qt_ui.widgets import GlassCard, PillButton

AUDIO_EXTS = frozenset({".flac", ".wav", ".mp3", ".m4a", ".aac", ".ogg", ".wma", ".opus"})
VIDEO_EXTS = frozenset({".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".m2ts"})
IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"})
LYRICS_EXTS = frozenset({".lrc", ".txt", ".kra", ".ass", ".srt"})
TIMED_LRC_EXTS = frozenset({".lrc", ".txt"})
FONT_EXTS = frozenset({".ttf", ".otf", ".ttc"})
JSON_EXTS = frozenset({".json"})
N3_EXTS = frozenset({".n3proj"})
ASS_EXTS = frozenset({".ass", ".ssa"})

CATEGORY_SPECS: dict[str, tuple[str, frozenset[str] | None, str]] = {
    "audio": ("音频文件", AUDIO_EXTS, "音频文件 (*.flac *.wav *.mp3 *.m4a *.aac *.ogg *.wma *.opus)"),
    "lyrics": ("歌词文件", LYRICS_EXTS, "歌词文件 (*.lrc *.txt *.kra *.ass *.srt)"),
    "timed_lrc": ("逐字 LRC 文件", TIMED_LRC_EXTS, "逐字 LRC (*.lrc *.txt)"),
    "json": ("JSON 文件", JSON_EXTS, "JSON 文件 (*.json)"),
    "n3proj": ("NicoKara 工程", N3_EXTS, "NicoKara 工程 (*.n3proj)"),
    "font": ("字体文件", FONT_EXTS, "字体文件 (*.ttf *.otf *.ttc)"),
    "ass": ("ASS 字幕文件", ASS_EXTS, "ASS 字幕 (*.ass *.ssa)"),
    "video": ("视频文件", VIDEO_EXTS, "视频文件 (*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.ts *.m2ts)"),
    "video_or_image": (
        "视频或图片素材",
        VIDEO_EXTS | IMAGE_EXTS,
        "视频与图片 (*.mp4 *.mkv *.mov *.avi *.webm *.m4v *.jpg *.jpeg *.png *.bmp *.webp)",
    ),
    "any_file": ("文件", None, "所有文件 (*.*)"),
}

# Scalar file slots matching workflow_state.ProjectContext.to_dict()
SCALAR_SLOTS: tuple[tuple[str, str, str, bool], ...] = (
    ("source_audio", "原唱音频", "audio", False),
    ("instrumental_audio", "伴奏音频 (Off Vocal)", "audio", True),
    ("vocals_audio", "人声音轨 (Vocals)", "audio", True),
    ("chorus_audio", "和声音轨 (Backing Vocals)", "audio", True),
    ("lyrics_file", "歌词文件", "lyrics", False),
    ("reference_json", "读音校对参考 (JSON)", "json", True),
    ("timed_lrc", "逐字打轴 (Timed LRC)", "timed_lrc", True),
    ("nicokara_project", "NicoKara 工程 (.n3proj)", "n3proj", True),
    ("cue_font_file", "提示点字体文件", "font", True),
    ("mad_project_file", "MAD 剪辑工程", "json", True),
)

EXPORT_META: dict[str, tuple[str, str]] = {
    "karaoke_ass": ("成品 · 逐字 ASS 字幕", "ass"),
    "nico_copy": ("成品 · NicoKara 工程副本", "n3proj"),
    "mad_video": ("成品 · MAD 背景视频", "video"),
    "karaoke_on": ("成品 · On Vocal 视频", "video"),
    "karaoke_off": ("成品 · Off Vocal 视频", "video"),
    "karaoke_chorus": ("成品 · 留和声版视频", "video"),
}

FORBIDDEN_DIR_KEYS = frozenset({"export_dir", "mad_work_dir"})

STATUS_LABELS: dict[str, str] = {
    "ok": "正常",
    "missing": "路径失效",
    "empty": "空文件",
    "unset": "未配置",
    "inaccessible": "无法访问",
    "checking": "检查中",
}
STATUS_TONES: dict[str, str] = {
    "ok": "ok",
    "missing": "err",
    "empty": "warn",
    "unset": "muted",
    "inaccessible": "err",
    "checking": "info",
}

FILTER_SPECS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("issues", "仅异常"),
    ("ok", "正常"),
    ("unset", "未配置"),
    ("relinked", "已暂存重连"),
)


# --------------------------------------------------------------------------- Pure Manifest Inspection
def resolve_manifest_path(raw_path: str, base_dir: str | Path | None) -> str:
    """Resolve a manifest path (supporting relative paths against ``base_dir``) cleanly."""
    text = (raw_path or "").strip()
    if not text:
        return ""
    p = Path(text)
    if not p.is_absolute() and base_dir:
        p = Path(base_dir) / p
    return os.path.abspath(os.path.normpath(str(p)))


def canonical_path_key(path_str: str) -> str:
    if not path_str:
        return ""
    return os.path.normcase(os.path.normpath(path_str))


def format_size(size_bytes: int | None) -> str:
    if size_bytes is None:
        return "—"
    if size_bytes == 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(size_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{size_bytes} B"


def probe_single_file(resolved_path: str) -> tuple[str, int | None]:
    """Check one path without walking directories; returns ``(status, size_bytes)``.

    ``status`` is one of ``"ok"``, ``"missing"``, ``"empty"``, ``"unset"``, ``"inaccessible"``.
    """
    if not resolved_path:
        return "unset", None
    try:
        st = os.stat(resolved_path)
    except (FileNotFoundError, NotADirectoryError):
        return "missing", None
    except PermissionError:
        return "inaccessible", None
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR) or getattr(exc, "winerror", None) in (2, 3):
            return "missing", None
        return "inaccessible", None

    if not stat.S_ISREG(st.st_mode):
        # Directories or special entries are not valid regular asset files
        return ("missing" if stat.S_ISDIR(st.st_mode) else "inaccessible"), None

    # Verify read access (on Windows os.stat can succeed even when read ACL is denied)
    try:
        with open(resolved_path, "rb"):
            pass
    except FileNotFoundError:
        return "missing", None
    except PermissionError:
        return "inaccessible", int(st.st_size)
    except OSError:
        return "inaccessible", int(st.st_size)

    size = int(st.st_size)
    if size <= 0:
        return "empty", 0
    return "ok", size


def extract_manifest_slots(manifest: dict[str, Any] | None, base_dir: str | Path | None) -> list[dict[str, Any]]:
    """Extract all file slots from a ``ProjectContext.to_dict()`` snapshot without touching disk."""
    data = manifest if isinstance(manifest, dict) else {}
    slots: list[dict[str, Any]] = []

    for key, label, category, optional in SCALAR_SLOTS:
        raw_val = data.get(key)
        raw_str = raw_val.strip() if isinstance(raw_val, str) else ""
        resolved = resolve_manifest_path(raw_str, base_dir) if raw_str else ""
        slots.append(
            {
                "key": key,
                "label": label,
                "category": category,
                "optional": optional,
                "raw_path": raw_str,
                "path": resolved,
                "relinkable": True,
            }
        )

    # Background / MAD video materials (list)
    raw_videos = data.get("mad_videos")
    if isinstance(raw_videos, list) and raw_videos:
        for idx, entry in enumerate(raw_videos):
            raw_str = entry.strip() if isinstance(entry, str) else ""
            resolved = resolve_manifest_path(raw_str, base_dir) if raw_str else ""
            slots.append(
                {
                    "key": f"mad_videos.{idx}",
                    "label": f"背景素材 #{idx + 1}",
                    "category": "video_or_image",
                    "optional": True,
                    "raw_path": raw_str,
                    "path": resolved,
                    "relinkable": True,
                }
            )
    else:
        slots.append(
            {
                "key": "mad_videos",
                "label": "背景素材列表",
                "category": "video_or_image",
                "optional": True,
                "raw_path": "",
                "path": "",
                "relinkable": False,
            }
        )

    # Exports dictionary (only string file paths; skip any accidental nested non-string metadata)
    raw_exports = data.get("exports")
    if isinstance(raw_exports, dict) and raw_exports:
        ordered_keys = [k for k in EXPORT_META if k in raw_exports] + [
            k for k in raw_exports if k not in EXPORT_META
        ]
        for sub_key in ordered_keys:
            val = raw_exports.get(sub_key)
            if val is not None and not isinstance(val, str):
                continue
            raw_str = val.strip() if isinstance(val, str) else ""
            resolved = resolve_manifest_path(raw_str, base_dir) if raw_str else ""
            label, category = EXPORT_META.get(sub_key, (f"成品 · {sub_key}", "any_file"))
            slots.append(
                {
                    "key": f"exports.{sub_key}",
                    "label": label,
                    "category": category,
                    "optional": True,
                    "raw_path": raw_str,
                    "path": resolved,
                    "relinkable": True,
                }
            )

    return slots


def inspect_manifest(
    manifest: dict[str, Any] | None,
    base_dir: str | Path | None = None,
    *,
    probe_fn: Callable[[str], tuple[str, int | None]] | None = None,
) -> list[dict[str, Any]]:
    """Inspect all file paths in a read-only ``ProjectContext.to_dict()`` manifest snapshot.

    Only probes paths present in ``manifest`` (never walks the disk). Each returned item
    contains ``key``, ``path``, ``status``, ``size_bytes``, and ``optional`` (plus display
    metadata ``label``, ``category``, ``raw_path``).
    ``status`` is one of ``"ok"``, ``"missing"``, ``"empty"``, ``"unset"``, ``"inaccessible"``.
    """
    prober = probe_fn or probe_single_file
    slots = extract_manifest_slots(manifest, base_dir)
    results: list[dict[str, Any]] = []
    # Deduplicate disk stat calls when multiple keys reference the exact same canonical path
    probe_cache: dict[str, tuple[str, int | None]] = {}
    for slot in slots:
        path_str = slot["path"]
        if not path_str:
            status, size = "unset", None
        else:
            ckey = canonical_path_key(path_str)
            if ckey in probe_cache:
                status, size = probe_cache[ckey]
            else:
                status, size = prober(path_str)
                probe_cache[ckey] = (status, size)
        results.append(
            {
                "key": slot["key"],
                "path": path_str,
                "status": status,
                "size_bytes": size,
                "optional": bool(slot["optional"]),
                "label": slot["label"],
                "category": slot["category"],
                "raw_path": slot["raw_path"],
            }
        )
    return results


def validate_relink_candidate(
    category: str,
    candidate_path: str,
    *,
    probe_fn: Callable[[str], tuple[str, int | None]] | None = None,
) -> tuple[bool, str, str, int | None]:
    """Validate a candidate replacement file for existence, readability, non-empty size, and category.

    Returns ``(ok, error_message, full_path, size_bytes)``.
    """
    raw = (candidate_path or "").strip()
    if not raw:
        return False, "替代文件路径不能为空。", "", None
    full = os.path.abspath(os.path.normpath(raw))
    try:
        if os.path.exists(full):
            full = str(Path(full).resolve())
    except OSError:
        pass

    prober = probe_fn or probe_single_file
    status, size = prober(full)
    if status == "missing":
        return False, f"所选替代文件不存在或为目录：{full}", full, None
    if status == "inaccessible":
        return False, f"所选替代文件无读取权限或无法访问：{full}", full, size
    if status == "empty":
        return False, f"所选替代文件为空文件（0 字节）：{Path(full).name}", full, 0

    cat_name, allowed_exts, _flt = CATEGORY_SPECS.get(category, CATEGORY_SPECS["any_file"])
    if allowed_exts is not None:
        ext = Path(full).suffix.lower()
        if ext not in allowed_exts:
            allowed_txt = " / ".join(sorted(allowed_exts))
            return (
                False,
                f"文件类别不匹配：需要{cat_name}（{allowed_txt}），但选择了「{Path(full).name}」。",
                full,
                size,
            )
    return True, "", full, size


# --------------------------------------------------------------------------- Background Scan Worker
@dataclass
class _HealthRow:
    key: str
    label: str
    category: str
    optional: bool
    relinkable: bool
    orig_raw_path: str
    orig_path: str
    orig_status: str = "checking"
    orig_size: int | None = None
    relink_path: str = ""
    relink_size: int | None = None

    @property
    def active_path(self) -> str:
        return self.relink_path or self.orig_path

    @property
    def active_status(self) -> str:
        return "ok" if self.relink_path else self.orig_status

    @property
    def active_size(self) -> int | None:
        return self.relink_size if self.relink_path else self.orig_size

    @property
    def is_relinked(self) -> bool:
        return bool(self.relink_path)

    @property
    def canonical_key(self) -> str:
        return canonical_path_key(self.active_path)


class _AsyncManifestScanner(QtCore.QObject):
    """Non-blocking background worker so slow/network paths never stall the UI."""

    item_scanned = QtCore.Signal(int, str, str, object)  # (gen, key, status, size_bytes)
    scan_finished = QtCore.Signal(int)

    def __init__(
        self,
        probe_fn: Callable[[str], tuple[str, int | None]] = probe_single_file,
        parent: QtCore.QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._probe_fn = probe_fn
        self._lock = threading.Lock()
        self._closed = False
        self._active_gen = 0
        self._done_event = threading.Event()
        self._done_event.set()
        self._thread: threading.Thread | None = None

    def start_scan(self, generation: int, items: list[tuple[str, str]]) -> None:
        with self._lock:
            if self._closed:
                return
            self._active_gen = generation
            self._done_event.clear()
        th = threading.Thread(
            target=self._run,
            args=(generation, list(items)),
            name="utatsumugi-project-health-scanner",
            daemon=True,
        )
        self._thread = th
        th.start()

    def _run(self, generation: int, items: list[tuple[str, str]]) -> None:
        cache: dict[str, tuple[str, int | None]] = {}
        try:
            for key, path_str in items:
                with self._lock:
                    if self._closed or generation != self._active_gen:
                        return
                if not path_str:
                    status, size = "unset", None
                else:
                    ckey = canonical_path_key(path_str)
                    if ckey in cache:
                        status, size = cache[ckey]
                    else:
                        status, size = self._probe_fn(path_str)
                        cache[ckey] = (status, size)
                with self._lock:
                    if self._closed or generation != self._active_gen:
                        return
                try:
                    self.item_scanned.emit(generation, key, status, size)
                except RuntimeError:
                    return
            with self._lock:
                if self._closed or generation != self._active_gen:
                    return
            try:
                self.scan_finished.emit(generation)
            except RuntimeError:
                return
        finally:
            with self._lock:
                if generation == self._active_gen or self._closed:
                    self._done_event.set()

    def wait_done(self, timeout: float = 5.0) -> bool:
        return self._done_event.wait(timeout=timeout)

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._active_gen += 1
            self._done_event.set()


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


class _SafeToggleSwitch(QtWidgets.QWidget):
    """Dialog-owned pill toggle switch (no square QCheckBox, no leaked THEME.changed lambda)."""

    toggled = QtCore.Signal(bool)

    def __init__(self, checked: bool = False, label: str = "", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._checked = bool(checked)
        self._pos = 1.0 if self._checked else 0.0
        self._anim = QtCore.QVariantAnimation(self)
        self._anim.setDuration(150)
        self._anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_val)

        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(8)
        self._track = _SafeSwitchTrack(self)
        lay.addWidget(self._track, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        if label:
            lbl = QtWidgets.QLabel(label, self)
            lbl.setStyleSheet("font-weight: 500;")
            lay.addWidget(lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)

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

    def _on_val(self, val: float) -> None:
        self._pos = float(val)
        self._track.update()

    def restyle(self) -> None:
        self._track.update()

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self.isEnabled():
            self.setChecked(not self._checked, animate=True)
        super().mouseReleaseEvent(event)


class _SafeSwitchTrack(QtWidgets.QWidget):
    def __init__(self, owner: _SafeToggleSwitch) -> None:
        super().__init__(owner)
        self._owner = owner
        self.setFixedSize(38, 22)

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
        p.drawRoundedRect(QtCore.QRectF(0.5, 0.5, 37.0, 21.0), 10.5, 10.5)
        thumb_x = 3.0 + frac * 16.0
        p.setBrush(QtGui.QColor("#FFFFFF"))
        p.drawEllipse(QtCore.QRectF(thumb_x, 3.0, 16.0, 16.0))
        p.end()


# --------------------------------------------------------------------------- Virtual Model & Delegate
@dataclass
class _DisplayEntry:
    primary: _HealthRow
    shared_keys: list[str]
    collapsed_group: list[_HealthRow]


class _HealthListModel(QtCore.QAbstractListModel):
    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._entries: list[_DisplayEntry] = []

    def rowCount(self, parent: QtCore.QModelIndex = QtCore.QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._entries)

    def data(self, index: QtCore.QModelIndex, role: int = QtCore.Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._entries)):
            return None
        entry = self._entries[index.row()]
        if role == QtCore.Qt.ItemDataRole.UserRole:
            return entry
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return f"{entry.primary.label} ({entry.primary.key})"
        return None

    def set_entries(self, entries: list[_DisplayEntry]) -> None:
        self.beginResetModel()
        self._entries = list(entries)
        self.endResetModel()

    def entry_at(self, row: int) -> _DisplayEntry | None:
        return self._entries[row] if 0 <= row < len(self._entries) else None

    def row_of_key(self, key: str) -> int:
        for i, entry in enumerate(self._entries):
            if entry.primary.key == key or key in entry.shared_keys:
                return i
        return -1

    def notify_all(self) -> None:
        if self._entries:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._entries) - 1, 0))


class _HealthItemDelegate(QtWidgets.QStyledItemDelegate):
    ROW_HEIGHT = 76

    def sizeHint(self, _option: QtWidgets.QStyleOptionViewItem, _index: QtCore.QModelIndex) -> QtCore.QSize:
        return QtCore.QSize(360, self.ROW_HEIGHT)

    def paint(
        self,
        painter: QtGui.QPainter,
        option: QtWidgets.QStyleOptionViewItem,
        index: QtCore.QModelIndex,
    ) -> None:
        entry: _DisplayEntry | None = index.data(QtCore.Qt.ItemDataRole.UserRole)
        if entry is None:
            return

        row = entry.primary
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

        status = row.active_status
        tone = "info" if row.is_relinked else STATUS_TONES.get(status, "muted")
        palette = {
            "ok": (t.ok_bg, t.ok),
            "warn": (t.warn_bg, t.warn),
            "err": (t.err_bg, t.err),
            "info": (t.soft_bg, t.soft_fg),
            "muted": (t.surface_input, t.ink_muted),
        }
        s_bg, s_fg = palette.get(tone, (t.soft_bg, t.soft_fg))

        # Left status accent bar
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(qcolor(s_fg))
        painter.drawRoundedRect(QtCore.QRectF(card.left() + 5, card.top() + 8, 4.0, card.height() - 16), 2.0, 2.0)

        left_x = card.left() + 15
        right_x = card.right() - 10
        top_y = card.top() + 7

        # Right status pill
        f_pill = ui_font(8, bold=True)
        fm_pill = QtGui.QFontMetrics(f_pill)
        s_text = "已暂存重连" if row.is_relinked else STATUS_LABELS.get(status, status)
        sw = fm_pill.horizontalAdvance(s_text) + 14
        s_rect = QtCore.QRectF(right_x - sw, top_y, sw, 19)
        painter.setBrush(qcolor(s_bg))
        painter.drawRoundedRect(s_rect, 9.0, 9.0)
        painter.setFont(f_pill)
        painter.setPen(qcolor(s_fg))
        painter.drawText(s_rect, QtCore.Qt.AlignmentFlag.AlignCenter, s_text)

        # Optional / multi-ref pills left of status pill
        badge_cursor = s_rect.left() - 5
        extra_pills: list[tuple[str, str, str]] = []
        if len(entry.shared_keys) > 1:
            extra_pills.append((f"多处引用 ×{len(entry.shared_keys)}", t.soft_bg, t.soft_fg))
        if row.optional:
            extra_pills.append(("可选", t.surface_input, t.ink_muted))
        else:
            extra_pills.append(("必需", t.soft_bg, t.soft_fg))

        for txt, b_hex, f_hex in extra_pills:
            pw = fm_pill.horizontalAdvance(txt) + 12
            if badge_cursor - pw < left_x + 110:
                break
            pr = QtCore.QRectF(badge_cursor - pw, top_y, pw, 19)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(qcolor(b_hex))
            painter.drawRoundedRect(pr, 9.0, 9.0)
            painter.setFont(f_pill)
            painter.setPen(qcolor(f_hex))
            painter.drawText(pr, QtCore.Qt.AlignmentFlag.AlignCenter, txt)
            badge_cursor = pr.left() - 5

        # Top-left: Label + manifest key
        f_title = ui_font(9, bold=True)
        fm_title = QtGui.QFontMetrics(f_title)
        title_str = f"{row.label}  ({row.key})" if len(entry.collapsed_group) <= 1 else f"{row.label} 等 {len(entry.collapsed_group)} 项"
        title_w = max(20, int(badge_cursor - left_x - 4))
        painter.setFont(f_title)
        painter.setPen(qcolor(t.ink_primary))
        painter.drawText(
            QtCore.QRectF(left_x, top_y, title_w, 20),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_title.elidedText(title_str, QtCore.Qt.TextElideMode.ElideRight, title_w),
        )

        # Middle row: filename + size
        avail_w = max(20, right_x - left_x)
        mid_y = top_y + 23
        f_sub = ui_font(8, bold=False)
        fm_sub = QtGui.QFontMetrics(f_sub)
        if row.active_path:
            p = Path(row.active_path)
            name_part = p.name or row.active_path
            size_part = format_size(row.active_size)
            row2 = f"{name_part} · {size_part}"
            col2 = t.accent if row.is_relinked else t.ink_secondary
        else:
            row2 = "未配置路径（可选项）" if row.optional else "未配置路径"
            col2 = t.ink_muted
        painter.setFont(f_sub)
        painter.setPen(qcolor(col2))
        painter.drawText(
            QtCore.QRectF(left_x, mid_y, avail_w, 18),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_sub.elidedText(row2, QtCore.Qt.TextElideMode.ElideMiddle, avail_w),
        )

        # Bottom row: full directory / path
        bot_y = mid_y + 20
        f_mono = mono_font(8)
        fm_mono = QtGui.QFontMetrics(f_mono)
        painter.setFont(f_mono)
        painter.setPen(qcolor(t.ink_muted))
        dir_txt = row.active_path if row.active_path else "—"
        painter.drawText(
            QtCore.QRectF(left_x, bot_y, avail_w, 17),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_mono.elidedText(dir_txt, QtCore.Qt.TextElideMode.ElideMiddle, avail_w),
        )

        painter.restore()


# --------------------------------------------------------------------------- Main Dialog
class ProjectHealthDialog(QtWidgets.QDialog):
    """Single-song manifest file & output health checker with non-destructive relink staging.

    Parameters
    ----------
    manifest:
        Read-only ``workflow_state.ProjectContext.to_dict()`` snapshot dict. Never mutated.
    base_dir:
        Base project directory used to resolve relative paths in ``manifest``.
    parent:
        Optional parent widget.
    probe_fn:
        Optional custom probe function ``(path) -> (status, size_bytes)`` (primarily for tests).
    """

    scan_completed = QtCore.Signal()

    def __init__(
        self,
        manifest: dict[str, Any] | None,
        base_dir: str | Path | None = None,
        parent: QtWidgets.QWidget | None = None,
        *,
        probe_fn: Callable[[str], tuple[str, int | None]] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("文件检查与重连 · 歌紡ぎ")
        self.resize(1220, 740)
        self.setMinimumSize(860, 540)

        # Public output: dict of changed fields on accept(), {} on cancel/close
        self.relinks: dict[str, str] = {}

        self._base_dir: str = str(base_dir) if base_dir is not None else ""
        self._probe_fn = probe_fn or probe_single_file
        self._manifest_title: str = str((manifest or {}).get("song_title") or "单曲工程") if isinstance(manifest, dict) else "单曲工程"
        self._export_dir_readonly: str = (
            resolve_manifest_path(str(manifest.get("export_dir") or ""), self._base_dir)
            if isinstance(manifest, dict) and isinstance(manifest.get("export_dir"), str) and manifest.get("export_dir").strip()
            else ""
        )
        self._mad_work_dir_readonly: str = (
            resolve_manifest_path(str(manifest.get("mad_work_dir") or ""), self._base_dir)
            if isinstance(manifest, dict) and isinstance(manifest.get("mad_work_dir"), str) and manifest.get("mad_work_dir").strip()
            else ""
        )

        # Build working rows purely from manifest (no disk I/O yet)
        slots = extract_manifest_slots(manifest, self._base_dir)
        self._rows: list[_HealthRow] = [
            _HealthRow(
                key=s["key"],
                label=s["label"],
                category=s["category"],
                optional=bool(s["optional"]),
                relinkable=bool(s["relinkable"]),
                orig_raw_path=s["raw_path"],
                orig_path=s["path"],
                orig_status="unset" if not s["path"] else "checking",
                orig_size=None,
            )
            for s in slots
        ]
        self._row_map: dict[str, _HealthRow] = {r.key: r for r in self._rows}

        self._filter_mode: str = "all"
        self._collapse_duplicates: bool = False
        self._current_entry: _DisplayEntry | None = None
        self._scan_gen: int = 0
        self._scanning: bool = False
        self._dialog_closed: bool = False

        self._scanner = _AsyncManifestScanner(probe_fn=self._probe_fn, parent=self)
        self._scanner.item_scanned.connect(self._on_item_scanned)
        self._scanner.scan_finished.connect(self._on_scan_finished)

        # Theme & widget registries
        self._theme_connected: bool = False
        self._owns_local_qss: bool = False
        self._themed_badges: list[_BadgePill] = []
        self._themed_hints: list[_HintBadge] = []

        self._build_ui()
        self._apply_theme_styles()
        THEME.changed.connect(self._on_theme_changed)
        self._theme_connected = True

        self._refresh_list(preserve_key=None)
        self.rescan()

    # ------------------------------------------------------------------ Helpers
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
        title_lbl = QtWidgets.QLabel(f"文件检查 · {self._manifest_title}", self)
        title_lbl.setProperty("role", "page-title")
        header.addWidget(title_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(
            self._make_hint(
                "仅检查当前单曲工程清单内登记的路径（不遍历整个磁盘），异步探测避免慢磁盘或网络路径卡住界面。\n"
                "缺失或损坏项可暂存替代文件并校验类别；不会自行修改 ProjectContext、不替换输出目录、不移动/删除/覆盖任何文件。",
                self,
            ),
            0,
            QtCore.Qt.AlignmentFlag.AlignVCenter,
        )
        header.addStretch(1)

        self.scan_badge = self._make_badge("检查中…", "info", self)
        self.summary_badge = self._make_badge("0 异常", "ok", self)
        self.relink_badge = self._make_badge("暂存 0 项重连", "muted", self)
        header.addWidget(self.scan_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.summary_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.relink_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # Filter & controls card
        filter_card = GlassCard(parent=self)
        filter_card.body.setSpacing(7)
        if filter_card.layout() is not None:
            filter_card.layout().setContentsMargins(14, 10, 14, 10)

        top_row = QtWidgets.QHBoxLayout()
        top_row.setSpacing(8)
        self.search_edit = QtWidgets.QLineEdit(filter_card)
        self.search_edit.setPlaceholderText("按字段名、标签、文件名或完整路径搜索…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(lambda _t: self._refresh_list(preserve_key=self._current_key()))
        top_row.addWidget(self.search_edit, 1)

        self.collapse_switch = _SafeToggleSwitch(False, label="折叠重复路径", parent=filter_card)
        self.collapse_switch.toggled.connect(self.set_collapse_duplicates)
        top_row.addWidget(self.collapse_switch, 0)

        self.btn_rescan = PillButton("重新检查", variant="soft", parent=filter_card)
        self.btn_rescan.clicked.connect(self.rescan)
        top_row.addWidget(self.btn_rescan, 0)

        self.btn_reset_filter = PillButton("重置筛选", variant="ghost", parent=filter_card)
        self.btn_reset_filter.clicked.connect(self.reset_filters)
        self.btn_reset_filter.setVisible(False)
        top_row.addWidget(self.btn_reset_filter, 0)
        filter_card.body.addLayout(top_row)

        self._chips_host = QtWidgets.QWidget(filter_card)
        self._chips_host.setObjectName("ProjectHealthChipsHost")
        self._chips_host.setStyleSheet("#ProjectHealthChipsHost { background: transparent; }")
        self._chips_layout = _FlowLayout(self._chips_host, spacing=6)
        self.filter_buttons: dict[str, PillButton] = {}
        for key, label in FILTER_SPECS:
            btn = PillButton(label, variant="primary" if key == "all" else "default", parent=self._chips_host)
            btn.clicked.connect(lambda _c=False, k=key: self.set_filter(k))
            self.filter_buttons[key] = btn
            self._chips_layout.addWidget(btn)
        filter_card.body.addWidget(self._chips_host)

        # Read-only directory reference row (never relinkable!)
        dir_parts: list[str] = []
        if self._base_dir:
            dir_parts.append(f"工程基准目录：{self._base_dir}")
        if self._export_dir_readonly:
            dir_parts.append(f"输出目录（只读）：{self._export_dir_readonly}")
        if self._mad_work_dir_readonly:
            dir_parts.append(f"MAD 工作目录（只读）：{self._mad_work_dir_readonly}")
        if dir_parts:
            self.dirs_lbl = QtWidgets.QLabel("  |  ".join(dir_parts), filter_card)
            self.dirs_lbl.setProperty("role", "muted")
            self.dirs_lbl.setWordWrap(True)
            filter_card.body.addWidget(self.dirs_lbl)
        root.addWidget(filter_card)

        # Feedback banner (relink validation error / copy confirmation)
        self.feedback_banner = QtWidgets.QLabel("", self)
        self.feedback_banner.setWordWrap(True)
        self.feedback_banner.setVisible(False)
        root.addWidget(self.feedback_banner)

        # Splitter: Left manifest rows | Right detail & relink controls
        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter, 1)

        # Left pane
        left_card = GlassCard("清单文件", parent=splitter)
        self._attach_card_hint(left_card, "区分正常、路径失效、空文件、无法访问、未配置与可选项；开启「折叠重复路径」可合并多处引用的同一文件。")
        self.left_count_lbl = QtWidgets.QLabel("", left_card)
        self.left_count_lbl.setProperty("role", "muted")
        left_card.body.addWidget(self.left_count_lbl)

        self._left_stack = QtWidgets.QStackedWidget(left_card)
        left_card.body.addWidget(self._left_stack, 1)

        self._model = _HealthListModel(self)
        self._delegate = _HealthItemDelegate(self)
        self.item_list = QtWidgets.QListView(self._left_stack)
        self.item_list.setModel(self._model)
        self.item_list.setItemDelegate(self._delegate)
        self.item_list.setUniformItemSizes(True)
        self.item_list.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.item_list.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.item_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.item_list.setMouseTracking(True)
        self.item_list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.item_list.selectionModel().currentChanged.connect(self._on_current_changed)
        self._left_stack.addWidget(self.item_list)

        empty_box = QtWidgets.QWidget(self._left_stack)
        e_lay = QtWidgets.QVBoxLayout(empty_box)
        e_lay.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        e_lay.setSpacing(6)
        self.empty_title_lbl = QtWidgets.QLabel("没有符合筛选条件的路径项", empty_box)
        self.empty_title_lbl.setProperty("role", "card-title")
        self.empty_title_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.empty_reset_btn = PillButton("显示全部项目", variant="soft", parent=empty_box)
        self.empty_reset_btn.clicked.connect(self.reset_filters)
        e_lay.addWidget(self.empty_title_lbl)
        e_lay.addWidget(self.empty_reset_btn, 0, QtCore.Qt.AlignmentFlag.AlignCenter)
        self._left_stack.addWidget(empty_box)

        splitter.addWidget(left_card)

        # Right pane: detail & relink staging
        right_scroll = QtWidgets.QScrollArea(splitter)
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        right_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        right_host = QtWidgets.QWidget(right_scroll)
        right_host.setObjectName("ProjectHealthRightHost")
        right_host.setStyleSheet("#ProjectHealthRightHost { background: transparent; }")
        right_scroll.setWidget(right_host)
        r_lay = QtWidgets.QVBoxLayout(right_host)
        r_lay.setContentsMargins(0, 0, 4, 0)
        r_lay.setSpacing(8)

        self.detail_status_badge = self._make_badge("未选中", "muted", right_host)
        detail_card = GlassCard("路径详情", badge=self.detail_status_badge, parent=right_host)
        self._attach_card_hint(
            detail_card,
            "仅对缺失或异常文件开放替代选择，并校验文件存在性、可读性、非空与类别；所有重连仅在点击「确认重连」后返回给调用方，不直接改写工程。",
        )
        detail_card.body.setSpacing(8)

        self.detail_title_lbl = QtWidgets.QLabel("请选择左侧清单条目", detail_card)
        self.detail_title_lbl.setStyleSheet("font-size: 10.5pt; font-weight: 600;")
        self.detail_title_lbl.setWordWrap(True)
        detail_card.body.addWidget(self.detail_title_lbl)

        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)

        def _add_meta(row_i: int, caption: str) -> QtWidgets.QLabel:
            k = QtWidgets.QLabel(caption, detail_card)
            k.setProperty("role", "muted")
            v = QtWidgets.QLabel("—", detail_card)
            v.setWordWrap(True)
            v.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(k, row_i, 0, QtCore.Qt.AlignmentFlag.AlignTop)
            grid.addWidget(v, row_i, 1)
            return v

        self.meta_key_lbl = _add_meta(0, "清单字段")
        self.meta_cat_lbl = _add_meta(1, "文件类别")
        self.meta_size_lbl = _add_meta(2, "文件大小")
        self.meta_raw_lbl = _add_meta(3, "原始记录")
        self.meta_path_lbl = _add_meta(4, "解析路径")
        self.meta_relink_lbl = _add_meta(5, "暂存替代")
        self.meta_shared_lbl = _add_meta(6, "重复引用")
        grid.setColumnStretch(1, 1)
        detail_card.body.addLayout(grid)

        btn_row = QtWidgets.QHBoxLayout()
        btn_row.setSpacing(6)
        self.btn_relink = PillButton("选择替代文件…", variant="primary", parent=detail_card)
        self.btn_relink.clicked.connect(self._browse_relink_current)
        btn_row.addWidget(self.btn_relink, 0)

        self.btn_revert_one = PillButton("撤回此项重连", variant="soft", parent=detail_card)
        self.btn_revert_one.clicked.connect(self.revert_current_relink)
        btn_row.addWidget(self.btn_revert_one, 0)

        self.btn_copy_path = PillButton("复制路径", variant="default", parent=detail_card)
        self.btn_copy_path.clicked.connect(self.copy_current_path)
        btn_row.addWidget(self.btn_copy_path, 0)
        btn_row.addStretch(1)
        detail_card.body.addLayout(btn_row)

        self.btn_revert_all = PillButton("撤回全部重连", variant="ghost", parent=detail_card)
        self.btn_revert_all.clicked.connect(self.clear_all_relinks)
        self.btn_revert_all.setEnabled(False)
        detail_card.body.addWidget(self.btn_revert_all, 0, QtCore.Qt.AlignmentFlag.AlignLeft)
        r_lay.addWidget(detail_card)

        self.safety_note_lbl = QtWidgets.QLabel(
            "仅暂存重连映射，不改动磁盘文件。",
            right_host,
        )
        self.safety_note_lbl.setProperty("role", "muted")
        self.safety_note_lbl.setWordWrap(True)
        r_lay.addWidget(self.safety_note_lbl)
        r_lay.addStretch(1)

        splitter.addWidget(right_scroll)
        splitter.setStretchFactor(0, 52)
        splitter.setStretchFactor(1, 48)
        splitter.setSizes([610, 560])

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
        self.item_list.setStyleSheet(
            "QListView { background: transparent; border: none; outline: none; padding: 0px; }"
        )
        for badge in self._themed_badges:
            badge.restyle()
        for hint in self._themed_hints:
            hint.restyle()
        self.collapse_switch.restyle()
        self._style_feedback_banner()
        self.item_list.viewport().update()
        self.update()

    def _style_feedback_banner(self) -> None:
        t = THEME.tokens
        tone = self.feedback_banner.property("fb_tone") or "info"
        bg, fg = (t.err_bg, t.err) if tone == "err" else ((t.ok_bg, t.ok) if tone == "ok" else (t.soft_bg, t.soft_fg))
        self.feedback_banner.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border-radius: 9px; padding: 6px 10px; font-size: 8.5pt;"
        )

    def _show_feedback(self, text: str, tone: str = "info") -> None:
        self.feedback_banner.setText(text)
        self.feedback_banner.setProperty("fb_tone", tone)
        self.feedback_banner.setVisible(bool(text))
        self._style_feedback_banner()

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

    def accept(self) -> None:
        self.relinks = self.collect_relinks()
        super().accept()

    def reject(self) -> None:
        self.relinks = {}
        super().reject()

    def done(self, result: int) -> None:
        self._dialog_closed = True
        self._scan_gen += 1
        try:
            self._scanner.item_scanned.disconnect(self._on_item_scanned)
            self._scanner.scan_finished.disconnect(self._on_scan_finished)
        except (RuntimeError, TypeError):
            pass
        self._scanner.shutdown()
        if result != int(QtWidgets.QDialog.DialogCode.Accepted):
            self.relinks = {}
        if self._theme_connected:
            try:
                THEME.changed.disconnect(self._on_theme_changed)
            except (RuntimeError, TypeError):
                pass
            self._theme_connected = False
        super().done(result)

    # ------------------------------------------------------------------ Background Scanning
    def rescan(self) -> None:
        """Start a fresh non-blocking background scan of all manifest paths."""
        self._scan_gen += 1
        gen = self._scan_gen
        self._scanning = True
        self.scan_badge.set_tone("info", "检查中…")
        tasks: list[tuple[str, str]] = []
        for r in self._rows:
            if not r.orig_path:
                r.orig_status = "unset"
                r.orig_size = None
            else:
                r.orig_status = "checking"
                tasks.append((r.key, r.orig_path))
        self._refresh_list(preserve_key=self._current_key())
        if not tasks:
            self._scanning = False
            self.scan_badge.set_tone("ok", "检查完成")
            self._update_summary()
            self.scan_completed.emit()
            return
        self._scanner.start_scan(gen, tasks)

    def wait_for_scan(self, timeout: float = 5.0) -> bool:
        """Wait for the active background scan and flush queued Qt signals (helpful in tests)."""
        done = self._scanner.wait_done(timeout=timeout)
        app = QtWidgets.QApplication.instance()
        if app is not None:
            app.processEvents()
        return done

    def _on_item_scanned(self, gen: int, key: str, status: str, size: Any) -> None:
        if self._dialog_closed or gen != self._scan_gen:
            return
        row = self._row_map.get(key)
        if row is None:
            return
        row.orig_status = status
        row.orig_size = size
        self._refresh_list(preserve_key=self._current_key())

    def _on_scan_finished(self, gen: int) -> None:
        if self._dialog_closed or gen != self._scan_gen:
            return
        self._scanning = False
        self.scan_badge.set_tone("ok", "检查完成")
        self._refresh_list(preserve_key=self._current_key())
        self.scan_completed.emit()

    # ------------------------------------------------------------------ Public API
    def collect_relinks(self) -> dict[str, str]:
        """Return a JSON-serializable dict of changed relinked keys -> full path."""
        out: dict[str, str] = {}
        for r in self._rows:
            if r.relink_path and canonical_path_key(r.relink_path) != canonical_path_key(r.orig_path):
                out[r.key] = r.relink_path
        return out

    def visible_keys(self) -> list[str]:
        out: list[str] = []
        for i in range(self._model.rowCount()):
            ent = self._model.entry_at(i)
            if ent is not None:
                out.append(ent.primary.key)
        return out

    def set_filter(self, mode: str) -> None:
        if mode not in self.filter_buttons:
            mode = "all"
        self._filter_mode = mode
        for k, btn in self.filter_buttons.items():
            btn.set_variant("primary" if k == mode else "default")
        self._refresh_list(preserve_key=self._current_key())

    def set_collapse_duplicates(self, collapsed: bool) -> None:
        collapsed = bool(collapsed)
        if collapsed != self._collapse_duplicates:
            self._collapse_duplicates = collapsed
            if self.collapse_switch.isChecked() != collapsed:
                self.collapse_switch.setChecked(collapsed, animate=False)
            self._refresh_list(preserve_key=self._current_key())

    def set_search_text(self, text: str) -> None:
        self.search_edit.setText(text)

    def reset_filters(self) -> None:
        self._filter_mode = "all"
        for k, btn in self.filter_buttons.items():
            btn.set_variant("primary" if k == "all" else "default")
        with QtCore.QSignalBlocker(self.search_edit):
            self.search_edit.clear()
        self._refresh_list(preserve_key=self._current_key())

    def select_key(self, key: str) -> bool:
        row = self._model.row_of_key(key)
        if row < 0:
            return False
        idx = self._model.index(row, 0)
        self.item_list.setCurrentIndex(idx)
        self.item_list.scrollTo(idx, QtWidgets.QAbstractItemView.ScrollHint.PositionAtCenter)
        return True

    def stage_relink(self, key: str, candidate_path: str) -> tuple[bool, str]:
        """Stage a validated replacement file for a missing/broken manifest field.

        Strictly forbids replacing output/work directories or non-relinkable entries.
        """
        if key in FORBIDDEN_DIR_KEYS:
            msg = f"禁止替换目录字段「{key}」。"
            self._show_feedback(msg, tone="err")
            return False, msg
        row = self._row_map.get(key)
        if row is None or not row.relinkable:
            msg = f"字段「{key}」不支持文件重连。"
            self._show_feedback(msg, tone="err")
            return False, msg
        if row.orig_status not in ("missing", "empty", "inaccessible"):
            msg = f"仅支持为缺失或异常项选择替代文件（当前状态：{STATUS_LABELS.get(row.orig_status, row.orig_status)}）。"
            self._show_feedback(msg, tone="err")
            return False, msg

        ok, err, full, size = validate_relink_candidate(row.category, candidate_path, probe_fn=self._probe_fn)
        if not ok:
            self._show_feedback(err, tone="err")
            return False, err

        if canonical_path_key(full) == canonical_path_key(row.orig_path):
            row.relink_path = ""
            row.relink_size = None
        else:
            row.relink_path = full
            row.relink_size = size
        self._show_feedback(f"已暂存重连「{row.label}」→ {Path(full).name}（确认后返回调用方）", tone="ok")
        self._refresh_list(preserve_key=key)
        return True, ""

    def revert_relink(self, key: str) -> bool:
        row = self._row_map.get(key)
        if row is None or not row.relink_path:
            return False
        row.relink_path = ""
        row.relink_size = None
        self._show_feedback(f"已撤回「{row.label}」的重连暂存。", tone="info")
        self._refresh_list(preserve_key=key)
        return True

    def revert_current_relink(self) -> bool:
        if self._current_entry is None:
            return False
        changed = False
        for r in self._current_entry.collapsed_group:
            if r.relink_path:
                r.relink_path = ""
                r.relink_size = None
                changed = True
        if changed:
            self._show_feedback("已撤回当前项的重连暂存。", tone="info")
            self._refresh_list(preserve_key=self._current_entry.primary.key)
        return changed

    def clear_all_relinks(self) -> bool:
        changed = False
        for r in self._rows:
            if r.relink_path:
                r.relink_path = ""
                r.relink_size = None
                changed = True
        if changed:
            self._show_feedback("已撤回全部重连暂存。", tone="info")
            self._refresh_list(preserve_key=self._current_key())
        return changed

    def copy_current_path(self) -> str:
        if self._current_entry is None:
            return ""
        path_txt = self._current_entry.primary.active_path
        if not path_txt:
            return ""
        cb = QtWidgets.QApplication.clipboard()
        if cb is not None:
            cb.setText(path_txt)
        self._show_feedback(f"已复制路径：{path_txt}", tone="info")
        return path_txt

    # ------------------------------------------------------------------ Internal Filtering & Rendering
    def _current_key(self) -> str | None:
        return self._current_entry.primary.key if self._current_entry is not None else None

    def _matches_row_filter(self, row: _HealthRow, tokens: list[str]) -> bool:
        st = row.active_status
        if self._filter_mode == "issues":
            if st not in ("missing", "empty", "inaccessible"):
                return False
        elif self._filter_mode == "ok":
            if st != "ok":
                return False
        elif self._filter_mode == "unset":
            if st != "unset":
                return False
        elif self._filter_mode == "relinked":
            if not row.is_relinked:
                return False

        if tokens:
            hay = " ".join(
                filter(
                    None,
                    [row.key, row.label, row.orig_raw_path, row.orig_path, row.relink_path, STATUS_LABELS.get(st, st)],
                )
            ).lower()
            if not all(tok in hay for tok in tokens):
                return False
        return True

    def _refresh_list(self, preserve_key: str | None) -> None:
        tokens = [tok for tok in self.search_edit.text().strip().lower().split() if tok]

        # Build canonical duplicate map across ALL active non-empty paths
        shared_by_canon: dict[str, list[str]] = {}
        for r in self._rows:
            ck = r.canonical_key
            if ck:
                shared_by_canon.setdefault(ck, []).append(r.key)

        matched_rows = [r for r in self._rows if self._matches_row_filter(r, tokens)]

        entries: list[_DisplayEntry] = []
        if self._collapse_duplicates:
            grouped_idx: dict[str, int] = {}
            for r in matched_rows:
                ck = r.canonical_key
                if ck and ck in grouped_idx:
                    entries[grouped_idx[ck]].collapsed_group.append(r)
                else:
                    if ck:
                        grouped_idx[ck] = len(entries)
                    entries.append(
                        _DisplayEntry(
                            primary=r,
                            shared_keys=list(shared_by_canon.get(ck, [r.key])) if ck else [r.key],
                            collapsed_group=[r],
                        )
                    )
        else:
            for r in matched_rows:
                ck = r.canonical_key
                entries.append(
                    _DisplayEntry(
                        primary=r,
                        shared_keys=list(shared_by_canon.get(ck, [r.key])) if ck else [r.key],
                        collapsed_group=[r],
                    )
                )

        self._model.set_entries(entries)
        has_filter = self._filter_mode != "all" or bool(tokens)
        self.btn_reset_filter.setVisible(has_filter)
        self.left_count_lbl.setText(
            f"显示 {len(entries)} 项（总计 {len(self._rows)} 个清单字段）"
            + (" · 已折叠重复路径" if self._collapse_duplicates else "")
        )

        if not entries:
            self._left_stack.setCurrentIndex(1)
            self._current_entry = None
            self._render_detail()
        else:
            self._left_stack.setCurrentIndex(0)
            target_row = 0
            if preserve_key:
                found = self._model.row_of_key(preserve_key)
                if found >= 0:
                    target_row = found
            self.item_list.setCurrentIndex(self._model.index(target_row, 0))
            self._current_entry = self._model.entry_at(target_row)
            self._render_detail()

        self._update_summary()

    def _on_current_changed(self, current: QtCore.QModelIndex, _prev: QtCore.QModelIndex) -> None:
        self._current_entry = self._model.entry_at(current.row()) if current.isValid() else None
        self._render_detail()

    def _render_detail(self) -> None:
        ent = self._current_entry
        if ent is None:
            self.detail_status_badge.set_tone("muted", "未选中")
            self.detail_title_lbl.setText("未选中路径条目")
            for lbl in (
                self.meta_key_lbl,
                self.meta_cat_lbl,
                self.meta_size_lbl,
                self.meta_raw_lbl,
                self.meta_path_lbl,
                self.meta_relink_lbl,
                self.meta_shared_lbl,
            ):
                lbl.setText("—")
            self.btn_relink.setEnabled(False)
            self.btn_revert_one.setEnabled(False)
            self.btn_copy_path.setEnabled(False)
            return

        r = ent.primary
        st = r.active_status
        tone = "info" if r.is_relinked else STATUS_TONES.get(st, "muted")
        st_lbl = "已暂存重连" if r.is_relinked else STATUS_LABELS.get(st, st)
        self.detail_status_badge.set_tone(tone, st_lbl)

        opt_txt = "可选项" if r.optional else "必需项"
        self.detail_title_lbl.setText(f"{r.label}（{opt_txt}）")

        if len(ent.collapsed_group) > 1:
            self.meta_key_lbl.setText(", ".join(g.key for g in ent.collapsed_group))
        else:
            self.meta_key_lbl.setText(r.key)

        cat_name, allowed_exts, _flt = CATEGORY_SPECS.get(r.category, CATEGORY_SPECS["any_file"])
        ext_hint = ("（" + " ".join(sorted(allowed_exts)) + "）") if allowed_exts else ""
        self.meta_cat_lbl.setText(f"{cat_name}{ext_hint}")
        self.meta_size_lbl.setText(format_size(r.active_size))
        self.meta_raw_lbl.setText(r.orig_raw_path or "（未配置）")
        self.meta_path_lbl.setText(r.orig_path or "（未配置）")
        self.meta_relink_lbl.setText(r.relink_path or "未修改")
        if len(ent.shared_keys) > 1:
            self.meta_shared_lbl.setText(f"同一文件被 {len(ent.shared_keys)} 处引用：" + "、".join(ent.shared_keys))
        else:
            self.meta_shared_lbl.setText("仅此处引用")

        can_relink = any(
            g.relinkable and g.orig_status in ("missing", "empty", "inaccessible")
            for g in ent.collapsed_group
        )
        self.btn_relink.setEnabled(can_relink)
        self.btn_revert_one.setEnabled(any(g.is_relinked for g in ent.collapsed_group))
        self.btn_copy_path.setEnabled(bool(r.active_path))

    def _browse_relink_current(self) -> None:
        ent = self._current_entry
        if ent is None:
            return
        r = ent.primary
        cat_name, _exts, flt = CATEGORY_SPECS.get(r.category, CATEGORY_SPECS["any_file"])
        init_dir = str(Path(r.orig_path).parent) if r.orig_path and Path(r.orig_path).parent.is_dir() else self._base_dir
        chosen, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            f"为「{r.label}」选择替代{cat_name}",
            init_dir,
            flt,
        )
        if not chosen:
            return
        for g in ent.collapsed_group:
            if g.relinkable and g.orig_status in ("missing", "empty", "inaccessible"):
                self.stage_relink(g.key, chosen)

    def _update_summary(self) -> None:
        issues_c = sum(1 for r in self._rows if r.active_status in ("missing", "empty", "inaccessible"))
        ok_c = sum(1 for r in self._rows if r.active_status == "ok")
        unset_c = sum(1 for r in self._rows if r.active_status == "unset")
        relinked_c = len(self.collect_relinks())

        counts = {
            "all": len(self._rows),
            "issues": issues_c,
            "ok": ok_c,
            "unset": unset_c,
            "relinked": relinked_c,
        }
        for key, label in FILTER_SPECS:
            self.filter_buttons[key].setText(f"{label} ({counts[key]})")

        if issues_c > 0:
            self.summary_badge.set_tone("err", f"异常 {issues_c} · 正常 {ok_c}")
        else:
            self.summary_badge.set_tone("ok", f"正常 {ok_c} · 无异常")

        if relinked_c > 0:
            self.relink_badge.set_tone("info", f"暂存 {relinked_c} 项重连")
            self.btn_confirm.setText(f"确认重连 ({relinked_c})")
        else:
            self.relink_badge.set_tone("muted", "暂存 0 项重连")
            self.btn_confirm.setText("确认")

        self.btn_revert_all.setEnabled(relinked_c > 0)
        self.footer_info_lbl.setText(
            f"待返回重连字段：{relinked_c} 项 · 取消返回空字典，不修改原清单与磁盘文件。"
        )


# --------------------------------------------------------------------------- Standalone Demo
def _build_demo_manifest(tmp_dir: Path) -> tuple[dict[str, Any], Path]:
    audio_dir = tmp_dir / "audio"
    video_dir = tmp_dir / "video"
    exports_dir = tmp_dir / "exports"
    for d in (audio_dir, video_dir, exports_dir):
        d.mkdir(parents=True, exist_ok=True)

    src_audio = audio_dir / "song.flac"
    src_audio.write_bytes(b"fLaC_demo_audio_payload" * 64)
    lrc = tmp_dir / "lyrics.lrc"
    lrc.write_text("[00:01.00]夢見鳥の恋\n", encoding="utf-8")
    empty_inst = audio_dir / "inst_empty.wav"
    empty_inst.write_bytes(b"")
    bg_video = video_dir / "bg.mp4"
    bg_video.write_bytes(b"demo_mp4_bytes" * 32)

    manifest = {
        "schema": "utatsumugi.project.v1",
        "song_title": "夢見鳥の恋（演示）",
        "source_audio": "audio/song.flac",  # relative path
        "instrumental_audio": str(empty_inst),  # empty file (0 bytes)
        "vocals_audio": "",  # optional unset
        "chorus_audio": "",  # optional unset
        "lyrics_file": str(lrc),
        "timed_lrc": str(tmp_dir / "missing_timed.lrc"),  # missing
        "nicokara_project": "",
        "mad_project_file": str(tmp_dir / "mad" / "mad_project.json"),  # missing
        "mad_videos": [str(bg_video)],
        "mad_work_dir": str(tmp_dir / "mad"),
        "export_dir": str(exports_dir),
        "exports": {
            "mad_video": str(bg_video).upper().replace("\\", "/"),  # duplicate ref with case/slash diff
            "karaoke_on": str(exports_dir / "missing_on_vocal.mp4"),  # missing export
        },
    }
    return manifest, tmp_dir


if __name__ == "__main__":
    import json
    import sys
    import tempfile

    app = QtWidgets.QApplication(sys.argv)
    THEME.apply_to_app()
    with tempfile.TemporaryDirectory(prefix="utatsumugi_health_demo_") as tmp:
        demo_manifest, base = _build_demo_manifest(Path(tmp))
        dlg = ProjectHealthDialog(demo_manifest, base)
        accepted = dlg.exec() == int(QtWidgets.QDialog.DialogCode.Accepted)
        print(json.dumps({"accepted": accepted, "relinks": dlg.relinks}, ensure_ascii=False, indent=2))
