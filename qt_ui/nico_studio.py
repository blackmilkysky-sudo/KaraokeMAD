"""Native Qt widgets for the NicoKara-grade gradient/dual-outline studio in Step 5."""
from __future__ import annotations

from typing import Any

from PySide6 import QtCore, QtGui, QtWidgets

import n3_model
from qt_ui.theme import THEME
from qt_ui.widgets import PillButton, ToggleSwitch


def make_brush_swatch_icon(brush: n3_model.BrushSpec, width: int = 24, height: int = 16) -> QtGui.QIcon:
    """Create a crisp mini swatch icon representing either solid color or multi-stop gradient."""
    pm = QtGui.QPixmap(width, height)
    pm.fill(QtCore.Qt.GlobalColor.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    rect = QtCore.QRectF(1.0, 1.0, width - 2.0, height - 2.0)
    if brush.mode == "gradient" and len(brush.stops) >= 2:
        grad = QtGui.QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        for stop in brush.stops:
            grad.setColorAt(stop.position, QtGui.QColor(stop.color))
        fill = QtGui.QBrush(grad)
    else:
        fill = QtGui.QBrush(QtGui.QColor(brush.solid_color))
    p.setBrush(fill)
    p.setPen(QtGui.QPen(QtGui.QColor(0, 0, 0, 85), 1.0))
    p.drawRoundedRect(rect, 4.0, 4.0)
    p.end()
    return QtGui.QIcon(pm)


class GradientStripWidget(QtWidgets.QWidget):
    """Interactive multi-stop gradient preview bar with draggable stop handles."""

    stop_selected = QtCore.Signal(int)
    stop_moved = QtCore.Signal(int, float)
    stop_double_clicked = QtCore.Signal(int)

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._brush = n3_model.BrushSpec()
        self._selected = 0
        self._dragging = -1
        self.setFixedHeight(36)
        self.setMinimumWidth(180)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.setToolTip("点击或拖动色标调整位置，双击色标修改颜色")
        THEME.changed.connect(self._on_theme_changed)

    def _on_theme_changed(self, _tokens: Any = None) -> None:
        self.update()

    def set_brush(self, brush: n3_model.BrushSpec, selected_index: int = 0) -> None:
        self._brush = brush
        self._selected = max(0, min(len(brush.stops) - 1, selected_index)) if brush.stops else 0
        self.update()

    def set_selected(self, index: int) -> None:
        if self._brush.stops:
            self._selected = max(0, min(len(self._brush.stops) - 1, index))
            self.update()

    def _bar_rect(self) -> QtCore.QRectF:
        return QtCore.QRectF(10.0, 4.0, max(20.0, self.width() - 20.0), 20.0)

    def _pos_to_x(self, pos: float) -> float:
        r = self._bar_rect()
        return r.left() + max(0.0, min(1.0, pos)) * r.width()

    def _x_to_pos(self, x: float) -> float:
        r = self._bar_rect()
        if r.width() <= 1.0:
            return 0.0
        return max(0.0, min(1.0, (x - r.left()) / r.width()))

    def _hit_stop(self, x: float) -> int:
        if self._brush.mode != "gradient" or not self._brush.stops:
            return -1
        best_i = -1
        best_d = 14.0
        for i, stop in enumerate(self._brush.stops):
            d = abs(self._pos_to_x(stop.position) - x)
            if d < best_d:
                best_d = d
                best_i = i
        return best_i

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        r = self._bar_rect()
        t = THEME.tokens

        # Gradient or solid fill bar
        if self._brush.mode == "gradient" and len(self._brush.stops) >= 2:
            grad = QtGui.QLinearGradient(r.left(), r.center().y(), r.right(), r.center().y())
            for stop in self._brush.stops:
                grad.setColorAt(stop.position, QtGui.QColor(stop.color))
            p.setBrush(QtGui.QBrush(grad))
        else:
            p.setBrush(QtGui.QBrush(QtGui.QColor(self._brush.solid_color)))
        p.setPen(QtGui.QPen(QtGui.QColor(t.border_subtle), 1.0))
        p.drawRoundedRect(r, 6.0, 6.0)

        # Draw stop handles in gradient mode
        if self._brush.mode == "gradient":
            for i, stop in enumerate(self._brush.stops):
                cx = self._pos_to_x(stop.position)
                cy = r.bottom() + 4.0
                is_sel = i == self._selected
                radius = 5.5 if is_sel else 4.2
                p.setBrush(QtGui.QColor(stop.color))
                pen_col = QtGui.QColor(t.accent) if is_sel else QtGui.QColor(t.ink_secondary)
                p.setPen(QtGui.QPen(pen_col, 2.2 if is_sel else 1.2))
                p.drawEllipse(QtCore.QPointF(cx, cy), radius, radius)
        p.end()

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            idx = self._hit_stop(event.position().x())
            if idx >= 0:
                self._selected = idx
                self._dragging = idx
                self.stop_selected.emit(idx)
                self.update()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        if self._dragging >= 0 and self._brush.mode == "gradient":
            pos = round(self._x_to_pos(event.position().x()), 3)
            self.stop_moved.emit(self._dragging, pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        self._dragging = -1
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QtGui.QMouseEvent) -> None:
        idx = self._hit_stop(event.position().x())
        if idx >= 0:
            self._selected = idx
            self.stop_double_clicked.emit(idx)
            event.accept()
            return
        if self._brush.mode == "solid":
            self.stop_double_clicked.emit(-1)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class NicoBrushEditor(QtWidgets.QWidget):
    """Compact 6-brush NicoKara Maker 3 solid/gradient editor."""

    changed = QtCore.Signal()

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._preset: n3_model.NicoStylePreset = n3_model.builtin_presets()[0]
        self._brush_key: str = "before_fill"
        self._stop_index: int = 0
        self._updating: bool = False

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        # 2x3 grid of NicoKara 6-brush selector chips
        grid = QtWidgets.QGridLayout()
        grid.setSpacing(6)
        self._chip_btns: dict[str, PillButton] = {}
        for idx, (key, _n3_idx, label, _sname) in enumerate(n3_model.BRUSH_SLOTS):
            short = label.replace(" · ", "\n")
            btn = PillButton(short, variant="default", parent=self)
            btn.setCheckable(True)
            btn.setMinimumHeight(38)
            btn.clicked.connect(lambda _checked=False, k=key: self.select_brush(k))
            self._chip_btns[key] = btn
            grid.addWidget(btn, idx // 3, idx % 3)
        lay.addLayout(grid)

        # Mode toggle + gradient angle
        mode_row = QtWidgets.QHBoxLayout()
        mode_row.setSpacing(8)
        self.sw_gradient = ToggleSwitch(True, "线性渐变", parent=self)
        self.sw_gradient.toggled.connect(self._on_mode_toggled)
        self.angle_combo = QtWidgets.QComboBox(self)
        self.angle_combo.addItem("垂直 90°", 90.0)
        self.angle_combo.addItem("斜角 45°", 45.0)
        self.angle_combo.addItem("水平 0°", 0.0)
        self.angle_combo.currentIndexChanged.connect(self._on_angle_changed)
        mode_row.addWidget(self.sw_gradient)
        mode_row.addStretch(1)
        mode_row.addWidget(self.angle_combo)
        lay.addLayout(mode_row)

        # Interactive gradient strip
        self.strip = GradientStripWidget(self)
        self.strip.stop_selected.connect(self._on_strip_selected)
        self.strip.stop_moved.connect(self._on_strip_moved)
        self.strip.stop_double_clicked.connect(self._on_strip_double_clicked)
        lay.addWidget(self.strip)

        # Stop picker + color / add / remove buttons
        stop_row = QtWidgets.QHBoxLayout()
        stop_row.setSpacing(6)
        self.stop_combo = QtWidgets.QComboBox(self)
        self.stop_combo.setMinimumWidth(118)
        self.stop_combo.currentIndexChanged.connect(self._on_stop_combo)
        self.btn_pick = PillButton("选色…", variant="soft", parent=self)
        self.btn_pick.clicked.connect(self._pick_current_color)
        self.btn_add = PillButton("+色标", variant="ghost", parent=self)
        self.btn_add.setToolTip("在当前色标旁插入一个新的渐变色标")
        self.btn_add.clicked.connect(self._add_stop)
        self.btn_del = PillButton("-删", variant="ghost", parent=self)
        self.btn_del.setToolTip("删除当前选中的渐变色标（至少保留 2 个）")
        self.btn_del.clicked.connect(self._remove_stop)
        stop_row.addWidget(self.stop_combo, 1)
        stop_row.addWidget(self.btn_pick)
        stop_row.addWidget(self.btn_add)
        stop_row.addWidget(self.btn_del)
        lay.addLayout(stop_row)

        self.set_preset(self._preset)

    @property
    def current_brush(self) -> n3_model.BrushSpec:
        return self._preset.brush(self._brush_key)

    def set_preset(self, preset: n3_model.NicoStylePreset) -> None:
        self._preset = preset
        self._refresh_chips()
        self.select_brush(self._brush_key, emit=False)

    def _refresh_chips(self) -> None:
        for key, btn in self._chip_btns.items():
            b = self._preset.brush(key)
            btn.setIcon(make_brush_swatch_icon(b, 20, 16))
            btn.setIconSize(QtCore.QSize(20, 16))
            active = key == self._brush_key
            btn.setChecked(active)
            btn.set_variant("soft" if active else "default")

    def select_brush(self, key: str, emit: bool = False) -> None:
        if key not in self._chip_btns:
            return
        self._brush_key = key
        self._stop_index = 0
        self._sync_editor_controls()
        self._refresh_chips()

    def _sync_editor_controls(self) -> None:
        self._updating = True
        try:
            b = self.current_brush
            is_grad = b.mode == "gradient"
            self.sw_gradient.setChecked(is_grad, animate=False)
            self.angle_combo.setVisible(is_grad)
            # Match closest angle item
            ang_idx = 0
            for i in range(self.angle_combo.count()):
                if abs(float(self.angle_combo.itemData(i)) - b.angle) < 15.0:
                    ang_idx = i
                    break
            self.angle_combo.setCurrentIndex(ang_idx)

            self.stop_combo.clear()
            if is_grad:
                for i, stop in enumerate(b.stops):
                    self.stop_combo.addItem(f"{stop.position:.0%}  {stop.color}", i)
                self._stop_index = max(0, min(len(b.stops) - 1, self._stop_index))
                self.stop_combo.setCurrentIndex(self._stop_index)
                self.stop_combo.setEnabled(True)
                self.btn_add.setVisible(True)
                self.btn_del.setVisible(True)
                self.btn_del.setEnabled(len(b.stops) > 2)
                self.btn_pick.setText("选色…")
                self.btn_pick.setIcon(
                    make_brush_swatch_icon(
                        n3_model.BrushSpec("solid", b.stops[self._stop_index].color), 16, 14
                    )
                )
            else:
                self.stop_combo.addItem(f"纯色  {b.solid_color}", -1)
                self.stop_combo.setEnabled(False)
                self.btn_add.setVisible(False)
                self.btn_del.setVisible(False)
                self.btn_pick.setText("选色…")
                self.btn_pick.setIcon(make_brush_swatch_icon(b, 16, 14))

            self.strip.set_brush(b, self._stop_index)
        finally:
            self._updating = False

    def _on_mode_toggled(self, checked: bool) -> None:
        if self._updating:
            return
        b = self.current_brush
        b.mode = "gradient" if checked else "solid"
        if b.mode == "gradient" and len(b.stops) < 2:
            c = QtGui.QColor(b.solid_color)
            b.stops = [
                n3_model.GradientStop(0.0, c.lighter(115).name().upper()),
                n3_model.GradientStop(1.0, c.darker(115).name().upper()),
            ]
        self._sync_editor_controls()
        self._refresh_chips()
        self.changed.emit()

    def _on_angle_changed(self, _index: int) -> None:
        if self._updating:
            return
        val = self.angle_combo.currentData()
        if val is not None:
            self.current_brush.angle = float(val)
            self.changed.emit()

    def _on_stop_combo(self, idx: int) -> None:
        if self._updating or idx < 0:
            return
        self._stop_index = idx
        self.strip.set_selected(idx)
        b = self.current_brush
        if b.mode == "gradient" and idx < len(b.stops):
            self.btn_pick.setIcon(
                make_brush_swatch_icon(n3_model.BrushSpec("solid", b.stops[idx].color), 16, 14)
            )

    def _on_strip_selected(self, idx: int) -> None:
        self._stop_index = idx
        self._updating = True
        try:
            if 0 <= idx < self.stop_combo.count():
                self.stop_combo.setCurrentIndex(idx)
        finally:
            self._updating = False
        b = self.current_brush
        if b.mode == "gradient" and 0 <= idx < len(b.stops):
            self.btn_pick.setIcon(
                make_brush_swatch_icon(n3_model.BrushSpec("solid", b.stops[idx].color), 16, 14)
            )

    def _on_strip_moved(self, idx: int, new_pos: float) -> None:
        b = self.current_brush
        if b.mode != "gradient" or not (0 <= idx < len(b.stops)):
            return
        target = b.stops[idx]
        target.position = new_pos
        b.stops.sort(key=lambda s: s.position)
        self._stop_index = b.stops.index(target)
        self._sync_editor_controls()
        self._refresh_chips()
        self.changed.emit()

    def _on_strip_double_clicked(self, idx: int) -> None:
        if idx >= 0:
            self._stop_index = idx
        self._pick_current_color()

    def _pick_current_color(self) -> None:
        b = self.current_brush
        if b.mode == "gradient" and 0 <= self._stop_index < len(b.stops):
            cur = QtGui.QColor(b.stops[self._stop_index].color)
            col = QtWidgets.QColorDialog.getColor(cur, self, "选择渐变色标颜色")
            if col.isValid():
                b.stops[self._stop_index].color = col.name().upper()
                b.solid_color = b.representative_color()
                self._sync_editor_controls()
                self._refresh_chips()
                self.changed.emit()
        else:
            cur = QtGui.QColor(b.solid_color)
            col = QtWidgets.QColorDialog.getColor(cur, self, "选择画刷颜色")
            if col.isValid():
                b.solid_color = col.name().upper()
                self._sync_editor_controls()
                self._refresh_chips()
                self.changed.emit()

    def _add_stop(self) -> None:
        b = self.current_brush
        if b.mode != "gradient":
            return
        if len(b.stops) >= 8:
            return
        cur = b.stops[self._stop_index]
        nxt = b.stops[self._stop_index + 1] if self._stop_index + 1 < len(b.stops) else b.stops[self._stop_index - 1]
        mid_pos = round((cur.position + nxt.position) * 0.5, 3)
        c1, c2 = QtGui.QColor(cur.color), QtGui.QColor(nxt.color)
        mid_col = QtGui.QColor(
            (c1.red() + c2.red()) // 2,
            (c1.green() + c2.green()) // 2,
            (c1.blue() + c2.blue()) // 2,
        ).name().upper()
        new_stop = n3_model.GradientStop(mid_pos, mid_col)
        b.stops.append(new_stop)
        b.stops.sort(key=lambda s: s.position)
        self._stop_index = b.stops.index(new_stop)
        self._sync_editor_controls()
        self._refresh_chips()
        self.changed.emit()

    def _remove_stop(self) -> None:
        b = self.current_brush
        if b.mode != "gradient" or len(b.stops) <= 2:
            return
        if 0 <= self._stop_index < len(b.stops):
            b.stops.pop(self._stop_index)
            self._stop_index = max(0, self._stop_index - 1)
            self._sync_editor_controls()
            self._refresh_chips()
            self.changed.emit()


class ScrubSlider(QtWidgets.QSlider):
    """Click-anywhere timeline scrub slider."""

    scrubbed = QtCore.Signal(int)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self.maximum() > self.minimum():
            opt = QtWidgets.QStyleOptionSlider()
            self.initStyleOption(opt)
            groove = self.style().subControlRect(
                QtWidgets.QStyle.ComplexControl.CC_Slider,
                opt,
                QtWidgets.QStyle.SubControl.SC_SliderGroove,
                self,
            )
            span = max(1, groove.width())
            frac = max(0.0, min(1.0, (event.position().x() - groove.left()) / span))
            val = self.minimum() + round(frac * (self.maximum() - self.minimum()))
            self.setValue(val)
            self.scrubbed.emit(val)
            event.accept()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        super().mouseMoveEvent(event)
        if event.buttons() & QtCore.Qt.MouseButton.LeftButton:
            self.scrubbed.emit(self.value())


class NicoPreviewStage(QtWidgets.QWidget):
    """Live preview fitted to the delivery aspect ratio."""

    clicked = QtCore.Signal()

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._compositor: Any = None
        self._bg_image: QtGui.QImage | None = None
        self._t_sec: float = 0.0
        self._placeholder: str = "选择逐字时间轴开始预览"
        self.setMinimumSize(360, 224)
        self.setFixedHeight(284)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)

    def set_compositor(self, compositor: Any) -> None:
        self._compositor = compositor
        self.update()

    def set_background(self, image: QtGui.QImage | None) -> None:
        self._bg_image = image
        self.update()

    def set_time(self, t_sec: float) -> None:
        self._t_sec = max(0.0, float(t_sec))
        self.update()

    def set_placeholder(self, text: str) -> None:
        self._placeholder = text
        self.update()

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHints(
            QtGui.QPainter.RenderHint.Antialiasing
            | QtGui.QPainter.RenderHint.SmoothPixmapTransform
        )
        # Rounded clip stage
        clip = QtGui.QPainterPath()
        clip.addRoundedRect(QtCore.QRectF(0.0, 0.0, float(self.width()), float(self.height())), 12.0, 12.0)
        p.setClipPath(clip)

        # Keep portrait and non-16:9 backgrounds aligned with their subtitles.
        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, QtGui.QColor("#0B1628"))
        aspect = 16.0 / 9.0
        if self._compositor is not None:
            aspect = self._compositor.width / self._compositor.height
        elif self._bg_image is not None and not self._bg_image.isNull():
            aspect = self._bg_image.width() / self._bg_image.height()
        if w / max(1, h) > aspect:
            vh = h
            vw = int(round(vh * aspect))
        else:
            vw = w
            vh = int(round(vw / aspect))
        vx = (w - vw) // 2
        vy = (h - vh) // 2
        target_rect = QtCore.QRect(vx, vy, vw, vh)

        if self._compositor is not None:
            frame = self._compositor.render_preview_image(self._t_sec, self._bg_image,
                                                          display_size=(vw, vh))
            p.drawImage(target_rect, frame)
        elif self._bg_image is not None:
            p.drawImage(target_rect, self._bg_image)
        else:
            grad = QtGui.QLinearGradient(0, 0, 0, h)
            grad.setColorAt(0.0, QtGui.QColor("#11223E"))
            grad.setColorAt(1.0, QtGui.QColor("#0A1527"))
            p.fillRect(target_rect, grad)
            p.setPen(QtGui.QColor("#B9D6F2"))
            p.drawText(target_rect, QtCore.Qt.AlignmentFlag.AlignCenter | QtCore.Qt.TextFlag.TextWordWrap, self._placeholder)

        # Subtle stage border
        p.setClipping(False)
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        p.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 36), 1.0))
        p.drawRoundedRect(QtCore.QRectF(0.5, 0.5, w - 1.0, h - 1.0), 12.0, 12.0)
        p.end()
