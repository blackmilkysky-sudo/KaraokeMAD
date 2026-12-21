"""Native PySide6 frosted-glass Custom Cue (●) TTF font builder dialog for Utatsumugi (歌紡ぎ)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from PySide6 import QtCore, QtGui, QtWidgets

import cue
from qt_ui.theme import THEME, apply_windows_backdrop, qcolor
from qt_ui.widgets import GlassCard, InfoHint, PathField, PillButton, StatusBadge


def _inspect_ttc_faces(font_path: Path) -> list[str]:
    """Return readable face names if font_path is a TrueType Collection (.ttc), else []."""
    try:
        with font_path.open("rb") as fh:
            if fh.read(4) != b"ttcf":
                return []
        from fontTools.ttLib import TTCollection

        coll = TTCollection(font_path, lazy=True)
        names: list[str] = []
        for idx, font in enumerate(coll.fonts):
            fam = ""
            try:
                name_tbl = font.get("name")
                if name_tbl is not None:
                    fam = name_tbl.getDebugName(4) or name_tbl.getDebugName(1) or ""
            except Exception:
                fam = ""
            names.append(f"{idx}: {fam or f'Face #{idx}'}")
        coll.close()
        return names
    except Exception:
        return []


def _unique_default_output(base_dir: Path) -> Path:
    cand = base_dir / "Utatsumugi Cue.ttf"
    if not cand.exists():
        return cand
    for n in range(2, 100):
        cand = base_dir / f"Utatsumugi Cue {n}.ttf"
        if not cand.exists():
            return cand
    return base_dir / "Utatsumugi Cue_new.ttf"


class CueFontDialog(QtWidgets.QDialog):
    """Build a standalone monochrome TrueType cue font (U+25CF ●) from any transparent/dark-on-white image."""

    def __init__(self, ctx: Any = None, shell: Any = None, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.shell = shell
        self.generated_path: Path | None = None
        self.generated_family: str = ""

        self.setWindowTitle("自定义提示点 (●) 字体")
        self.resize(640, 490)
        self.setMinimumSize(540, 420)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(12)

        # Card 1: Font & Image Inputs
        self.status_badge = StatusBadge("待选择素材", "muted", self)
        card = GlassCard(
            "提示点 (●) 字体",
            hint="读取静态 TrueType 字体（.ttf 或 .ttc 指定索引），用透明 PNG 或白底深色图案替换 ● (U+25CF) 字形，导出独立命名的 .ttf。轮廓跟随歌词配色与扫色。",
            badge=self.status_badge,
            parent=self,
        )

        win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        self.f_font = PathField("基础字体", "选择静态 TrueType 字体（.ttf / .ttc）", "open_file", "TrueType 字体 (*.ttf *.ttc);;所有文件 (*.*)", parent=card)
        self.f_font.set_start_dir_provider(lambda: str(win_fonts) if win_fonts.is_dir() else str(self._work_dir()))
        self.f_font.changed.connect(self._on_font_changed)
        card.body.addWidget(self.f_font)

        idx_row = QtWidgets.QHBoxLayout()
        idx_row.setSpacing(8)
        idx_row.addWidget(QtWidgets.QLabel("TTC 字体索引：", card))
        self.face_spin = QtWidgets.QSpinBox(card)
        self.face_spin.setRange(0, 999)
        self.face_spin.setValue(0)
        self.face_spin.setFixedWidth(78)
        idx_row.addWidget(self.face_spin)

        self.face_combo = QtWidgets.QComboBox(card)
        self.face_combo.setVisible(False)
        self.face_combo.currentIndexChanged.connect(lambda i: self.face_spin.setValue(max(0, i)))
        idx_row.addWidget(self.face_combo, 1)

        idx_row.addWidget(InfoHint("仅 .ttc 字体集合需要设置非 0 索引；普通 .ttf 保持 0 即可。", parent=card))
        idx_row.addStretch(1)
        b_sys_font = PillButton("浏览系统字体…", variant="ghost", parent=card)
        b_sys_font.clicked.connect(self._browse_system_font)
        idx_row.addWidget(b_sys_font)
        card.body.addLayout(idx_row)

        self.f_img = PathField("倒数图案", "选择透明 PNG 或白底深色图片", "open_file", "图片 (*.png *.bmp *.jpg *.jpeg *.webp *.gif);;所有文件 (*.*)", parent=card)
        self.f_img.set_start_dir_provider(lambda: str(self._work_dir()))
        self.f_img.changed.connect(self._on_image_changed)
        card.body.addWidget(self.f_img)

        # Silhouette Preview Row
        prev_row = QtWidgets.QHBoxLayout()
        prev_row.setSpacing(12)
        self.preview_lbl = QtWidgets.QLabel("图案轮廓预览", card)
        self.preview_lbl.setFixedSize(88, 88)
        self.preview_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        prev_row.addWidget(self.preview_lbl, 0)

        self.preview_info = QtWidgets.QLabel("选图后预览 ● 轮廓", card)
        self.preview_info.setProperty("role", "subtitle")
        self.preview_info.setWordWrap(True)
        prev_row.addWidget(self.preview_info, 1)
        card.body.addLayout(prev_row)
        lay.addWidget(card)

        # Card 2: Result
        res_card = GlassCard("生成结果", hint="生成后右键或双击 .ttf 安装字体，重启 NicoKara Maker 3 即可在字体列表选用。", parent=self)
        res_row = QtWidgets.QHBoxLayout()
        res_row.setSpacing(8)
        self.family_edit = QtWidgets.QLineEdit(res_card)
        self.family_edit.setReadOnly(True)
        self.family_edit.setPlaceholderText("生成后显示字体名称")
        self.btn_copy = PillButton("复制字体名", variant="soft", parent=res_card)
        self.btn_copy.setEnabled(False)
        self.btn_copy.clicked.connect(self._copy_family)
        self.btn_open_dir = PillButton("打开输出位置", variant="default", parent=res_card)
        self.btn_open_dir.setEnabled(False)
        self.btn_open_dir.clicked.connect(self._open_output_dir)
        res_row.addWidget(self.family_edit, 1)
        res_row.addWidget(self.btn_copy)
        res_row.addWidget(self.btn_open_dir)
        res_card.body.addLayout(res_row)

        self.msg_lbl = QtWidgets.QLabel("", res_card)
        self.msg_lbl.setProperty("role", "subtitle")
        self.msg_lbl.setWordWrap(True)
        self.msg_lbl.setVisible(False)
        res_card.body.addWidget(self.msg_lbl)
        lay.addWidget(res_card)

        # Footer Buttons
        foot = QtWidgets.QHBoxLayout()
        foot.addStretch(1)
        b_close = PillButton("关闭", variant="ghost", parent=self)
        b_close.clicked.connect(self.accept)
        self.btn_build = PillButton("生成字体 (.ttf)…", variant="primary", parent=self)
        self.btn_build.clicked.connect(self._build_font)
        foot.addWidget(b_close)
        foot.addWidget(self.btn_build)
        lay.addLayout(foot)

        self._restyle_preview()
        THEME.changed.connect(self._restyle_preview)

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        apply_windows_backdrop(self, dark=THEME.tokens.is_dark)

    def _work_dir(self) -> Path:
        if self.ctx is not None and hasattr(self.ctx, "working_dir"):
            return Path(self.ctx.working_dir())
        return Path.cwd()

    def _restyle_preview(self, *_args) -> None:
        t = THEME.tokens
        self.preview_lbl.setStyleSheet(
            f"background-color: {t.surface_input}; border: 1px solid {t.border_glass}; "
            f"border-radius: 12px; color: {t.ink_muted}; font-size: 8.5pt;"
        )

    def _browse_system_font(self) -> None:
        win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        start = str(win_fonts) if win_fonts.is_dir() else str(self._work_dir())
        chosen, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "选择系统基础字体", start, "TrueType 字体 (*.ttf *.ttc);;所有文件 (*.*)"
        )
        if chosen:
            self.f_font.set_path(chosen)

    def _on_font_changed(self, path_str: str) -> None:
        self.face_combo.blockSignals(True)
        self.face_combo.clear()
        self.face_combo.setVisible(False)
        self.face_spin.setValue(0)
        if path_str and Path(path_str).is_file():
            faces = _inspect_ttc_faces(Path(path_str))
            if faces:
                self.face_combo.addItems(faces)
                self.face_combo.setCurrentIndex(0)
                self.face_combo.setVisible(True)
                self.face_spin.setMaximum(max(0, len(faces) - 1))
            else:
                self.face_spin.setMaximum(999)
        self.face_combo.blockSignals(False)
        self._update_ready_badge()

    def _on_image_changed(self, path_str: str) -> None:
        if not path_str or not Path(path_str).is_file():
            self.preview_lbl.setPixmap(QtGui.QPixmap())
            self.preview_lbl.setText("图案轮廓预览")
            self.preview_info.setText("选图后预览 ● 轮廓")
            self._update_ready_badge()
            return
        try:
            mask = cue._silhouette(Path(path_str))
            # Render monochrome silhouette tinted with accent color on transparent canvas
            rgb_img = QtGui.QImage(mask.width, mask.height, QtGui.QImage.Format.Format_ARGB32)
            rgb_img.fill(QtCore.Qt.GlobalColor.transparent)
            ink = qcolor(THEME.tokens.accent)
            px_data = mask.load()
            for y in range(mask.height):
                for x in range(mask.width):
                    if px_data[x, y]:
                        rgb_img.setPixelColor(x, y, ink)
            pm = QtGui.QPixmap.fromImage(rgb_img).scaled(
                72,
                72,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.FastTransformation,
            )
            self.preview_lbl.setText("")
            self.preview_lbl.setPixmap(pm)
            self.preview_info.setText(f"轮廓提取成功（{mask.width}×{mask.height} px），导出后将替换 ● 字形。")
            self.status_badge.set_tone("ok", "图案就绪")
        except Exception as exc:
            self.preview_lbl.setPixmap(QtGui.QPixmap())
            self.preview_lbl.setText("无法提取")
            self.preview_info.setText(f"图案不可用：{exc}")
            self.status_badge.set_tone("err", "图案无效")

    def _update_ready_badge(self) -> None:
        has_f = bool(self.f_font.path() and Path(self.f_font.path()).is_file())
        has_i = bool(self.f_img.path() and Path(self.f_img.path()).is_file())
        if has_f and has_i:
            self.status_badge.set_tone("ok", "就绪可生成")
        elif has_f or has_i:
            self.status_badge.set_tone("info", "还缺一项素材")
        else:
            self.status_badge.set_tone("muted", "待选择素材")

    def _build_font(self) -> None:
        font_p = self.f_font.path()
        img_p = self.f_img.path()
        if not font_p or not Path(font_p).is_file():
            self._show_msg("请先选择有效的基础字体（.ttf 或 .ttc）。", error=True)
            return
        if not img_p or not Path(img_p).is_file():
            self._show_msg("请先选择有效的倒数提示图案图片。", error=True)
            return

        default_out = _unique_default_output(self._work_dir())
        out_str, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "保存自定义提示点字体",
            str(default_out),
            "TrueType 字体 (*.ttf)",
            options=QtWidgets.QFileDialog.Option.DontConfirmOverwrite,
        )
        if not out_str:
            return
        out_path = Path(out_str)
        if out_path.suffix.lower() != ".ttf":
            out_path = out_path.with_suffix(".ttf")

        try:
            family = cue.build_font(Path(font_p), Path(img_p), out_path, int(self.face_spin.value()))
        except Exception as exc:
            self._show_msg(f"生成失败：{exc}", error=True)
            self.status_badge.set_tone("err", "生成失败")
            return

        self.generated_path = out_path.resolve()
        self.generated_family = family
        self.family_edit.setText(family)
        self.btn_copy.setEnabled(True)
        self.btn_open_dir.setEnabled(True)
        self.status_badge.set_tone("ok", "字体已生成")
        self._show_msg(f"已导出至 {self.generated_path}。双击安装后重开 NicoKara 选用上述字体名。", error=False)
        if self.ctx is not None and hasattr(self.ctx, "update"):
            self.ctx.update(cue_font_file=str(self.generated_path))
        if self.shell is not None and hasattr(self.shell, "toast"):
            self.shell.toast("自定义提示点字体已生成", family, tone="ok")

    def _show_msg(self, text: str, *, error: bool) -> None:
        self.msg_lbl.setVisible(True)
        self.msg_lbl.setText(text)
        t = THEME.tokens
        self.msg_lbl.setStyleSheet(f"color: {t.err if error else t.ok}; font-size: 9pt;")

    def _copy_family(self) -> None:
        if self.generated_family:
            QtWidgets.QApplication.clipboard().setText(self.generated_family)
            if self.shell is not None and hasattr(self.shell, "toast"):
                self.shell.toast("已复制字体名称", self.generated_family, tone="ok")

    def _open_output_dir(self) -> None:
        if self.generated_path and self.generated_path.parent.is_dir():
            os.startfile(str(self.generated_path.parent))
