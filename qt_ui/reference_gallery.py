"""Standalone PySide6 character reference & avoid-reference gallery for Utatsumugi (歌紡ぎ) Step 6.

Provides ``ReferenceGalleryDialog(references, avoid_references, character="", parent=None)``:
- Dual-column manager for protagonist reference images and easily-confused avoid images.
- Supports drag-and-drop, multi-file add, list-only removal (NEVER deletes disk files),
  cross-column move, EXIF-oriented thumbnail & zoom lightbox preview, and character name edit.
- Preserves original ordering; handles Windows case/slash equivalence, duplicate detection
  without false-positives on same-named files in different directories, ``[brackets]``,
  and Japanese/Chinese paths.
- Performs purely local validation (missing paths, corrupt images, cross-column conflicts,
  avoid-without-references forbidden, all-empty allowed for clearing) without loading or
  downloading any AI models.
- On accept returns ``dialog.result_data = {"character": ..., "references": [...], "avoid_references": [...]}``.
  On cancel/close ``dialog.result_data`` is ``None``.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import threading
from typing import Any, Iterable

from PySide6 import QtCore, QtGui, QtWidgets

from qt_ui.theme import THEME, apply_windows_backdrop, build_stylesheet, mono_font, qcolor, ui_font
from qt_ui.widgets import GlassCard, PillButton

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff", ".gif"})
IMAGE_FILE_FILTER = "图片文件 (*.jpg *.jpeg *.png *.bmp *.webp *.tif *.tiff);;所有文件 (*.*)"
THUMB_MAX_W = 112
THUMB_MAX_H = 84
SYNC_PROBE_LIMIT = 64


# --------------------------------------------------------------------------- Pure path & image helpers
def normalize_full_path(path_str: str) -> str:
    """Return a clean absolute normalized path string without glob-expanding brackets."""
    raw = (path_str or "").strip()
    if not raw:
        return ""
    expanded = os.path.abspath(os.path.normpath(raw))
    try:
        if os.path.exists(expanded):
            return str(Path(expanded).resolve())
    except OSError:
        pass
    return expanded


def canonical_path_key(path_str: str) -> str:
    """Canonical identity key handling Windows case & slash differences while preserving directory distinction."""
    full = normalize_full_path(path_str)
    if not full:
        return ""
    return os.path.normcase(os.path.normpath(full))


def load_image_with_exif(path_str: str) -> tuple[QtGui.QImage | None, str]:
    """Read a local image into memory, apply EXIF orientation, and close the OS file handle immediately.

    Reading through an in-memory ``QBuffer`` guarantees Windows never keeps an open lock on
    valid or corrupt image files.
    """
    full = normalize_full_path(path_str)
    if not full:
        return None, "路径为空"
    p = Path(full)
    try:
        if not p.exists():
            return None, "路径不存在"
        if not p.is_file():
            return None, "目标不是文件"
        size = p.stat().st_size
    except OSError as exc:
        return None, f"无法访问文件：{exc.strerror or str(exc)}"

    if size <= 0:
        return None, "图片文件为空（0 字节）"

    try:
        raw_bytes = p.read_bytes()
    except OSError as exc:
        return None, f"读取失败：{exc.strerror or str(exc)}"

    ba = QtCore.QByteArray(raw_bytes)
    buf = QtCore.QBuffer(ba)
    if not buf.open(QtCore.QIODevice.OpenModeFlag.ReadOnly):
        return None, "无法打开图像缓冲区"
    try:
        reader = QtGui.QImageReader(buf)
        reader.setAutoTransform(True)
        img = reader.read()
        err_str = reader.errorString() if img.isNull() else ""
    finally:
        buf.close()

    if img.isNull() or img.width() <= 0 or img.height() <= 0:
        detail = err_str.strip() if err_str else "不支持或已损坏的图像格式"
        return None, f"图片已损坏或无法解码（{detail}）"
    return img, ""


def probe_image_thumbnail(path_str: str) -> tuple[str, str, tuple[int, int] | None, QtGui.QImage | None]:
    """Validate a local image file and return ``(status, error_msg, (w, h), scaled_thumb_qimage)``.

    ``status`` is one of ``"ok"``, ``"missing"``, ``"corrupt"``.
    """
    full = normalize_full_path(path_str)
    if not full:
        return "missing", "路径为空", None, None
    p = Path(full)
    try:
        exists = p.exists()
        is_file = p.is_file()
    except OSError as exc:
        return "missing", f"无法访问路径：{exc.strerror or str(exc)}", None, None

    if not exists or not is_file:
        return "missing", "路径不存在或已被移动", None, None

    img, err = load_image_with_exif(full)
    if img is None:
        return "corrupt", err or "图片已损坏", None, None

    dims = (img.width(), img.height())
    thumb = img.scaled(
        THUMB_MAX_W * 2,
        THUMB_MAX_H * 2,
        QtCore.Qt.AspectRatioMode.KeepAspectRatio,
        QtCore.Qt.TransformationMode.SmoothTransformation,
    )
    return "ok", "", dims, thumb


@dataclass
class _ImageItem:
    full_path: str
    canon_key: str
    name: str
    directory: str
    status: str = "pending"  # "pending" | "ok" | "missing" | "corrupt"
    error_msg: str = ""
    dimensions: tuple[int, int] | None = None
    thumb_image: QtGui.QImage | None = None
    thumb_pixmap: QtGui.QPixmap | None = None


# --------------------------------------------------------------------------- Background Probe Worker
class _AsyncImageProber(QtCore.QObject):
    """Background worker for probing large galleries without blocking the main thread."""

    item_probed = QtCore.Signal(int, str, str, str, object, object)
    # (generation, canon_key, status, error_msg, dimensions, thumb_qimage)

    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._closed = False
        self._queue: list[tuple[int, str, str]] = []  # (gen, canon_key, full_path)
        self._thread: threading.Thread | None = None

    def enqueue(self, generation: int, tasks: list[tuple[str, str]]) -> None:
        if not tasks:
            return
        with self._lock:
            if self._closed:
                return
            for key, full_path in tasks:
                self._queue.append((generation, key, full_path))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run,
                    name="utatsumugi-ref-gallery-prober",
                    daemon=True,
                )
                self._thread.start()
            self._wake.set()

    def _run(self) -> None:
        while True:
            self._wake.wait()
            self._wake.clear()
            while True:
                with self._lock:
                    if self._closed:
                        return
                    if not self._queue:
                        break
                    gen, key, full_path = self._queue.pop(0)
                status, err, dims, thumb = probe_image_thumbnail(full_path)
                with self._lock:
                    if self._closed:
                        return
                try:
                    self.item_probed.emit(gen, key, status, err, dims, thumb)
                except RuntimeError:
                    return

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._queue.clear()
            th = self._thread
        self._wake.set()
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.0)


# --------------------------------------------------------------------------- Local Chrome & Lightbox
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


class _ImageZoomDialog(QtWidgets.QDialog):
    """Lightweight EXIF-oriented image lightbox viewer."""

    def __init__(self, full_path: str, image: QtGui.QImage, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        p = Path(full_path)
        self.setWindowTitle(f"查看参考图 · {p.name}")
        self.resize(820, 660)
        self.setMinimumSize(520, 400)
        self._image = image
        self._pixmap = QtGui.QPixmap.fromImage(image)
        self._zoom = 0.0  # 0.0 = fit to viewport

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        head = QtWidgets.QHBoxLayout()
        head.setSpacing(8)
        name_lbl = QtWidgets.QLabel(f"{p.name}  ({image.width()}×{image.height()})", self)
        name_lbl.setProperty("role", "card-title")
        head.addWidget(name_lbl, 1)

        btn_fit = PillButton("适应窗口", variant="soft", parent=self)
        btn_fit.clicked.connect(lambda: self._set_zoom(0.0))
        btn_100 = PillButton("100%", variant="default", parent=self)
        btn_100.clicked.connect(lambda: self._set_zoom(1.0))
        btn_in = PillButton("放大 +", variant="default", parent=self)
        btn_in.clicked.connect(lambda: self._step_zoom(1.25))
        btn_out = PillButton("缩小 −", variant="default", parent=self)
        btn_out.clicked.connect(lambda: self._step_zoom(0.8))
        for b in (btn_fit, btn_100, btn_in, btn_out):
            head.addWidget(b, 0)
        lay.addLayout(head)

        path_lbl = QtWidgets.QLabel(full_path, self)
        path_lbl.setProperty("role", "muted")
        path_lbl.setWordWrap(True)
        lay.addWidget(path_lbl)

        self.scroll = QtWidgets.QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.img_lbl = QtWidgets.QLabel(self.scroll)
        self.img_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.scroll.setWidget(self.img_lbl)
        lay.addWidget(self.scroll, 1)

        foot = QtWidgets.QHBoxLayout()
        foot.addStretch(1)
        btn_close = PillButton("关闭", variant="primary", parent=self)
        btn_close.clicked.connect(self.accept)
        foot.addWidget(btn_close, 0)
        lay.addLayout(foot)

        self._render_pixmap()

    def _set_zoom(self, factor: float) -> None:
        self._zoom = max(0.0, min(6.0, factor))
        self._render_pixmap()

    def _step_zoom(self, mult: float) -> None:
        cur = self._zoom if self._zoom > 0 else 1.0
        self._set_zoom(max(0.2, min(6.0, cur * mult)))

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._zoom == 0.0:
            self._render_pixmap()

    def _render_pixmap(self) -> None:
        if self._pixmap.isNull():
            return
        if self._zoom <= 0.0:
            vp = self.scroll.viewport().size()
            target = QtCore.QSize(max(120, vp.width() - 20), max(120, vp.height() - 20))
            scaled = self._pixmap.scaled(
                target,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            self.img_lbl.setPixmap(scaled)
        else:
            w = max(16, int(round(self._pixmap.width() * self._zoom)))
            h = max(16, int(round(self._pixmap.height() * self._zoom)))
            scaled = self._pixmap.scaled(
                w,
                h,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            self.img_lbl.setPixmap(scaled)


# --------------------------------------------------------------------------- Virtual Model, Delegate & Drop ListView
class _GalleryListModel(QtCore.QAbstractListModel):
    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._items: list[_ImageItem] = []

    def rowCount(self, parent: QtCore.QModelIndex = QtCore.QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def data(self, index: QtCore.QModelIndex, role: int = QtCore.Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None
        it = self._items[index.row()]
        if role == QtCore.Qt.ItemDataRole.UserRole:
            return it
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return it.name
        if role == QtCore.Qt.ItemDataRole.ToolTipRole:
            return it.full_path
        return None

    def set_items(self, items: list[_ImageItem]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def item_at(self, row: int) -> _ImageItem | None:
        return self._items[row] if 0 <= row < len(self._items) else None

    def notify_all(self) -> None:
        if self._items:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._items) - 1, 0))


class _GalleryItemDelegate(QtWidgets.QStyledItemDelegate):
    ROW_HEIGHT = 96

    def __init__(self, owner: "ReferenceGalleryDialog", column: str, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._owner = owner
        self._column = column

    def sizeHint(self, _option: QtWidgets.QStyleOptionViewItem, _index: QtCore.QModelIndex) -> QtCore.QSize:
        return QtCore.QSize(280, self.ROW_HEIGHT)

    def paint(
        self,
        painter: QtGui.QPainter,
        option: QtWidgets.QStyleOptionViewItem,
        index: QtCore.QModelIndex,
    ) -> None:
        item: _ImageItem | None = index.data(QtCore.Qt.ItemDataRole.UserRole)
        if item is None:
            return

        t = THEME.tokens
        painter.save()
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)

        card = option.rect.adjusted(3, 3, -3, -3)
        selected = bool(option.state & QtWidgets.QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QtWidgets.QStyle.StateFlag.State_MouseOver)
        is_conflict = self._owner.is_cross_column_conflict(item.canon_key)
        has_err = is_conflict or item.status in ("missing", "corrupt")

        if selected:
            bg = qcolor(t.surface_active)
            border = qcolor(t.border_focus)
        elif has_err:
            bg = qcolor(t.err_bg)
            border = qcolor(t.err)
        elif hovered:
            bg = qcolor(t.surface_hover)
            border = qcolor(t.border_glass)
        else:
            bg = qcolor(t.glass_card)
            border = qcolor(t.border_subtle)

        painter.setBrush(bg)
        painter.setPen(QtGui.QPen(border, 1.5 if (selected or has_err) else 1.0))
        painter.drawRoundedRect(QtCore.QRectF(card), 10.0, 10.0)

        # Thumbnail box (96x72)
        tw, th = 96, 72
        tx = card.left() + 8
        ty = card.top() + (card.height() - th) // 2
        trect = QtCore.QRect(tx, ty, tw, th)

        clip_path = QtGui.QPainterPath()
        clip_path.addRoundedRect(QtCore.QRectF(trect), 7.0, 7.0)
        painter.save()
        painter.setClipPath(clip_path)
        painter.fillRect(trect, qcolor(t.surface_input))
        if item.thumb_pixmap is None and item.thumb_image is not None and not item.thumb_image.isNull():
            item.thumb_pixmap = QtGui.QPixmap.fromImage(item.thumb_image)
        if item.thumb_pixmap is not None and not item.thumb_pixmap.isNull():
            scaled = item.thumb_pixmap.scaled(
                trect.size(),
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            px = trect.x() + (trect.width() - scaled.width()) // 2
            py = trect.y() + (trect.height() - scaled.height()) // 2
            painter.drawPixmap(px, py, scaled)
        else:
            lbl = "检测中…" if item.status == "pending" else ("路径缺失" if item.status == "missing" else "图片损坏")
            painter.setFont(ui_font(8, bold=True))
            painter.setPen(qcolor(t.err if item.status in ("missing", "corrupt") else t.ink_muted))
            painter.drawText(trect.adjusted(4, 4, -4, -4), QtCore.Qt.AlignmentFlag.AlignCenter, lbl)
        painter.restore()
        painter.setPen(QtGui.QPen(qcolor(t.border_subtle), 1.0))
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QtCore.QRectF(trect), 7.0, 7.0)

        # Right side text
        left_x = trect.right() + 10
        right_x = card.right() - 10
        avail_w = max(30, right_x - left_x)

        # Row 1: status pill on right + bold filename on left
        y1 = card.top() + 8
        if is_conflict:
            s_text, s_bg, s_fg = "跨两栏冲突", t.err_bg, t.err
        elif item.status == "missing":
            s_text, s_bg, s_fg = "路径不存在", t.err_bg, t.err
        elif item.status == "corrupt":
            s_text, s_bg, s_fg = "图片损坏", t.err_bg, t.err
        elif item.status == "pending":
            s_text, s_bg, s_fg = "校验中", t.soft_bg, t.soft_fg
        else:
            dim_txt = f"{item.dimensions[0]}×{item.dimensions[1]}" if item.dimensions else "可用"
            s_text, s_bg, s_fg = dim_txt, t.ok_bg, t.ok

        f_pill = ui_font(8, bold=True)
        fm_pill = QtGui.QFontMetrics(f_pill)
        sw = fm_pill.horizontalAdvance(s_text) + 14
        s_rect = QtCore.QRectF(right_x - sw, y1, sw, 19)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(qcolor(s_bg))
        painter.drawRoundedRect(s_rect, 9.0, 9.0)
        painter.setFont(f_pill)
        painter.setPen(qcolor(s_fg))
        painter.drawText(s_rect, QtCore.Qt.AlignmentFlag.AlignCenter, s_text)

        f_name = ui_font(9, bold=True)
        fm_name = QtGui.QFontMetrics(f_name)
        name_w = max(20, int(s_rect.left() - left_x - 6))
        painter.setFont(f_name)
        painter.setPen(qcolor(t.ink_primary))
        painter.drawText(
            QtCore.QRectF(left_x, y1, name_w, 20),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_name.elidedText(item.name, QtCore.Qt.TextElideMode.ElideMiddle, name_w),
        )

        # Row 2: directory (disambiguates same-named files in different dirs)
        y2 = y1 + 24
        f_sub = ui_font(8, bold=False)
        fm_sub = QtGui.QFontMetrics(f_sub)
        painter.setFont(f_sub)
        painter.setPen(qcolor(t.ink_muted))
        painter.drawText(
            QtCore.QRectF(left_x, y2, avail_w, 18),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_sub.elidedText(item.directory or item.full_path, QtCore.Qt.TextElideMode.ElideMiddle, avail_w),
        )

        # Row 3: error reason or subtle action hint
        y3 = y2 + 21
        if is_conflict:
            note = "同一张图同时存在于主角与排除栏，请移除一侧"
            color_hex = t.err
        elif item.status in ("missing", "corrupt"):
            note = item.error_msg
            color_hex = t.err
        else:
            note = "双击放大查看 · 按 EXIF 方向展示"
            color_hex = t.ink_muted
        painter.setPen(qcolor(color_hex))
        painter.drawText(
            QtCore.QRectF(left_x, y3, avail_w, 18),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_sub.elidedText(note, QtCore.Qt.TextElideMode.ElideRight, avail_w),
        )

        painter.restore()


class _DropGalleryListView(QtWidgets.QListView):
    """QListView accepting local image file drag-and-drop."""

    files_dropped = QtCore.Signal(list)

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragDropMode(QtWidgets.QAbstractItemView.DragDropMode.DropOnly)

    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QtGui.QDragMoveEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event: QtGui.QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths: list[str] = []
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    local = url.toLocalFile()
                    if local:
                        paths.append(local)
            if paths:
                self.files_dropped.emit(paths)
                event.acceptProposedAction()
                return
        super().dropEvent(event)


# --------------------------------------------------------------------------- Main Dialog
class ReferenceGalleryDialog(QtWidgets.QDialog):
    """Dual-column character reference & avoid-reference image manager for MAD Step 6.

    Parameters
    ----------
    references:
        Read-only iterable of local image path strings for the target character.
    avoid_references:
        Read-only iterable of local image path strings for confusable characters.
    character:
        Initial character display name.
    parent:
        Optional parent widget.
    """

    def __init__(
        self,
        references: Iterable[str] | None,
        avoid_references: Iterable[str] | None,
        character: str = "",
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("角色参考图 · 歌紡ぎ")
        self.resize(1180, 720)
        self.setMinimumSize(860, 540)

        # Public output: dict on accept(), None on cancel/close
        self.result_data: dict[str, Any] | None = None

        self._initial_character: str = str(character or "").strip()
        self._ref_items: list[_ImageItem] = []
        self._avoid_items: list[_ImageItem] = []
        self._probe_gen: int = 0
        self._dialog_closed: bool = False
        self._init_dedup_count: int = 0

        self._prober = _AsyncImageProber(self)
        self._prober.item_probed.connect(self._on_item_probed)

        # Theme & widget registries
        self._theme_connected: bool = False
        self._owns_local_qss: bool = False
        self._themed_badges: list[_BadgePill] = []
        self._themed_hints: list[_HintBadge] = []

        self._load_initial_lists(references or [], avoid_references or [])
        self._build_ui()
        self._apply_theme_styles()
        THEME.changed.connect(self._on_theme_changed)
        self._theme_connected = True

        self._sync_models_and_validation()
        if self._init_dedup_count > 0:
            self._show_info_banner(f"已按路径自动去重 {self._init_dedup_count} 张重复项（保留原顺序）。")

    # ------------------------------------------------------------------ Initial loading
    def _make_item(self, path_str: str) -> _ImageItem | None:
        full = normalize_full_path(path_str)
        key = canonical_path_key(full)
        if not full or not key:
            return None
        p = Path(full)
        return _ImageItem(
            full_path=full,
            canon_key=key,
            name=p.name or full,
            directory=str(p.parent) if p.parent != p else "",
        )

    def _load_initial_lists(self, refs: Iterable[str], avoids: Iterable[str]) -> None:
        seen_ref: set[str] = set()
        for raw in refs:
            if not isinstance(raw, str):
                continue
            item = self._make_item(raw)
            if item is None:
                continue
            if item.canon_key in seen_ref:
                self._init_dedup_count += 1
                continue
            seen_ref.add(item.canon_key)
            self._ref_items.append(item)

        seen_avoid: set[str] = set()
        for raw in avoids:
            if not isinstance(raw, str):
                continue
            item = self._make_item(raw)
            if item is None:
                continue
            if item.canon_key in seen_avoid:
                self._init_dedup_count += 1
                continue
            seen_avoid.add(item.canon_key)
            self._avoid_items.append(item)

        self._probe_items(self._ref_items + self._avoid_items)

    def _probe_items(self, items: list[_ImageItem]) -> None:
        pending = [it for it in items if it.status == "pending"]
        if not pending:
            return
        if len(pending) <= SYNC_PROBE_LIMIT:
            for it in pending:
                status, err, dims, thumb = probe_image_thumbnail(it.full_path)
                it.status = status
                it.error_msg = err
                it.dimensions = dims
                it.thumb_image = thumb
                it.thumb_pixmap = None
        else:
            self._probe_gen += 1
            gen = self._probe_gen
            tasks = [(it.canon_key, it.full_path) for it in pending]
            self._prober.enqueue(gen, tasks)

    def _ensure_all_probed_sync(self) -> None:
        for it in self._ref_items + self._avoid_items:
            if it.status == "pending":
                status, err, dims, thumb = probe_image_thumbnail(it.full_path)
                it.status = status
                it.error_msg = err
                it.dimensions = dims
                it.thumb_image = thumb
                it.thumb_pixmap = None

    def _on_item_probed(
        self,
        gen: int,
        canon_key: str,
        status: str,
        error_msg: str,
        dims: Any,
        thumb: Any,
    ) -> None:
        if self._dialog_closed or gen != self._probe_gen:
            return
        updated = False
        for it in self._ref_items + self._avoid_items:
            if it.canon_key == canon_key and it.status == "pending":
                it.status = status
                it.error_msg = error_msg
                it.dimensions = dims
                it.thumb_image = thumb
                it.thumb_pixmap = None
                updated = True
        if updated:
            self._ref_model.notify_all()
            self._avoid_model.notify_all()
            self._refresh_validation_banner()

    # ------------------------------------------------------------------ UI helpers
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
        title_lbl = QtWidgets.QLabel("角色参考图", self)
        title_lbl.setProperty("role", "page-title")
        header.addWidget(title_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(
            self._make_hint(
                "每张参考图应为单人清晰正脸/半身图（建议 2–4 张不同角度与光照）。\n"
                "本窗口仅执行本地文件与解码校验，不加载或下载 AI 模型；人脸检测与相似度匹配仍由后端负责。\n"
                "「移除」与「清空」仅从本次列表移除，绝不删除磁盘原文件。",
                self,
            ),
            0,
            QtCore.Qt.AlignmentFlag.AlignVCenter,
        )
        header.addStretch(1)

        self.summary_badge = self._make_badge("主角 0 · 排除 0", "info", self)
        header.addWidget(self.summary_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # Top character + concise single-person reminder card
        top_card = GlassCard(parent=self)
        if top_card.layout() is not None:
            top_card.layout().setContentsMargins(14, 10, 14, 10)
        top_row = QtWidgets.QHBoxLayout()
        top_row.setSpacing(10)

        char_lbl = QtWidgets.QLabel("主角名称", top_card)
        char_lbl.setProperty("role", "muted")
        top_row.addWidget(char_lbl, 0)

        self.character_edit = QtWidgets.QLineEdit(self._initial_character, top_card)
        self.character_edit.setPlaceholderText("例如：空门苍（仅用于显示与搜索）")
        self.character_edit.setMaximumWidth(260)
        top_row.addWidget(self.character_edit, 0)

        self.reminder_lbl = QtWidgets.QLabel(
            "请提供单人图，支持直接拖放。",
            top_card,
        )
        self.reminder_lbl.setProperty("role", "muted")
        self.reminder_lbl.setWordWrap(True)
        top_row.addWidget(self.reminder_lbl, 1)

        self.btn_clear_all = PillButton("清空全部", variant="ghost", parent=top_card)
        self.btn_clear_all.setToolTip("仅清空本次两栏列表以清除参考图配置，绝不删除源文件")
        self.btn_clear_all.clicked.connect(self.clear_all)
        top_row.addWidget(self.btn_clear_all, 0)
        top_card.body.addLayout(top_row)
        root.addWidget(top_card)

        # Validation / info banners
        self.error_banner = QtWidgets.QLabel("", self)
        self.error_banner.setWordWrap(True)
        self.error_banner.setVisible(False)
        root.addWidget(self.error_banner)

        self.info_banner = QtWidgets.QLabel("", self)
        self.info_banner.setWordWrap(True)
        self.info_banner.setVisible(False)
        root.addWidget(self.info_banner)

        # Dual columns splitter
        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter, 1)

        # Left column: protagonist references
        self.ref_badge = self._make_badge("0 张", "info", splitter)
        ref_card = GlassCard("主角参考图", badge=self.ref_badge, parent=splitter)
        self._attach_card_hint(ref_card, "放入同一主角的 2–4 张单人清晰照；拖放或点击「添加多图」追加，保留原顺序。")
        ref_card.body.setSpacing(7)

        ref_bar = QtWidgets.QHBoxLayout()
        ref_bar.setSpacing(6)
        self.btn_add_ref = PillButton("添加图片…", variant="soft", parent=ref_card)
        self.btn_add_ref.clicked.connect(lambda: self._browse_and_add("references"))
        self.btn_move_to_avoid = PillButton("移至排除 →", variant="default", parent=ref_card)
        self.btn_move_to_avoid.clicked.connect(lambda: self._move_selected("references"))
        self.btn_zoom_ref = PillButton("放大查看", variant="ghost", parent=ref_card)
        self.btn_zoom_ref.clicked.connect(lambda: self._zoom_selected("references"))
        self.btn_remove_ref = PillButton("移除", variant="danger", parent=ref_card)
        self.btn_remove_ref.setToolTip("仅从本次列表移除，不删除原文件")
        self.btn_remove_ref.clicked.connect(lambda: self._remove_selected("references"))
        for b in (self.btn_add_ref, self.btn_move_to_avoid, self.btn_zoom_ref, self.btn_remove_ref):
            ref_bar.addWidget(b, 0)
        ref_bar.addStretch(1)
        ref_card.body.addLayout(ref_bar)

        self._ref_stack = QtWidgets.QStackedWidget(ref_card)
        ref_card.body.addWidget(self._ref_stack, 1)

        self._ref_model = _GalleryListModel(self)
        self._ref_delegate = _GalleryItemDelegate(self, "references", self)
        self.ref_list = _DropGalleryListView(self._ref_stack)
        self.ref_list.setModel(self._ref_model)
        self.ref_list.setItemDelegate(self._ref_delegate)
        self.ref_list.setUniformItemSizes(True)
        self.ref_list.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.ref_list.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.ref_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.ref_list.setMouseTracking(True)
        self.ref_list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.ref_list.files_dropped.connect(lambda paths: self.add_paths("references", paths))
        self.ref_list.doubleClicked.connect(lambda _idx: self._zoom_selected("references"))
        self.ref_list.selectionModel().selectionChanged.connect(self._update_column_buttons)
        self._ref_stack.addWidget(self.ref_list)

        self._ref_empty = self._make_drop_empty_placeholder(
            "尚未添加主角参考图",
            "拖放图片到此处，或点击「添加图片…」选择同一角色的单人照。\n全空确认可清除已有参考图配置。",
            "references",
            self._ref_stack,
        )
        self._ref_stack.addWidget(self._ref_empty)
        splitter.addWidget(ref_card)

        # Right column: avoid references
        self.avoid_badge = self._make_badge("0 张", "muted", splitter)
        avoid_card = GlassCard("排除图", badge=self.avoid_badge, parent=splitter)
        self._attach_card_hint(avoid_card, "可选：放入发色/画风相近的其他角色单人照以降低误判。注意：排除图不可在无主角参考图时单独确认。")
        avoid_card.body.setSpacing(7)

        avoid_bar = QtWidgets.QHBoxLayout()
        avoid_bar.setSpacing(6)
        self.btn_add_avoid = PillButton("添加图片…", variant="soft", parent=avoid_card)
        self.btn_add_avoid.clicked.connect(lambda: self._browse_and_add("avoid_references"))
        self.btn_move_to_ref = PillButton("← 移至主角", variant="default", parent=avoid_card)
        self.btn_move_to_ref.clicked.connect(lambda: self._move_selected("avoid_references"))
        self.btn_zoom_avoid = PillButton("放大查看", variant="ghost", parent=avoid_card)
        self.btn_zoom_avoid.clicked.connect(lambda: self._zoom_selected("avoid_references"))
        self.btn_remove_avoid = PillButton("移除", variant="danger", parent=avoid_card)
        self.btn_remove_avoid.setToolTip("仅从本次列表移除，不删除原文件")
        self.btn_remove_avoid.clicked.connect(lambda: self._remove_selected("avoid_references"))
        for b in (self.btn_add_avoid, self.btn_move_to_ref, self.btn_zoom_avoid, self.btn_remove_avoid):
            avoid_bar.addWidget(b, 0)
        avoid_bar.addStretch(1)
        avoid_card.body.addLayout(avoid_bar)

        self._avoid_stack = QtWidgets.QStackedWidget(avoid_card)
        avoid_card.body.addWidget(self._avoid_stack, 1)

        self._avoid_model = _GalleryListModel(self)
        self._avoid_delegate = _GalleryItemDelegate(self, "avoid_references", self)
        self.avoid_list = _DropGalleryListView(self._avoid_stack)
        self.avoid_list.setModel(self._avoid_model)
        self.avoid_list.setItemDelegate(self._avoid_delegate)
        self.avoid_list.setUniformItemSizes(True)
        self.avoid_list.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.avoid_list.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.avoid_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.avoid_list.setMouseTracking(True)
        self.avoid_list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.avoid_list.files_dropped.connect(lambda paths: self.add_paths("avoid_references", paths))
        self.avoid_list.doubleClicked.connect(lambda _idx: self._zoom_selected("avoid_references"))
        self.avoid_list.selectionModel().selectionChanged.connect(self._update_column_buttons)
        self._avoid_stack.addWidget(self.avoid_list)

        self._avoid_empty = self._make_drop_empty_placeholder(
            "暂无易混淆角色排除图（可选）",
            "拖放图片到此处，或点击「添加图片…」加入容易与主角混淆的其他角色单人照。",
            "avoid_references",
            self._avoid_stack,
        )
        self._avoid_stack.addWidget(self._avoid_empty)
        splitter.addWidget(avoid_card)

        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([570, 570])

        # Footer
        footer = QtWidgets.QHBoxLayout()
        footer.setSpacing(8)
        self.footer_info_lbl = QtWidgets.QLabel("", self)
        self.footer_info_lbl.setProperty("role", "muted")
        self.footer_info_lbl.setWordWrap(True)
        footer.addWidget(self.footer_info_lbl, 1)

        self.btn_cancel = PillButton("取消", variant="ghost", parent=self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_confirm = PillButton("确认参考图", variant="primary", parent=self)
        self.btn_confirm.clicked.connect(self.accept)
        footer.addWidget(self.btn_cancel, 0)
        footer.addWidget(self.btn_confirm, 0)
        root.addLayout(footer)

    def _make_drop_empty_placeholder(
        self, title: str, subtitle: str, column: str, parent: QtWidgets.QWidget
    ) -> QtWidgets.QFrame:
        class _DropEmptyBox(QtWidgets.QFrame):
            def __init__(self, on_drop, p):
                super().__init__(p)
                self._on_drop = on_drop
                self.setAcceptDrops(True)
                self.setProperty("role", "glass-slot")

            def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:
                if event.mimeData().hasUrls():
                    event.acceptProposedAction()
                    return
                super().dragEnterEvent(event)

            def dragMoveEvent(self, event: QtGui.QDragMoveEvent) -> None:
                if event.mimeData().hasUrls():
                    event.acceptProposedAction()
                    return
                super().dragMoveEvent(event)

            def dropEvent(self, event: QtGui.QDropEvent) -> None:
                if event.mimeData().hasUrls():
                    paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile() and u.toLocalFile()]
                    if paths:
                        self._on_drop(paths)
                        event.acceptProposedAction()
                        return
                super().dropEvent(event)

        box = _DropEmptyBox(lambda paths: self.add_paths(column, paths), parent)
        lay = QtWidgets.QVBoxLayout(box)
        lay.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        lay.setSpacing(6)
        t_lbl = QtWidgets.QLabel(title, box)
        t_lbl.setProperty("role", "card-title")
        t_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        s_lbl = QtWidgets.QLabel(subtitle, box)
        s_lbl.setProperty("role", "muted")
        s_lbl.setWordWrap(True)
        s_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(t_lbl)
        lay.addWidget(s_lbl)
        return box

    # ------------------------------------------------------------------ Theming & Lifecycle
    def _apply_theme_styles(self) -> None:
        t = THEME.tokens
        app = QtWidgets.QApplication.instance()
        if app is not None and not app.styleSheet().strip():
            self._owns_local_qss = True
        if self._owns_local_qss:
            self.setStyleSheet(build_stylesheet(t))
        transparent_list = "QListView { background: transparent; border: none; outline: none; padding: 0px; }"
        self.ref_list.setStyleSheet(transparent_list)
        self.avoid_list.setStyleSheet(transparent_list)
        self.error_banner.setStyleSheet(
            f"background-color: {t.err_bg}; color: {t.err}; border-radius: 9px; padding: 7px 11px; font-size: 8.5pt; font-weight: 500;"
        )
        self.info_banner.setStyleSheet(
            f"background-color: {t.soft_bg}; color: {t.soft_fg}; border-radius: 9px; padding: 6px 11px; font-size: 8.5pt;"
        )
        for badge in self._themed_badges:
            badge.restyle()
        for hint in self._themed_hints:
            hint.restyle()
        self.ref_list.viewport().update()
        self.avoid_list.viewport().update()
        self.update()

    def _show_info_banner(self, text: str) -> None:
        self.info_banner.setText(text)
        self.info_banner.setVisible(bool(text))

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
        glow = QtGui.QRadialGradient(self.width() * 0.86, self.height() * 0.12, max(240, self.width() * 0.42))
        glow.setColorAt(0.0, QtGui.QColor(37, 116, 234, 22 if not t.is_dark else 34))
        glow.setColorAt(1.0, QtGui.QColor(37, 116, 234, 0))
        p.fillRect(self.rect(), glow)
        p.end()

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        focus = QtWidgets.QApplication.focusWidget()
        if focus is self.ref_list and event.key() == QtCore.Qt.Key.Key_Delete:
            self._remove_selected("references")
            return
        if focus is self.avoid_list and event.key() == QtCore.Qt.Key.Key_Delete:
            self._remove_selected("avoid_references")
            return
        super().keyPressEvent(event)

    def accept(self) -> None:
        self._ensure_all_probed_sync()
        errors = self.validate()
        if errors:
            self._refresh_validation_banner()
            return
        self.result_data = {
            "character": self.character_edit.text().strip(),
            "references": [it.full_path for it in self._ref_items],
            "avoid_references": [it.full_path for it in self._avoid_items],
        }
        super().accept()

    def reject(self) -> None:
        self.result_data = None
        super().reject()

    def done(self, result: int) -> None:
        self._dialog_closed = True
        self._probe_gen += 1
        try:
            self._prober.item_probed.disconnect(self._on_item_probed)
        except (RuntimeError, TypeError):
            pass
        self._prober.shutdown()
        if result != int(QtWidgets.QDialog.DialogCode.Accepted):
            self.result_data = None
        if self._theme_connected:
            try:
                THEME.changed.disconnect(self._on_theme_changed)
            except (RuntimeError, TypeError):
                pass
            self._theme_connected = False
        super().done(result)

    # ------------------------------------------------------------------ Public API
    def is_cross_column_conflict(self, canon_key: str) -> bool:
        ref_keys = {it.canon_key for it in self._ref_items}
        avoid_keys = {it.canon_key for it in self._avoid_items}
        return bool(canon_key and canon_key in ref_keys and canon_key in avoid_keys)

    def reference_paths(self) -> list[str]:
        return [it.full_path for it in self._ref_items]

    def avoid_paths(self) -> list[str]:
        return [it.full_path for it in self._avoid_items]

    def validate(self) -> list[dict[str, str]]:
        """Run local non-model validation and return a list of error dicts ``{code, message, path}``."""
        errors: list[dict[str, str]] = []
        ref_keys = {it.canon_key for it in self._ref_items}
        avoid_keys = {it.canon_key for it in self._avoid_items}
        overlap = ref_keys & avoid_keys

        for col_name, items in (("主角参考图", self._ref_items), ("排除图", self._avoid_items)):
            for it in items:
                if it.status == "missing":
                    errors.append(
                        {"code": "missing", "path": it.full_path, "message": f"{col_name}「{it.name}」路径不存在：{it.full_path}"}
                    )
                elif it.status == "corrupt":
                    errors.append(
                        {"code": "corrupt", "path": it.full_path, "message": f"{col_name}「{it.name}」无法解码：{it.error_msg}"}
                    )

        if overlap:
            for it in self._ref_items:
                if it.canon_key in overlap:
                    errors.append(
                        {
                            "code": "cross_column",
                            "path": it.full_path,
                            "message": f"同一张图片不能同时出现在主角参考图与排除图中：「{it.name}」",
                        }
                    )

        if self._avoid_items and not self._ref_items:
            errors.append(
                {
                    "code": "avoid_without_references",
                    "path": "",
                    "message": "排除图不可单独存在：请至少添加一张主角参考图，或清空排除图。",
                }
            )
        return errors

    def add_paths(self, column: str, paths: Iterable[str]) -> dict[str, int]:
        """Append local image paths to ``'references'`` or ``'avoid_references'`` preserving order.

        Deduplicates within the same column (case/slash insensitive on Windows) and prevents
        introducing cross-column duplicates via add/drop (with a clear info notice).
        """
        target = self._ref_items if column == "references" else self._avoid_items
        other = self._avoid_items if column == "references" else self._ref_items
        existing_same = {it.canon_key for it in target}
        existing_other = {it.canon_key for it in other}

        added: list[_ImageItem] = []
        dup_same = 0
        dup_other = 0
        for raw in paths:
            if not isinstance(raw, str) or not raw.strip():
                continue
            item = self._make_item(raw)
            if item is None:
                continue
            if item.canon_key in existing_same:
                dup_same += 1
                continue
            if item.canon_key in existing_other:
                dup_other += 1
                continue
            existing_same.add(item.canon_key)
            target.append(item)
            added.append(item)

        if added:
            self._probe_items(added)
        self._sync_models_and_validation()

        notes: list[str] = []
        if dup_same:
            notes.append(f"跳过 {dup_same} 张同栏重复图片")
        if dup_other:
            notes.append(f"忽略 {dup_other} 张已在另一栏的图片（如需更换分组请使用跨栏移动）")
        self._show_info_banner("；".join(notes))
        return {"added": len(added), "skipped_same": dup_same, "skipped_other": dup_other}

    def remove_indices(self, column: str, indices: Iterable[int]) -> int:
        """Remove selected entries from this dialog's list ONLY (never deletes disk files)."""
        target = self._ref_items if column == "references" else self._avoid_items
        idx_set = {i for i in indices if 0 <= i < len(target)}
        if not idx_set:
            return 0
        new_list = [it for i, it in enumerate(target) if i not in idx_set]
        if column == "references":
            self._ref_items = new_list
        else:
            self._avoid_items = new_list
        self._show_info_banner("")
        self._sync_models_and_validation()
        return len(idx_set)

    def move_indices(self, from_column: str, indices: Iterable[int]) -> int:
        """Move selected items to the opposite column, preserving relative order."""
        src = self._ref_items if from_column == "references" else self._avoid_items
        dst = self._avoid_items if from_column == "references" else self._ref_items
        idx_list = sorted({i for i in indices if 0 <= i < len(src)})
        if not idx_list:
            return 0

        dst_keys = {it.canon_key for it in dst}
        moved = [src[i] for i in idx_list]
        idx_set = set(idx_list)
        rem = [it for i, it in enumerate(src) if i not in idx_set]
        for it in moved:
            if it.canon_key not in dst_keys:
                dst.append(it)
                dst_keys.add(it.canon_key)

        if from_column == "references":
            self._ref_items = rem
        else:
            self._avoid_items = rem
        self._show_info_banner("")
        self._sync_models_and_validation()
        return len(moved)

    def clear_all(self) -> None:
        """Clear both columns in this session (never deletes disk files)."""
        if not self._ref_items and not self._avoid_items:
            return
        self._ref_items.clear()
        self._avoid_items.clear()
        self._show_info_banner("已清空本次参考图列表（源文件未做任何删除或修改）。")
        self._sync_models_and_validation()

    def open_zoom_for(self, column: str, row: int) -> bool:
        """Open EXIF-oriented lightbox for item at ``row`` in ``column``."""
        items = self._ref_items if column == "references" else self._avoid_items
        if not (0 <= row < len(items)):
            return False
        it = items[row]
        img, err = load_image_with_exif(it.full_path)
        if img is None:
            self._show_info_banner(f"无法放大查看「{it.name}」：{err}")
            return False
        viewer = _ImageZoomDialog(it.full_path, img, self)
        viewer.exec()
        return True

    # ------------------------------------------------------------------ Internal slots
    def _browse_and_add(self, column: str) -> None:
        title = "选择主角单人参考图" if column == "references" else "选择易混淆角色排除图"
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(self, title, "", IMAGE_FILE_FILTER)
        if paths:
            self.add_paths(column, paths)

    def _selected_rows(self, column: str) -> list[int]:
        view = self.ref_list if column == "references" else self.avoid_list
        return sorted({idx.row() for idx in view.selectionModel().selectedIndexes()})

    def _remove_selected(self, column: str) -> None:
        self.remove_indices(column, self._selected_rows(column))

    def _move_selected(self, column: str) -> None:
        self.move_indices(column, self._selected_rows(column))

    def _zoom_selected(self, column: str) -> None:
        rows = self._selected_rows(column)
        if rows:
            self.open_zoom_for(column, rows[0])

    def _sync_models_and_validation(self) -> None:
        self._ref_model.set_items(self._ref_items)
        self._avoid_model.set_items(self._avoid_items)
        self._ref_stack.setCurrentIndex(0 if self._ref_items else 1)
        self._avoid_stack.setCurrentIndex(0 if self._avoid_items else 1)

        self.ref_badge.set_tone("info" if self._ref_items else "muted", f"{len(self._ref_items)} 张")
        self.avoid_badge.set_tone("info" if self._avoid_items else "muted", f"{len(self._avoid_items)} 张")
        self.summary_badge.set_tone(
            "info" if (self._ref_items or self._avoid_items) else "muted",
            f"主角 {len(self._ref_items)} · 排除 {len(self._avoid_items)}",
        )
        self.btn_clear_all.setEnabled(bool(self._ref_items or self._avoid_items))
        self._update_column_buttons()
        self._refresh_validation_banner()

    def _update_column_buttons(self) -> None:
        ref_sel = self._selected_rows("references")
        avoid_sel = self._selected_rows("avoid_references")
        self.btn_move_to_avoid.setEnabled(bool(ref_sel))
        self.btn_zoom_ref.setEnabled(len(ref_sel) == 1)
        self.btn_remove_ref.setEnabled(bool(ref_sel))
        self.btn_move_to_ref.setEnabled(bool(avoid_sel))
        self.btn_zoom_avoid.setEnabled(len(avoid_sel) == 1)
        self.btn_remove_avoid.setEnabled(bool(avoid_sel))

    def _refresh_validation_banner(self) -> None:
        errors = self.validate()
        if errors:
            lines = [f"• {e['message']}" for e in errors[:5]]
            if len(errors) > 5:
                lines.append(f"• 另有 {len(errors) - 5} 项校验问题，请修正后再确认。")
            self.error_banner.setText("\n".join(lines))
            self.error_banner.setVisible(True)
            self.footer_info_lbl.setText(f"存在 {len(errors)} 项本地校验问题，修正后方可确认。")
        else:
            self.error_banner.setVisible(False)
            if not self._ref_items and not self._avoid_items:
                self.footer_info_lbl.setText("当前两栏均为空；确认后将清除参考图配置，源文件不受影响。")
            else:
                self.footer_info_lbl.setText("本地校验通过（单人人脸检测仍由后端执行）；取消不会修改原配置。")


