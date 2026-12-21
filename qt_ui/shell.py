"""Main frosted-glass PySide6-Essentials window shell for Utatsumugi (歌紡ぎ)."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import traceback
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor"), str(ROOT / "audio_vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PySide6 import QtCore, QtGui, QtWidgets

import lyric_files
import workflow_state as ws
from qt_ui.pages import BasePage, QtStepSpec, default_qt_steps
from qt_ui.theme import THEME, apply_windows_backdrop
from qt_ui.widgets import (
    AnimatedStack,
    FramelessTitleBar,
    FrostedMenu,
    PillButton,
    SlotPlaceholder,
    StatusBadge,
    ThemeModeButton,
    ToastManager,
    ToggleSwitch,
)


class _GradientCanvas(QtWidgets.QWidget):
    """Paints soft mist-white-to-ice-blue (or dark night-blue) backdrop behind frosted glass surfaces."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        THEME.changed.connect(lambda _t: self.update())

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        t = THEME.tokens
        p = QtGui.QPainter(self)
        grad = QtGui.QLinearGradient(0, 0, self.width(), self.height())
        grad.setColorAt(0.0, QtGui.QColor(t.bg_canvas_top))
        grad.setColorAt(1.0, QtGui.QColor(t.bg_canvas_bottom))
        p.fillRect(self.rect(), grad)
        # Subtle decorative radial mist glow in top-right corner
        glow = QtGui.QRadialGradient(self.width() * 0.85, self.height() * 0.12, max(280, self.width() * 0.45))
        glow.setColorAt(0.0, QtGui.QColor(37, 116, 234, 24 if not t.is_dark else 38))
        glow.setColorAt(1.0, QtGui.QColor(37, 116, 234, 0))
        p.fillRect(self.rect(), glow)
        p.end()


