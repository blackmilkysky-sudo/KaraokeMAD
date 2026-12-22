"""Native frosted-glass Preferences & Settings dialog for Utatsumugi (歌紡ぎ)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from PySide6 import QtCore, QtGui, QtWidgets

import lyric_files
import ort_backend
import workflow_state as ws
from qt_ui.karaoke_studio import DEFAULT_UPLOAD_URL, UPLOAD_URL_PRESETS, normalize_upload_url
from qt_ui.theme import THEME, apply_windows_backdrop
from qt_ui.widgets import GlassCard, InfoHint, PathField, PillButton, StatusBadge, ToggleSwitch


class SettingsDialog(QtWidgets.QDialog):
    """Unified Settings dialog: default save directories, workflow defaults, and external tool paths."""

    settings_saved = QtCore.Signal(dict)

    def __init__(
        self,
        ctx: ws.ProjectContext,
        shell: Any = None,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.shell = shell
        self._saved_settings: dict[str, Any] | None = None
        self._tool_fields: dict[str, PathField] = {}
        self._tool_badges: dict[str, StatusBadge] = {}

        self.setWindowTitle("偏好设置 · 歌紡ぎ")
        self.resize(760, 620)
        self.setMinimumSize(640, 520)

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        # Header
        head = QtWidgets.QHBoxLayout()
        head.setSpacing(8)
        title = QtWidgets.QLabel("偏好设置", self)
        title.setProperty("role", "title")
        head.addWidget(title)
        head.addWidget(
            InfoHint(
                "所有偏好保存在本机 settings.json，与各步骤共用；已单独配置路径的工程仍优先保留工程内设置。",
                parent=self,
            )
        )
        head.addStretch(1)
        b_open_cfg = PillButton("打开配置目录", variant="ghost", parent=self)
        b_open_cfg.clicked.connect(self._open_config_folder)
        head.addWidget(b_open_cfg)
        root.addLayout(head)

        # Tabs
        self.tabs = QtWidgets.QTabWidget(self)
        self.tabs.addTab(self._build_paths_tab(), "保存位置")
        self.tabs.addTab(self._build_general_tab(), "常规与默认项")
        self.tabs.addTab(self._build_tools_tab(), "外部软件")
        root.addWidget(self.tabs, 1)

        # Footer
        foot = QtWidgets.QHBoxLayout()
        foot.setSpacing(8)
        self.btn_reset = PillButton("恢复默认", variant="ghost", parent=self)
        self.btn_reset.clicked.connect(self._on_reset)
        foot.addWidget(self.btn_reset)
        foot.addStretch(1)
        self.btn_cancel = PillButton("取消", variant="ghost", parent=self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_save = PillButton("保存设置", variant="primary", parent=self)
        self.btn_save.clicked.connect(self._on_save)
        foot.addWidget(self.btn_cancel)
        foot.addWidget(self.btn_save)
        root.addLayout(foot)

        self._load_values(ws.load_app_settings())
        self._load_tool_values()

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        apply_windows_backdrop(self, dark=THEME.tokens.is_dark)

    # ------------------------------------------------------------------ Tab 1: Save Locations
    def _build_paths_tab(self) -> QtWidgets.QWidget:
        scroll = QtWidgets.QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        host = QtWidgets.QWidget(scroll)
        lay = QtWidgets.QVBoxLayout(host)
        lay.setContentsMargins(6, 10, 6, 10)
        lay.setSpacing(12)

        card = GlassCard(
            "默认保存位置",
            hint="留空时自动跟随当前工程或源文件所在目录；填写后会作为新建工程、音轨分离、歌词保存与成品导出的默认位置。",
            parent=host,
        )
        self.f_project_root = PathField("默认工程根目录", "留空按上次位置（新建/打开单曲工程默认起始目录）", "open_dir", parent=card)
        self.f_audio_out = PathField("伴奏 / 和声输出", "留空默认在原唱同级生成子目录", "open_dir", parent=card)
        self.f_lyrics_dir = PathField("歌词打开与另存", "留空默认跟随当前工程目录", "open_dir", parent=card)
        self.f_export_dir = PathField("成品与工程导出", "留空默认 <工程目录>/exports", "open_dir", parent=card)
        for pf in (self.f_project_root, self.f_audio_out, self.f_lyrics_dir, self.f_export_dir):
            card.body.addWidget(pf)
        lay.addWidget(card)

        lex_card = GlassCard(
            "默认个人读音词典",
            hint="可选：指定 reading_lexicon 格式的个人词典 JSON，听音校对（CTC 打分）会自动一并加载其中的候选读音。",
            parent=host,
        )
        self.f_lexicon_file = PathField(
            "个人词典 JSON",
            "留空仅使用内置词典与软件内个人词条",
            "open_file",
            "词典 JSON (*.json);;所有文件 (*.*)",
            parent=lex_card,
        )
        lex_card.body.addWidget(self.f_lexicon_file)
        lay.addWidget(lex_card)

        lay.addStretch(1)
        scroll.setWidget(host)
        return scroll

    # ------------------------------------------------------------------ Tab 2: General & Defaults
    def _build_general_tab(self) -> QtWidgets.QWidget:
        scroll = QtWidgets.QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        host = QtWidgets.QWidget(scroll)
        lay = QtWidgets.QVBoxLayout(host)
        lay.setContentsMargins(6, 10, 6, 10)
        lay.setSpacing(12)

        c_ui = GlassCard("外观与启动", parent=host)
        ui_grid = QtWidgets.QGridLayout()
        ui_grid.setHorizontalSpacing(12)
        ui_grid.setVerticalSpacing(10)

        self.cmb_theme = QtWidgets.QComboBox(c_ui)
        self.cmb_theme.addItem("跟随系统", "system")
        self.cmb_theme.addItem("浅色磨砂", "light")
        self.cmb_theme.addItem("深色夜间", "dark")

        self.cmb_step = QtWidgets.QComboBox(c_ui)
        for sid, label in ws.VALID_DEFAULT_STEPS:
            self.cmb_step.addItem(label, sid)

        ui_grid.addWidget(QtWidgets.QLabel("界面外观", c_ui), 0, 0)
        ui_grid.addWidget(self.cmb_theme, 0, 1)
        ui_grid.addWidget(QtWidgets.QLabel("启动默认进入", c_ui), 0, 2)
        ui_grid.addWidget(self.cmb_step, 0, 3)
        ui_grid.setColumnStretch(1, 1)
        ui_grid.setColumnStretch(3, 1)
        c_ui.body.addLayout(ui_grid)
        lay.addWidget(c_ui)

        c_work = GlassCard("分离、注音与听音默认值", parent=host)
        w_grid = QtWidgets.QGridLayout()
        w_grid.setHorizontalSpacing(12)
        w_grid.setVerticalSpacing(10)

        self.cmb_backend = QtWidgets.QComboBox(c_work)
        self.cmb_backend.addItem("自动选择（推荐）", "auto")
        providers = ort_backend.available()
        for key, provider in ort_backend.NAMES.items():
            ok = provider in providers
            self.cmb_backend.addItem(ort_backend.LABELS[key] + ("" if ok else " · 当前不可用"), key)

        self.cmb_lang = QtWidgets.QComboBox(c_work)
        for code, lbl in (
            ("auto", "自动识别"),
            ("ja", "日语 (JA)"),
            ("ko", "韩语 · 汉谚 (KO)"),
            ("zh", "中文 (ZH)"),
            ("en", "英语 (EN)"),
        ):
            self.cmb_lang.addItem(lbl, code)

        w_grid.addWidget(QtWidgets.QLabel("默认分离设备", c_work), 0, 0)
        w_grid.addWidget(self.cmb_backend, 0, 1)
        w_grid.addWidget(QtWidgets.QLabel("默认歌词语种", c_work), 0, 2)
        w_grid.addWidget(self.cmb_lang, 0, 3)
        w_grid.setColumnStretch(1, 1)
        w_grid.setColumnStretch(3, 1)
        c_work.body.addLayout(w_grid)

        self.sw_ctc_auto = ToggleSwitch(
            True,
            "听音校对高置信自动修正",
            hint="开启时，双遍听音与词典 CTC 打分均极高置信的异读自动套用；关闭时全部推入待核对列表由人工逐一确认。",
            parent=c_work,
        )
        c_work.body.addWidget(self.sw_ctc_auto)
        lay.addWidget(c_work)

        c_timing = GlassCard("逐字打轴", parent=host)
        self.sw_timing_neighbor_seek = ToggleSwitch(
            False,
            "选中邻句音节时跳转播放头",
            hint="默认只选中音节，红线和正在播放的音频不动。开启后点击邻句会跳到该字，"
                 "播放中从该处继续。刻度尺和波形始终可直接定位。",
            parent=c_timing,
        )
        c_timing.body.addWidget(self.sw_timing_neighbor_seek)
        lay.addWidget(c_timing)

        c_del = GlassCard("第 7 步默认成片与投稿", parent=host)
        d_grid = QtWidgets.QGridLayout()
        d_grid.setHorizontalSpacing(12)
        d_grid.setVerticalSpacing(10)

        self.cmb_fmt = QtWidgets.QComboBox(c_del)
        self.cmb_fmt.addItem("MKV · 原音轨直拷", "mkv")
        self.cmb_fmt.addItem("MP4 · AAC 256k", "mp4")

        self.cmb_engine = QtWidgets.QComboBox(c_del)
        self.cmb_engine.addItem("NicoKara 渲染（渐变 / 双描边）", "nico")
        self.cmb_engine.addItem("标准 ASS (libass)", "ass")
        self.cmb_engine.addItem("不烧录字幕（直拷）", "none")

        d_grid.addWidget(QtWidgets.QLabel("默认视频容器", c_del), 0, 0)
        d_grid.addWidget(self.cmb_fmt, 0, 1)
        d_grid.addWidget(QtWidgets.QLabel("默认字幕引擎", c_del), 0, 2)
        d_grid.addWidget(self.cmb_engine, 0, 3)
        d_grid.setColumnStretch(1, 1)
        d_grid.setColumnStretch(3, 1)
        c_del.body.addLayout(d_grid)

        up_row = QtWidgets.QHBoxLayout()
        up_row.setSpacing(8)
        up_row.addWidget(QtWidgets.QLabel("默认投稿网址", c_del))
        self.ed_upload_url = QtWidgets.QLineEdit(c_del)
        self.ed_upload_url.setPlaceholderText(DEFAULT_UPLOAD_URL)
        up_row.addWidget(self.ed_upload_url, 1)
        self.cmb_upload_preset = QtWidgets.QComboBox(c_del)
        self.cmb_upload_preset.addItem("常用预设…", "")
        for name, url in UPLOAD_URL_PRESETS:
            self.cmb_upload_preset.addItem(name, url)
        self.cmb_upload_preset.currentIndexChanged.connect(self._on_upload_preset_picked)
        up_row.addWidget(self.cmb_upload_preset)
        c_del.body.addLayout(up_row)

        lay.addWidget(c_del)
        lay.addStretch(1)
        scroll.setWidget(host)
        return scroll

    # ------------------------------------------------------------------ Tab 3: External Tools
    def _build_tools_tab(self) -> QtWidgets.QWidget:
        scroll = QtWidgets.QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        host = QtWidgets.QWidget(scroll)
        lay = QtWidgets.QVBoxLayout(host)
        lay.setContentsMargins(6, 10, 6, 10)
        lay.setSpacing(10)

        card = GlassCard(
            "本机外部软件路径",
            hint="留空时自动从注册表与常见盘符探测；如安装在自定义目录，可在此指定可执行文件 (.exe)。",
            parent=host,
        )
        for spec in ws.TOOL_SPECS:
            row = QtWidgets.QHBoxLayout()
            row.setSpacing(8)
            pf = PathField(
                spec.label,
                f"自动探测（{', '.join(spec.exe_names[:2])}）",
                "open_file",
                "可执行文件 (*.exe);;所有文件 (*.*)",
                parent=card,
            )
            badge = StatusBadge("未检测", "muted", parent=card)
            badge.setFixedWidth(74)
            row.addWidget(pf, 1)
            row.addWidget(badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
            card.body.addLayout(row)
            self._tool_fields[spec.key] = pf
            self._tool_badges[spec.key] = badge

        lay.addWidget(card)
        lay.addStretch(1)
        scroll.setWidget(host)
        return scroll

    # ------------------------------------------------------------------ Data Binding & Actions
    def _set_combo(self, combo: QtWidgets.QComboBox, value: str) -> None:
        idx = combo.findData(value)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def _load_values(self, cfg: dict[str, Any]) -> None:
        self.f_project_root.set_path(cfg.get("default_project_root", ""), emit=False)
        self.f_audio_out.set_path(cfg.get("default_audio_output_dir", ""), emit=False)
        self.f_lyrics_dir.set_path(cfg.get("default_lyrics_dir", ""), emit=False)
        self.f_export_dir.set_path(cfg.get("default_export_dir", ""), emit=False)
        self.f_lexicon_file.set_path(cfg.get("default_lexicon_file", ""), emit=False)

        self._set_combo(self.cmb_theme, cfg.get("theme_mode", "system"))
        self._set_combo(self.cmb_step, cfg.get("default_step", "mad"))
        self._set_combo(self.cmb_backend, cfg.get("audio_backend", "auto"))
        self._set_combo(self.cmb_lang, cfg.get("default_lyrics_lang", "auto"))
        self._set_combo(self.cmb_fmt, cfg.get("default_delivery_format", "mkv"))
        self._set_combo(self.cmb_engine, cfg.get("default_delivery_engine", "nico"))
        self.sw_ctc_auto.setChecked(bool(cfg.get("ctc_auto_fix", True)), animate=False)
        self.sw_timing_neighbor_seek.setChecked(cfg.get("timing_neighbor_seek") is True, animate=False)
        self.ed_upload_url.setText(cfg.get("upload_url", DEFAULT_UPLOAD_URL))

    def _load_tool_values(self) -> None:
        env = self.ctx.environment(refresh=False)
        detected_tools = env.get("tools") or {}
        overrides = dict(self.ctx.tool_paths or {})
        for spec in ws.TOOL_SPECS:
            pf = self._tool_fields[spec.key]
            badge = self._tool_badges[spec.key]
            ov = str(overrides.get(spec.key) or "")
            info = detected_tools.get(spec.key) or {}
            found_path = str(info.get("path") or "")
            pf.set_path(ov or found_path, emit=False)
            badge.setToolTip("")
            if ov and Path(ov).is_file():
                badge.set_tone("ok", "手动指定")
            elif ov:
                badge.set_tone("warn", "路径失效")
                if found_path and Path(found_path).is_file():
                    badge.setToolTip(f"当前使用自动探测到的程序：{found_path}")
                else:
                    badge.setToolTip("未找到可用程序，请重新选择路径。")
            elif found_path and Path(found_path).is_file():
                badge.set_tone("info", "已探测")
            else:
                badge.set_tone("muted", "未找到")

    def _on_upload_preset_picked(self, index: int) -> None:
        url = self.cmb_upload_preset.itemData(index)
        if url:
            self.ed_upload_url.setText(str(url))
            with QtCore.QSignalBlocker(self.cmb_upload_preset):
                self.cmb_upload_preset.setCurrentIndex(0)

    def _open_config_folder(self) -> None:
        folder = lyric_files.SETTINGS.parent
        folder.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(folder))
        except OSError:
            pass

    def _collect_values(self) -> dict[str, Any]:
        raw_url = self.ed_upload_url.text().strip()
        if raw_url:
            try:
                norm_url = normalize_upload_url(raw_url)
            except ValueError as exc:
                raise ValueError(f"默认投稿网址无效：{exc}") from exc
        else:
            norm_url = DEFAULT_UPLOAD_URL

        return {
            "default_project_root": self.f_project_root.path(),
            "default_audio_output_dir": self.f_audio_out.path(),
            "default_lyrics_dir": self.f_lyrics_dir.path(),
            "default_export_dir": self.f_export_dir.path(),
            "default_lexicon_file": self.f_lexicon_file.path(),
            "theme_mode": str(self.cmb_theme.currentData() or "system"),
            "default_step": str(self.cmb_step.currentData() or "mad"),
            "audio_backend": str(self.cmb_backend.currentData() or "auto"),
            "default_lyrics_lang": str(self.cmb_lang.currentData() or "auto"),
            "default_delivery_format": str(self.cmb_fmt.currentData() or "mkv"),
            "default_delivery_engine": str(self.cmb_engine.currentData() or "nico"),
            "ctc_auto_fix": bool(self.sw_ctc_auto.isChecked()),
            "timing_neighbor_seek": self.sw_timing_neighbor_seek.isChecked(),
            "upload_url": norm_url,
        }

    def _on_reset(self) -> None:
        self._load_values(dict(ws.DEFAULT_APP_SETTINGS))

    def _on_save(self) -> None:
        try:
            vals = self._collect_values()
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "请检查设置", str(exc))
            return

        saved = ws.save_app_settings(vals)
        THEME.set_mode(saved["theme_mode"])

        # Persist external tool overrides only when user changed or explicitly cleared/set them
        env = self.ctx.environment(refresh=False)
        detected_tools = env.get("tools") or {}
        tool_changed = False
        for spec in ws.TOOL_SPECS:
            raw_p = self._tool_fields[spec.key].path()
            cur_ov = str(self.ctx.tool_paths.get(spec.key) or "")
            auto_p = str((detected_tools.get(spec.key) or {}).get("path") or "")
            if not raw_p:
                if cur_ov:
                    self.ctx.set_tool_path(spec.key, "")
                    tool_changed = True
            elif raw_p != auto_p or cur_ov:
                if raw_p != cur_ov:
                    self.ctx.set_tool_path(spec.key, raw_p)
                    tool_changed = True

        self._saved_settings = saved
        self.ctx.emit("settings.changed", saved)
        if not tool_changed:
            self.ctx.emit("context.changed", {"settings": True})
        self.settings_saved.emit(saved)
        if self.shell is not None and hasattr(self.shell, "toast"):
            self.shell.toast("设置已保存", "默认保存位置与偏好已立即生效。", tone="ok")
        self.accept()

    @property
    def saved_settings(self) -> dict[str, Any] | None:
        return self._saved_settings