# --------------------------------------------------------------------------- Standalone Demo
def _build_demo_images(tmp_dir: Path) -> tuple[list[str], list[str]]:
    a_dir = tmp_dir / "[Demo] 夢見鳥"
    b_dir = tmp_dir / "other"
    a_dir.mkdir(parents=True, exist_ok=True)
    b_dir.mkdir(parents=True, exist_ok=True)

    def _save_card(path: Path, color: str, label: str) -> str:
        img = QtGui.QImage(240, 320, QtGui.QImage.Format.Format_RGB32)
        img.fill(QtGui.QColor(color))
        p = QtGui.QPainter(img)
        p.setPen(QtGui.QColor("#FFFFFF"))
        p.setFont(QtGui.QFont("Microsoft YaHei UI", 16, QtGui.QFont.Weight.Bold))
        p.drawText(img.rect(), QtCore.Qt.AlignmentFlag.AlignCenter, label)
        p.end()
        img.save(str(path), "PNG")
        return str(path)

    r1 = _save_card(a_dir / "空門蒼 [01].png", "#2574EA", "空门苍 正面")
    r2 = _save_card(a_dir / "空門蒼 [02].png", "#0EA5E9", "空门苍 侧面")
    a1 = _save_card(b_dir / "空門蒼 [01].png", "#8B5CF6", "易混角色")
    return [r1, r2], [a1]


if __name__ == "__main__":
    import json
    import sys
    import tempfile

    app = QtWidgets.QApplication(sys.argv)
    THEME.apply_to_app()
    with tempfile.TemporaryDirectory(prefix="utatsumugi_ref_demo_") as tmp:
        demo_refs, demo_avoid = _build_demo_images(Path(tmp))
        dlg = ReferenceGalleryDialog(demo_refs, demo_avoid, character="空门苍")
        accepted = dlg.exec() == int(QtWidgets.QDialog.DialogCode.Accepted)
        print(json.dumps({"accepted": accepted, "result_data": dlg.result_data}, ensure_ascii=False, indent=2))