class UtatsumugiWindow(QtWidgets.QMainWindow):
    """Refactored modern frosted-glass desktop shell with 7-step rail, animations, Toast & GPT slots."""

    def __init__(self, initial_step: str = "mad") -> None:
        super().__init__()
        self.ctx = ws.ProjectContext()
        self._specs: list[QtStepSpec] = default_qt_steps()
        self._spec_map: dict[str, QtStepSpec] = {s.step_id: s for s in self._specs}
        self._pages: dict[str, BasePage] = {}
        self._nav_buttons: dict[str, QtWidgets.QPushButton] = {}
        self._nav_dots: dict[str, QtWidgets.QLabel] = {}
        self._slots: dict[str, SlotPlaceholder] = {}
        self._slot_factories: dict[str, Callable[[QtWidgets.QWidget, ws.ProjectContext, "UtatsumugiWindow"], QtWidgets.QWidget]] = {}
        self.current_step_id: str | None = None

        self.setWindowFlags(
            QtCore.Qt.WindowType.Window
            | QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowSystemMenuHint
            | QtCore.Qt.WindowType.WindowMinMaxButtonsHint
        )
        self.setWindowTitle("歌紡ぎ (Utatsumugi)")
        self.resize(1380, 880)
        self.setMinimumSize(1040, 640)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self._resize_margin = 6

        icon_ico = ROOT / "ui_assets" / "app_icon.ico"
        icon_png = ROOT / "ui_assets" / "app_icon_64.png"
        if icon_ico.is_file():
            self.setWindowIcon(QtGui.QIcon(str(icon_ico)))
        elif icon_png.is_file():
            self.setWindowIcon(QtGui.QIcon(str(icon_png)))

        self._build_ui()
        self.toasts = ToastManager(self)

        THEME.changed.connect(self._on_theme_changed)
        self.ctx.subscribe("context.changed", lambda _p: QtCore.QTimer.singleShot(0, self._refresh_rail))

        self.go_to(initial_step if initial_step in self._spec_map else "project")

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        apply_windows_backdrop(self, dark=THEME.tokens.is_dark)

    def _on_theme_changed(self, tokens) -> None:
        apply_windows_backdrop(self, dark=tokens.is_dark)
        self._refresh_rail()

    def _build_ui(self) -> None:
        canvas = _GradientCanvas(self)
        canvas.setMouseTracking(True)
        self.setCentralWidget(canvas)
        shell_v = QtWidgets.QVBoxLayout(canvas)
        shell_v.setContentsMargins(0, 0, 0, 0)
        shell_v.setSpacing(0)

        # Seamless Translucent Frameless Title Bar
        self.title_bar = FramelessTitleBar(self, subtitle="Utatsumugi", parent=canvas)
        shell_v.addWidget(self.title_bar, 0)

        top_div = QtWidgets.QFrame(canvas)
        top_div.setProperty("role", "divider")
        shell_v.addWidget(top_div, 0)

        body_host = QtWidgets.QWidget(canvas)
        body_host.setMouseTracking(True)
        root = QtWidgets.QHBoxLayout(body_host)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        shell_v.addWidget(body_host, 1)

        # --- Left Translucent Glass Navigation Rail (Spacious 226px — ZERO truncated text!) ---
        self.rail = QtWidgets.QFrame(body_host)
        self.rail.setProperty("role", "glass-rail")
        self.rail.setFixedWidth(226)
        r_lay = QtWidgets.QVBoxLayout(self.rail)
        r_lay.setContentsMargins(14, 14, 14, 14)
        r_lay.setSpacing(8)

        # Active Project Quick Menu Button
        self.proj_btn = PillButton("快捷模式 ▾", variant="soft", parent=self.rail)
        self.proj_btn.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.proj_btn.clicked.connect(self._show_project_menu)
        r_lay.addWidget(self.proj_btn)

        div1 = QtWidgets.QFrame(self.rail)
        div1.setProperty("role", "divider")
        r_lay.addSpacing(2)
        r_lay.addWidget(div1)
        r_lay.addSpacing(2)

        # 7 Full-Width Step Navigation Items
        self._nav_container = QtWidgets.QVBoxLayout()
        self._nav_container.setSpacing(4)
        r_lay.addLayout(self._nav_container)
        self._rebuild_nav()

        r_lay.addStretch(1)

        # Bottom Controls: Prev/Next + Light/Dark Frosted Glass Toggle
        step_nav = QtWidgets.QHBoxLayout()
        step_nav.setSpacing(6)
        self.btn_prev = PillButton("← 上一步", variant="ghost", parent=self.rail)
        self.btn_prev.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_prev.clicked.connect(self.go_prev)
        self.btn_next = PillButton("下一步 →", variant="soft", parent=self.rail)
        self.btn_next.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_next.clicked.connect(self.go_next)
        step_nav.addWidget(self.btn_prev, 1)
        step_nav.addWidget(self.btn_next, 1)
        r_lay.addLayout(step_nav)

        div2 = QtWidgets.QFrame(self.rail)
        div2.setProperty("role", "divider")
        r_lay.addWidget(div2)

        theme_row = QtWidgets.QHBoxLayout()
        theme_row.setContentsMargins(0, 2, 0, 0)
        theme_row.setSpacing(6)
        self.theme_btn = ThemeModeButton(self.rail)
        theme_row.addWidget(self.theme_btn, 0, QtCore.Qt.AlignmentFlag.AlignLeft)
        theme_row.addStretch(1)
        self.settings_btn = PillButton("⚙ 设置", variant="ghost", parent=self.rail)
        self.settings_btn.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.settings_btn.setToolTip("打开偏好设置（保存位置、常规选项、外部软件 · Ctrl+,）")
        self.settings_btn.clicked.connect(self.open_settings)
        theme_row.addWidget(self.settings_btn, 0, QtCore.Qt.AlignmentFlag.AlignRight)
        r_lay.addLayout(theme_row)

        self._shortcut_settings = QtGui.QShortcut(QtGui.QKeySequence("Ctrl+,"), self)
        self._shortcut_settings.activated.connect(self.open_settings)

        root.addWidget(self.rail, 0)

        # --- Right Animated Page Stack ---
        self.stack = AnimatedStack(body_host)
        root.addWidget(self.stack, 1)

    def _edges_at(self, pos: QtCore.QPoint) -> QtCore.Qt.Edge:
        edges = QtCore.Qt.Edge(0)
        if self.isMaximized():
            return edges
        m = self._resize_margin
        if pos.x() <= m:
            edges |= QtCore.Qt.Edge.LeftEdge
        elif pos.x() >= self.width() - m:
            edges |= QtCore.Qt.Edge.RightEdge
        if pos.y() <= m:
            edges |= QtCore.Qt.Edge.TopEdge
        elif pos.y() >= self.height() - m:
            edges |= QtCore.Qt.Edge.BottomEdge
        return edges

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            edges = self._edges_at(event.position().toPoint())
            if edges:
                wh = self.windowHandle()
                if wh is not None and wh.startSystemResize(edges):
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        edges = self._edges_at(event.position().toPoint())
        if edges in (QtCore.Qt.Edge.LeftEdge | QtCore.Qt.Edge.TopEdge, QtCore.Qt.Edge.RightEdge | QtCore.Qt.Edge.BottomEdge):
            self.setCursor(QtCore.Qt.CursorShape.SizeFDiagCursor)
        elif edges in (QtCore.Qt.Edge.RightEdge | QtCore.Qt.Edge.TopEdge, QtCore.Qt.Edge.LeftEdge | QtCore.Qt.Edge.BottomEdge):
            self.setCursor(QtCore.Qt.CursorShape.SizeBDiagCursor)
        elif edges & (QtCore.Qt.Edge.LeftEdge | QtCore.Qt.Edge.RightEdge):
            self.setCursor(QtCore.Qt.CursorShape.SizeHorCursor)
        elif edges & (QtCore.Qt.Edge.TopEdge | QtCore.Qt.Edge.BottomEdge):
            self.setCursor(QtCore.Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(event)

    def _rebuild_nav(self) -> None:
        while self._nav_container.count():
            item = self._nav_container.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._nav_buttons.clear()
        self._nav_dots.clear()

        for spec in self._specs:
            btn = QtWidgets.QPushButton(self.rail)
            btn.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
            btn.setProperty("variant", "nav")
            btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(f"{spec.title}（{spec.stage_tag}）\n{spec.subtitle}")

            row = QtWidgets.QHBoxLayout(btn)
            row.setContentsMargins(10, 0, 10, 0)
            row.setSpacing(8)
            lbl = QtWidgets.QLabel(spec.nav_label, btn)
            lbl.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            dot = QtWidgets.QLabel("●", btn)
            dot.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            dot.setFixedWidth(12)
            row.addWidget(lbl, 1)
            row.addWidget(dot, 0)
            btn.setFixedHeight(38)
            btn.clicked.connect(lambda _checked=False, sid=spec.step_id: self.go_to(sid))

            self._nav_container.addWidget(btn)
            self._nav_buttons[spec.step_id] = btn
            self._nav_dots[spec.step_id] = dot

    # ------------------------------------------------------------------ GPT Extension APIs
    def register_step(self, spec: QtStepSpec, index: int | None = None) -> None:
        if spec.step_id in self._spec_map:
            self._specs = [spec if s.step_id == spec.step_id else s for s in self._specs]
            old = self._pages.pop(spec.step_id, None)
            if old is not None:
                old.cleanup()
                self.stack.removeWidget(old)
                old.deleteLater()
        elif index is None or index >= len(self._specs):
            self._specs.append(spec)
        else:
            self._specs.insert(max(0, index), spec)
        self._spec_map[spec.step_id] = spec
        self._rebuild_nav()
        self._refresh_rail()

    def register_slot_widget(
        self,
        slot_id: str,
        factory: Callable[[QtWidgets.QWidget, ws.ProjectContext, "UtatsumugiWindow"], QtWidgets.QWidget],
    ) -> None:
        self._slot_factories[slot_id] = factory
        existing = self._slots.get(slot_id)
        if existing is not None:
            existing.mount_widget(factory)

    def _attach_slot(self, slot: SlotPlaceholder) -> None:
        self._slots[slot.slot_id] = slot
        factory = self._slot_factories.get(slot.slot_id)
        if factory is not None:
            slot.mount_widget(factory)

    def get_page(self, step_id: str) -> BasePage | None:
        return self._pages.get(step_id)

    def toast(self, title: str, message: str = "", tone: str = "info", detail: str = "", duration_ms: int | None = None) -> None:
        self.toasts.show_toast(title, message, tone=tone, detail=detail, duration_ms=duration_ms)

    # ------------------------------------------------------------------ Secondary Frosted Menu
    def _show_project_menu(self) -> None:
        menu = FrostedMenu(self)
        menu.add_header("工程")
        menu.add_action("新建工程…", self._quick_new_project, "创建单曲工程文件夹")
        menu.add_action("打开工程…", self._quick_open_project, "支持工程清单或歌曲文件夹")
        menu.add_action("打开当前目录", lambda: os.startfile(str(self.ctx.working_dir())))
        menu.add_separator()
        menu.add_action("偏好设置…", self.open_settings, "默认保存位置、分离/注音/导出默认值与外部软件 (Ctrl+,)")
        menu.add_action("经典注音窗口 (Tk)", lambda: self._launch_legacy())
        menu.popup_under(self.proj_btn)

    def open_settings(self) -> dict[str, Any] | None:
        from qt_ui.settings_dialog import SettingsDialog

        dlg = SettingsDialog(self.ctx, shell=self, parent=self)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            return dlg.saved_settings
        return None

    def _quick_new_project(self) -> None:
        init_dir = str(ws.default_save_dir("project", self.ctx))
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "选择或新建单曲工程文件夹", init_dir)
        if folder:
            p = self.ctx.create_project(folder)
            self.toast("已创建单曲工程", p.parent.name, tone="ok")
            self.go_to("project")

    def _quick_open_project(self) -> None:
        init_dir = str(ws.default_save_dir("project", self.ctx))
        chosen, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "打开工程清单", init_dir, "歌紡ぎ 工程 (utatsumugi.project.json karaokemad.project.json *.json)"
        )
        if chosen:
            p = self.ctx.open_project(chosen)
            self.toast("已打开工程", p.parent.name, tone="ok")

    def _launch_legacy(self) -> None:
        from qt_ui.pages import _launch_helper_script

        _launch_helper_script("legacy_lyrics")
        self.toast("已启动经典辅助窗口", "参数 --legacy-ui 始终保留备用。", tone="info")

    # ------------------------------------------------------------------ Navigation
    def go_to(self, step_id: str, payload: Any = None) -> None:
        if step_id not in self._spec_map:
            raise KeyError(f"Unknown workflow step: {step_id}")
        if self.current_step_id == step_id and step_id in self._pages:
            self._pages[step_id].on_enter(payload)
            return
        if self.current_step_id and self.current_step_id in self._pages:
            if not self._pages[self.current_step_id].on_leave():
                return

        page = self._pages.get(step_id)
        if page is None:
            page = self._spec_map[step_id].factory(self.ctx, self, self.stack)
            self._pages[step_id] = page
            self.stack.addWidget(page)

        self.current_step_id = step_id
        self.stack.setCurrentWidgetAnimated(page)
        page.on_enter(payload)
        self._refresh_rail()

    def go_prev(self) -> None:
        ids = [s.step_id for s in self._specs]
        if self.current_step_id in ids:
            idx = ids.index(self.current_step_id)
            if idx > 0:
                self.go_to(ids[idx - 1])

    def go_next(self) -> None:
        ids = [s.step_id for s in self._specs]
        if self.current_step_id in ids:
            idx = ids.index(self.current_step_id)
            if idx + 1 < len(ids):
                self.go_to(ids[idx + 1])

    def _refresh_rail(self) -> None:
        if self.ctx.project_file:
            title = self.ctx.song_title
            suffix = " · 菜单 ▾"
            fm = self.proj_btn.fontMetrics()
            avail = max(72, self.rail.width() - 62 - fm.horizontalAdvance(suffix))
            short_title = fm.elidedText(title, QtCore.Qt.TextElideMode.ElideRight, avail)
            self.proj_btn.setText(f"{short_title}{suffix}")
            self.proj_btn.setToolTip(f"{title}\n{self.ctx.project_file}")
        else:
            self.proj_btn.setText("快捷模式 ▾")

        t = THEME.tokens
        readiness = self.ctx.step_readiness()
        color_map = {"ok": t.ok, "info": t.accent, "warn": t.warn, "error": t.err, "muted": t.border_glass}
        for spec in self._specs:
            btn = self._nav_buttons.get(spec.step_id)
            dot = self._nav_dots.get(spec.step_id)
            if btn is None or dot is None:
                continue
            active = spec.step_id == self.current_step_id
            btn.setProperty("active", "true" if active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)
            tone, _ = readiness.get(spec.step_id, ("muted", ""))
            dot.setStyleSheet(f"color: {color_map.get(tone, t.border_glass)}; font-size: 8pt;")

        ids = [s.step_id for s in self._specs]
        if self.current_step_id in ids:
            idx = ids.index(self.current_step_id)
            self.btn_prev.setEnabled(idx > 0)
            self.btn_next.setEnabled(idx + 1 < len(ids))
            spec = self._spec_map[self.current_step_id]
            proj_txt = f" · {self.ctx.song_title}" if self.ctx.project_file else ""
            self.title_bar.set_context_subtitle(f"Utatsumugi{proj_txt} · {spec.title}")

    # ------------------------------------------------------------------ Drag & Drop Router
    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QtGui.QDropEvent) -> None:
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            event.acceptProposedAction()
            self.import_paths(paths)

    def _use_video_audio(self, video: Path) -> bool:
        from qt_ui import video_audio

        try:
            wav = video_audio.import_audio(self, self.ctx, video)
        except video_audio.Cancelled:
            self.toast("已保留原音源", "视频仅加入 MAD 素材。", tone="info")
            return False
        except (OSError, ValueError) as exc:
            self.toast("未提取音轨", str(exc), tone="warn")
            return False
        # Reset already-mounted pages as well as the defaults for future pages.
        for page in self._pages.values():
            page.on_video_audio_changed(str(wav))
        self.toast("已提取并绑定原唱", f"{wav.name} · 可直接试听、分离或打轴", tone="ok")
        return True

    def import_paths(self, raw_paths: list[str] | tuple[str, ...], *, preserve_step: bool = False,
                     extract_audio: bool = True) -> None:
        paths = [Path(p).resolve() for p in raw_paths if p]
        if not paths:
            return
        target_step: str | None = None
        loaded_lyrics: Path | None = None
        loaded_timed: Path | None = None
        loaded_sug: Path | None = None
        loaded_mad: Path | None = None
        vids_to_add: list[str] = []
        unknown: list[Path] = []

        for p in paths:
            suf = p.suffix.lower()
            if p.is_dir() or p.name in (ws.PROJECT_FILENAME, *ws.LEGACY_PROJECT_FILENAMES):
                self.ctx.open_project(p)
                target_step = target_step or "project"
                self.toast("已载入单曲工程", self.ctx.song_title, tone="ok")
            elif suf in (".json", ".xml", ".fcpxml", ".sesx"):
                loaded_mad = p
                target_step = target_step or "mad"
            elif suf == ".sug":
                loaded_sug = p
                target_step = target_step or "timing"
            elif suf == ".n3proj":
                self.ctx.update(nicokara_project=str(p))
                target_step = target_step or "nicokara"
                self.toast("已关联 NicoKara 工程", p.name, tone="ok")
            elif suf in ws.AUDIO_EXTS:
                self.ctx.bind_audio(p)
                target_step = target_step or "audio"
                self.toast("已载入音频", f"{p.name}（已同步至各步骤）", tone="ok")
            elif suf in ws.VIDEO_EXTS:
                vids_to_add.append(str(p))
                if not self.ctx.get_extra("karaoke_video"):
                    self.ctx.set_extra("karaoke_video", {"path": str(p), "source": self.ctx.exports.get("mad_video", "")})
                target_step = target_step or "mad"
            elif suf in lyric_files.EXTENSIONS:
                loaded_lyrics = p
                if ws.lyrics_has_timestamps(p):
                    loaded_timed = p
                target_step = target_step or "lyrics"
            else:
                unknown.append(p)

        if vids_to_add:
            vids = list(dict.fromkeys([*self.ctx.mad_videos, *vids_to_add]))
            self.ctx.update(mad_videos=vids)
            # A batch is a material library. Explicit audio always takes precedence.
            single = (extract_audio and len(vids_to_add) == 1 and not loaded_mad
                      and all(p.suffix.lower() in (*ws.VIDEO_EXTS, *lyric_files.EXTENSIONS)
                              for p in paths))
            if single and self._use_video_audio(Path(vids_to_add[0])):
                target_step = ("lyrics" if loaded_lyrics else
                               self.current_step_id if self.current_step_id in ("lyrics", "timing", "nicokara", "mad")
                               else "audio")
            elif not single:
                self.toast("已加入 MAD 视频素材", f"共 {len(vids)} 份素材，保留当前音源", tone="ok")
            elif self.current_step_id:
                target_step = self.current_step_id

        dest = self.current_step_id if preserve_step and self.current_step_id else (target_step or self.current_step_id or "project")
        if dest in self._spec_map:
            self.go_to(dest)

        if loaded_mad is not None and dest == "mad":
            mad = self.get_page("mad")
            if mad is not None and hasattr(mad, "editor"):
                mad.editor.open_project_file(loaded_mad)
        if loaded_sug is not None:
            tp = self.get_page("timing")
            if tp is not None and hasattr(tp, "workbench"):
                tp.workbench.import_external_file(loaded_sug)
        if loaded_lyrics is not None:
            self.ctx.bind_lyrics(loaded_lyrics, is_timed=(True if loaded_timed is not None else None))
            if dest == "lyrics":
                lyr = self.get_page("lyrics")
                if lyr is not None:
                    lyr.open_file(loaded_lyrics, sync_ctx=False)
            elif dest == "timing":
                tp = self.get_page("timing")
                if tp is not None and hasattr(tp, "workbench"):
                    tp.workbench.load_lyrics(loaded_lyrics, silent=True)
                    tp.workbench.refresh()

        for u in unknown:
            self.toast("未识别的文件类型", u.name, tone="warn")

    def preload_review_files(
        self,
        *,
        project: str = "",
        lyrics_path: str = "",
        timed_lrc: str = "",
        audio_path: str = "",
        vocals_path: str = "",
        step: str = "",
    ) -> None:
        """Bind explicit CLI review inputs cleanly and open the target review step."""
        if project and Path(project).exists():
            self.ctx.open_project(project)
        updates: dict[str, Any] = {}
        if audio_path and Path(audio_path).is_file():
            updates["source_audio"] = str(Path(audio_path).resolve())
        if vocals_path and Path(vocals_path).is_file():
            updates["vocals_audio"] = str(Path(vocals_path).resolve())
        if lyrics_path and Path(lyrics_path).is_file():
            updates["lyrics_file"] = str(Path(lyrics_path).resolve())
        if timed_lrc and Path(timed_lrc).is_file():
            updates["timed_lrc"] = str(Path(timed_lrc).resolve())
        if updates:
            self.ctx.update(**updates)

        target = step if step in self._spec_map else (self.current_step_id or "project")
        self.go_to(target)
        if target == "lyrics":
            lyr = self.get_page("lyrics")
            pick_lrc = updates.get("lyrics_file") or updates.get("timed_lrc") or self.ctx.active_lyrics()
            if lyr is not None and pick_lrc and Path(pick_lrc).is_file():
                if not lyr.path or str(lyr.path) != str(Path(pick_lrc).resolve()):
                    lyr.open_file(pick_lrc)
            if lyr is not None:
                lyr.refresh()
        elif target == "timing":
            tp = self.get_page("timing")
            if tp is not None and hasattr(tp, "workbench"):
                pick_lrc = updates.get("timed_lrc") or updates.get("lyrics_file") or self.ctx.active_lyrics()
                pick_aud = updates.get("vocals_audio") or updates.get("source_audio") or self.ctx.vocals_audio or self.ctx.primary_audio()
                if pick_aud and Path(pick_aud).is_file() and tp.workbench.audio_path != str(Path(pick_aud).resolve()):
                    tp.workbench.load_audio(pick_aud, silent=True)
                if pick_lrc and Path(pick_lrc).is_file() and tp.workbench.lyrics_path != str(Path(pick_lrc).resolve()):
                    tp.workbench.load_lyrics(pick_lrc, silent=True)

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        for page in list(self._pages.values()):
            if not page.can_close():
                event.ignore()
                return
        for page in list(self._pages.values()):
            try:
                page.cleanup()
            except Exception:
                pass
        event.accept()


def run(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    initial_step = ws.load_app_settings().get("default_step", "mad")
    step_explicit = False
    cli_project = ""
    cli_lyrics = ""
    cli_timed_lrc = ""
    cli_audio = ""
    cli_vocals = ""
    files: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--step" and i + 1 < len(args):
            initial_step = args[i + 1]
            step_explicit = True
            i += 2
        elif args[i] == "--project" and i + 1 < len(args):
            cli_project = args[i + 1]
            i += 2
        elif args[i] == "--lyrics" and i + 1 < len(args):
            cli_lyrics = args[i + 1]
            i += 2
        elif args[i] == "--timed-lrc" and i + 1 < len(args):
            cli_timed_lrc = args[i + 1]
            i += 2
        elif args[i] == "--audio" and i + 1 < len(args):
            cli_audio = args[i + 1]
            i += 2
        elif args[i] == "--vocals" and i + 1 < len(args):
            cli_vocals = args[i + 1]
            i += 2
        else:
            files.append(args[i])
            i += 1

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    app.setApplicationName("Utatsumugi")
    app.setStyle("Fusion")
    THEME.apply_to_app()

    win = UtatsumugiWindow(initial_step=initial_step)

    def _excepthook(etype, value, tb):
        detail = "".join(traceback.format_exception(etype, value, tb))
        sys.__excepthook__(etype, value, tb)
        QtCore.QTimer.singleShot(0, lambda: win.toast("操作遇到异常", str(value), tone="error", detail=detail))

    sys.excepthook = _excepthook
    win.show()
    if any((cli_project, cli_lyrics, cli_timed_lrc, cli_audio, cli_vocals)):
        QtCore.QTimer.singleShot(
            80,
            lambda: win.preload_review_files(
                project=cli_project,
                lyrics_path=cli_lyrics,
                timed_lrc=cli_timed_lrc,
                audio_path=cli_audio,
                vocals_path=cli_vocals,
                step=initial_step if step_explicit else "",
            ),
        )
    if files:
        QtCore.QTimer.singleShot(120, lambda: win.import_paths(files, preserve_step=step_explicit))
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(run())
