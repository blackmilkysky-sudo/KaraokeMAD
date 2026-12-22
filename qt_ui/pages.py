"""All 7 modern frosted-glass workflow pages for Utatsumugi (歌紡ぎ)."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
MAD_DIR = ROOT / "mad"
for _p in (str(ROOT), str(MAD_DIR), str(ROOT / "vendor"), str(ROOT / "audio_vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PySide6 import QtCore, QtGui, QtWidgets

import audio_tools
import backing_vocals as bv
import dual_ruby as dr
import interchange
from layout import Layout, load_project, primary
import lyric_files
import korean_mixed
import loanword_ruby
import lyrics as lyrics_mod
import main_kana
import hentaigana_font
import model_kit
import nle_launcher
import ort_backend
import project_ir as ir
import proofing
import readings
import ruby_positions
import separate as sep_mod
import workflow_state as ws
from qt_ui.lyrics_extras import (
    AudioProofDialog,
    DualRubyPreviewWidget,
    LyricsSearchDialog,
    NameProofDialog,
    PersonalDictDialog,
    RubyProofreadingWidget,
)
from qt_ui.mad_editor import QtMadEditorWidget
from qt_ui.timing_editor import SyllableRibbonWorkbench
from qt_ui.widgets import (
    CollapsibleGlassCard,
    FrostedMenu,
    GlassCard,
    InfoHint,
    PathField,
    PillButton,
    SlotPlaceholder,
    StatusBadge,
    ToggleSwitch,
)


@dataclass(frozen=True)
class QtStepSpec:
    step_id: str
    number: int
    title: str
    nav_label: str
    subtitle: str
    stage_tag: str
    factory: Callable[[ws.ProjectContext, Any, QtWidgets.QWidget | None], "BasePage"]


class BasePage(QtWidgets.QWidget):
    """Base contract for every workflow page mounted in UtatsumugiWindow."""

    step_id: str = ""

    def __init__(self, context: ws.ProjectContext, shell: Any, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = context
        self.shell = shell
        self._ctx_refresh_cb: Callable[[Any], None] | None = None

    def _bind_context_refresh(self) -> None:
        if self._ctx_refresh_cb is not None:
            return
        self._ctx_refresh_cb = lambda _p: QtCore.QTimer.singleShot(0, self, self.refresh)
        self.ctx.subscribe("context.changed", self._ctx_refresh_cb)

    def _unbind_context_refresh(self) -> None:
        cb = self._ctx_refresh_cb
        if cb is not None:
            self.ctx.unsubscribe("context.changed", cb)
            self._ctx_refresh_cb = None

    def on_enter(self, payload: Any = None) -> None:
        self.refresh()

    def on_leave(self) -> bool:
        return True

    def refresh(self) -> None:
        pass

    def on_video_audio_changed(self, path: str) -> None:
        """Drop stale local overrides when the user selects a new video soundtrack."""

    def can_close(self) -> bool:
        return True

    def cleanup(self) -> None:
        self._unbind_context_refresh()


class _OptionalExtension(SlotPlaceholder):
    """Keep the original extension IDs usable without an empty placeholder."""

    def __init__(self, key: str, shell: Any, ctx: ws.ProjectContext) -> None:
        self._mounted = False
        super().__init__(key, "", "", (), shell, ctx)
        self.setVisible(self._mounted)

    def mount_widget(self, factory):
        widget = super().mount_widget(factory)
        self._mounted = True
        self.show()
        return widget


def _scroll_page(parent: QtWidgets.QWidget, title: str, hint: str = "") -> tuple[QtWidgets.QVBoxLayout, QtWidgets.QVBoxLayout]:
    """Create a spacious scrollable page with a crisp title + '!' hover hint (no wall-of-text subtitles)."""
    outer = QtWidgets.QVBoxLayout(parent)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)

    scroll = QtWidgets.QScrollArea(parent)
    scroll.setWidgetResizable(True)
    outer.addWidget(scroll, 1)

    content = QtWidgets.QWidget()
    content.setObjectName("ScrollContent")
    content.setStyleSheet("#ScrollContent { background: transparent; }")
    body = QtWidgets.QVBoxLayout(content)
    body.setContentsMargins(22, 16, 22, 22)
    body.setSpacing(12)

    head = QtWidgets.QHBoxLayout()
    head.setSpacing(8)
    t_lbl = QtWidgets.QLabel(title, content)
    t_lbl.setProperty("role", "page-title")
    head.addWidget(t_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
    if hint:
        head.addWidget(InfoHint(hint, parent=content), 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
    head.addStretch(1)
    body.addLayout(head)

    scroll.setWidget(content)
    return outer, body


def _launch_helper_script(mode: str, *extra_args: str) -> None:
    """Launch legacy standalone Tkinter lyrics editor seamlessly in background Python."""
    py = ROOT / "runtime" / "pythonw.exe"
    exe = str(py) if py.is_file() else sys.executable
    if mode == "legacy_lyrics":
        subprocess.Popen([exe, "-X", "utf8", str(ROOT / "app.py"), "--legacy-ui", *extra_args], cwd=str(ROOT))


# =============================================================================
# Step 1: Project & Environment Detection
# =============================================================================

class ProjectPage(BasePage):
    step_id = "project"

    _dl_progress = QtCore.Signal(int, str)
    _dl_done = QtCore.Signal(object, str)

    def __init__(self, context: ws.ProjectContext, shell: Any, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(context, shell, parent)
        self._dl_running = False
        self._dl_cancel = threading.Event()
        self._dl_progress.connect(self._on_model_dl_progress)
        self._dl_done.connect(self._on_model_dl_done)
        _, body = _scroll_page(self, "工程与环境", "管理单曲工程素材，检测本机模型与外部剪辑软件")

        # Card 1: Workspace
        self.proj_badge = StatusBadge("快捷模式", "info")
        c1 = GlassCard("工程工作区", hint="创建歌曲文件夹后，伴奏、歌词、打轴与 MAD 产物自动归档流转", badge=self.proj_badge)
        self.proj_info = QtWidgets.QLabel("")
        self.proj_info.setProperty("role", "subtitle")
        self.proj_info.setWordWrap(True)
        self.proj_info.setVisible(False)
        c1.body.addWidget(self.proj_info)

        row1 = QtWidgets.QHBoxLayout()
        b_new = PillButton("新建工程…", variant="primary")
        b_new.clicked.connect(self._new_project)
        b_open = PillButton("打开工程…", variant="soft")
        b_open.clicked.connect(self._open_project)
        b_dir = PillButton("打开目录", variant="default")
        b_dir.clicked.connect(lambda: os.startfile(str(self.ctx.working_dir())))
        row1.addWidget(b_new)
        row1.addWidget(b_open)
        row1.addWidget(b_dir)
        health = PillButton("文件检查", variant="soft")
        health.setToolTip("检查工程清单内的文件路径并重连缺失项")
        health.clicked.connect(self.project_health)
        row1.addWidget(health)
        row1.addStretch(1)
        c1.body.addLayout(row1)

        rec_row = QtWidgets.QHBoxLayout()
        self.recent_combo = QtWidgets.QComboBox()
        b_rec = PillButton("载入", variant="ghost")
        b_rec.clicked.connect(self._load_recent)
        rec_row.addWidget(QtWidgets.QLabel("最近工程："))
        rec_row.addWidget(self.recent_combo, 1)
        rec_row.addWidget(b_rec)
        from qt_ui import workflow_tools
        tools = PillButton("自动与自检 ▾", variant="soft")
        tools.clicked.connect(lambda: workflow_tools.project_menu(self,tools))
        rec_row.addWidget(tools)
        c1.body.addLayout(rec_row)

        self.asset_tree = QtWidgets.QTreeWidget()
        self.asset_tree.setHeaderLabels(["素材类别", "状态", "完整路径"])
        self.asset_tree.setRootIsDecorated(False)
        self.asset_tree.setMinimumHeight(210)
        self.asset_tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.asset_tree.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.asset_tree.header().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
        c1.body.addWidget(self.asset_tree)
        body.addWidget(c1)

        # Card 2: Environment Detection
        c2 = GlassCard("环境与软件", hint="自动检测 Python / FFmpeg / UVR 与听音模型 / RhythmicaLyrics / NicoKara / Adobe & 达芬奇")
        self.env_lbl = QtWidgets.QLabel("正在检测…")
        self.env_lbl.setProperty("role", "subtitle")
        self.env_lbl.setWordWrap(True)
        c2.body.addWidget(self.env_lbl)

        self.env_guide_lbl = QtWidgets.QLabel("")
        self.env_guide_lbl.setProperty("role", "subtitle")
        self.env_guide_lbl.setWordWrap(True)
        self.env_guide_lbl.setVisible(False)
        c2.body.addWidget(self.env_guide_lbl)

        runtime_btns = QtWidgets.QHBoxLayout()
        b_scan = PillButton("重新扫描", variant="soft")
        b_scan.clicked.connect(lambda: self._refresh_env(True))
        self.btn_dl_all_models = PillButton("下载缺失模型", variant="soft")
        self.btn_dl_all_models.setToolTip("一键下载全部缺失的本地 AI 模型（支持国内镜像自动回退与 SHA-256 校验）")
        self.btn_dl_all_models.clicked.connect(self._download_missing_models)
        self.btn_cancel_dl_models = PillButton("取消下载", variant="ghost")
        self.btn_cancel_dl_models.setVisible(False)
        self.btn_cancel_dl_models.clicked.connect(self._cancel_model_download)
        self.btn_runtime_guide = PillButton("获取环境 ▾", variant="ghost")
        self.btn_runtime_guide.setToolTip("便携压缩包、FFmpeg、GPU 加速与离线模型目录")
        self.btn_runtime_guide.clicked.connect(self._open_runtime_menu)
        runtime_btns.addWidget(b_scan)
        runtime_btns.addWidget(self.btn_dl_all_models)
        runtime_btns.addWidget(self.btn_cancel_dl_models)
        runtime_btns.addWidget(self.btn_runtime_guide)
        runtime_btns.addStretch(1)
        c2.body.addLayout(runtime_btns)

        self.env_dl_prog = QtWidgets.QProgressBar()
        self.env_dl_prog.setRange(0, 100)
        self.env_dl_prog.setVisible(False)
        self.env_dl_status = QtWidgets.QLabel("")
        self.env_dl_status.setProperty("role", "subtitle")
        self.env_dl_status.setWordWrap(True)
        self.env_dl_status.setVisible(False)
        c2.body.addWidget(self.env_dl_prog)
        c2.body.addWidget(self.env_dl_status)

        env_btns = QtWidgets.QHBoxLayout()
        b_launch_tool = PillButton("启动选中软件", variant="primary")
        b_launch_tool.setToolTip("直接启动下方选中的本机剪辑或字幕软件")
        b_launch_tool.clicked.connect(self._launch_selected_tool)
        b_set = PillButton("指定路径…", variant="default")
        b_set.clicked.connect(self._override_tool)
        self.btn_tool_download = PillButton("官方下载页", variant="default")
        self.btn_tool_download.setToolTip("在浏览器中打开下方选中外部软件的官方下载页面")
        self.btn_tool_download.clicked.connect(self._open_tool_download_url)
        env_btns.addWidget(b_launch_tool)
        env_btns.addWidget(b_set)
        env_btns.addWidget(self.btn_tool_download)
        env_btns.addStretch(1)
        c2.body.addLayout(env_btns)

        self.tool_tree = QtWidgets.QTreeWidget()
        self.tool_tree.setHeaderLabels(["外部软件", "阶段", "状态", "路径"])
        self.tool_tree.setRootIsDecorated(False)
        self.tool_tree.setMinimumHeight(195)
        self.tool_tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.tool_tree.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.tool_tree.header().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.tool_tree.header().setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Stretch)
        c2.body.addWidget(self.tool_tree)
        body.addWidget(c2)

        # Card 3: Agent CLI (collapsible so page stays uncluttered)
        c3 = CollapsibleGlassCard(
            "Agent CLI 参考",
            hint="支持 GPT / Codex / Antigravity / DeepSeek Harness 直接以 JSON 协议调用各步骤",
            expanded=False,
        )
        cli = QtWidgets.QLabel(
            "• 歌词：.\\runtime\\python.exe -X utf8 lyrics.py <歌词> --annotate kana\n"
            "• 核对：.\\runtime\\python.exe -X utf8 proof_cli.py <歌词> --audio <原唱>\n"
            "• 伴奏：.\\runtime\\python.exe -X utf8 separate.py <原唱> <输出目录>\n"
            "• 和声：.\\runtime\\python.exe -X utf8 backing_vocals.py <原唱> <输出目录> --bracket-gate --lyrics <LRC>\n"
            "• 打轴：.\\runtime\\python.exe -X utf8 auto_timing.py align <歌词> <人声> --output <逐字.lrc>\n"
            "• 外部打轴桥接：.\\runtime\\python.exe -X utf8 timing_bridge.py status|launch sug|link|rl|import-result <成品>\n"
            "• MAD ：.\\runtime\\python.exe -X utf8 mad\\agent_cli.py inspect|edit|align-audio|export <mad_project.json>"
        )
        cli.setProperty("role", "mono")
        cli.setWordWrap(True)
        cli.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        c3.body.addWidget(cli)
        body.addWidget(c3)

        body.addWidget(_OptionalExtension("project.extensions", self.shell, self.ctx))
        body.addStretch(1)

        self._bind_context_refresh()
        self.refresh()

    def project_health(self):
        from qt_ui.project_health import ProjectHealthDialog, SCALAR_SLOTS
        ctx = self.ctx
        snapshot = ctx.to_dict()
        dlg = ProjectHealthDialog(snapshot, ctx.project_dir or ctx.working_dir(), parent=self)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted or not dlg.relinks:
            return
        changes = {}
        try:
            for key, path in dlg.relinks.items():
                if not Path(path).is_file():
                    raise ValueError(f"文件不可用 {path}")
                field, _, sub = key.partition(".")
                if field in ("exports", "mad_videos") and sub:
                    current = changes.setdefault(field, getattr(ctx, field).copy())
                    index = int(sub) if field == "mad_videos" else sub
                    if current[index] != snapshot[field][index]:
                        raise ValueError("工程已变化，请重新检查")
                    current[index] = path
                elif key in {s[0] for s in SCALAR_SLOTS} and getattr(ctx,key) == snapshot[key]:
                    changes[key] = path
                else:
                    raise ValueError("无法安全重连 "+key)
            if 'mad_project_file' in changes:
                if any(w.ctx is ctx and w.session.dirty for w in QtWidgets.QApplication.allWidgets()
                       if isinstance(w, QtMadEditorWidget)):
                    raise ValueError("请先保存第六步的剪辑修改，再重连 MAD 工程")
                data = json.loads(Path(changes['mad_project_file']).read_text(encoding="utf-8-sig"))
                if not isinstance(data,dict) or not ('tracks' in data or 'cuts' in data):
                    raise ValueError("所选 JSON 不是 MAD 时间线")
                ir.TimelineSession.load(changes['mad_project_file'])
            ctx.update(require_save=True, **changes)
            self.refresh()
            self.shell.toast("已更新工程路径", f"共 {len(dlg.relinks)} 项", tone="ok")
        except (OSError, ValueError, IndexError, KeyError) as exc:
            self.shell.toast("重连失败", str(exc), tone="error")

    def _new_project(self) -> None:
        init_dir = str(ws.default_save_dir("project", self.ctx))
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "选择或新建单曲工程文件夹", init_dir)
        if not folder:
            return
        p = self.ctx.create_project(folder)
        self.shell.toast("已创建单曲工程", p.parent.name, tone="ok")
        self.refresh()

    def _open_project(self) -> None:
        init_dir = str(ws.default_save_dir("project", self.ctx))
        chosen, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "打开工程清单（取消后可选择整个歌曲文件夹）", init_dir, "歌紡ぎ 工程 (utatsumugi.project.json karaokemad.project.json *.json)"
        )
        if not chosen:
            chosen = QtWidgets.QFileDialog.getExistingDirectory(self, "选择歌曲文件夹", init_dir)
        if not chosen:
            return
        p = self.ctx.open_project(chosen)
        self.shell.toast("已载入工程", p.parent.name, tone="ok")
        self.refresh()

    def _load_recent(self) -> None:
        val = self.recent_combo.currentText().strip()
        if not val:
            return
        if not Path(val).exists():
            self.shell.toast("工程路径已失效", val, tone="warn")
            return
        self.ctx.open_project(val)
        self.shell.toast("已载入最近工程", Path(val).parent.name, tone="ok")
        self.refresh()

    def _launch_selected_tool(self) -> None:
        it = self.tool_tree.currentItem()
        if not it:
            self.shell.toast("请先选中一个软件条目", "", tone="info")
            return
        key = it.data(0, QtCore.Qt.ItemDataRole.UserRole)
        if key in ("after_effects", "premiere", "audition", "davinci", "nicokara"):
            res = nle_launcher.launch_tool(key)
            if res.get("ok"):
                self.shell.toast("已启动本地软件", res.get("message", ""), tone="ok")
            else:
                self.shell.toast("无法启动软件", res.get("error", ""), tone="warn")
            return
        path = self.ctx.tool_path(key)
        if path and Path(path).is_file():
            subprocess.Popen([path])
            self.shell.toast("已启动外部软件", Path(path).name, tone="ok")
        else:
            self.shell.toast("未找到软件路径", "请点击「指定路径…」进行配置。", tone="warn")

    def _override_tool(self) -> None:
        it = self.tool_tree.currentItem()
        if not it:
            self.shell.toast("请先选中一个软件条目", "", tone="info")
            return
        key = it.data(0, QtCore.Qt.ItemDataRole.UserRole)
        chosen, _ = QtWidgets.QFileDialog.getOpenFileName(self, "选择可执行文件", "", "可执行文件 (*.exe);;所有文件 (*.*)")
        if chosen:
            self.ctx.set_tool_path(key, chosen)
            self._refresh_env(False)
            self.shell.toast("已保存软件路径", chosen, tone="ok")

    def can_close(self) -> bool:
        if self._dl_running:
            self.shell.toast("模型仍在下载中", "请等待完成或先点击「取消下载」。", tone="warn")
            return False
        return True

    def cleanup(self) -> None:
        self._dl_cancel.set()
        super().cleanup()

    def _open_url(self, url: str, title: str = "已打开网页") -> None:
        if not url:
            self.shell.toast("暂无可用链接", "", tone="info")
            return
        QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))
        self.shell.toast(title, url, tone="info")

    def _open_tool_download_url(self) -> None:
        it = self.tool_tree.currentItem()
        if not it:
            self.shell.toast("请先选中一个软件条目", "", tone="info")
            return
        key = it.data(0, QtCore.Qt.ItemDataRole.UserRole)
        url = ws.tool_download_url(key)
        if not url:
            self.shell.toast("该条目暂无官方下载链接", "", tone="info")
            return
        self._open_url(url, f"已打开 {it.text(0)} 官方下载页")

    def _open_runtime_menu(self) -> None:
        menu = FrostedMenu(self)
        menu.add_header("运行环境与离线资源")
        menu.add_action(
            "下载完整便携压缩包（GitHub Releases）",
            lambda: self._open_url(ws.PORTABLE_RELEASE_URL, "已打开便携包发布页"),
        )
        missing = model_kit.missing_models()
        dl_label = (
            f"一键下载缺失 AI 模型（{len(missing)} 项，约 {model_kit.missing_size_mb(missing):.0f} MB）"
            if missing
            else "本地 AI 模型已全部就绪"
        )
        menu.add_action(dl_label, self._download_missing_models, enabled=bool(missing) and not self._dl_running)
        menu.add_separator()
        menu.add_action(
            "FFmpeg 官方构建页（gyan.dev）",
            lambda: self._open_url(ws.RUNTIME_DOWNLOAD_URLS["ffmpeg"], "已打开 FFmpeg 官方下载页"),
        )
        menu.add_action(
            "Windows DirectML GPU 加速说明",
            lambda: self._open_url(ws.RUNTIME_DOWNLOAD_URLS["onnxruntime_directml"], "已打开 GPU 加速说明"),
        )
        def _open_models_dir() -> None:
            model_kit.FOLDER.mkdir(parents=True, exist_ok=True)
            os.startfile(str(model_kit.FOLDER))
        menu.add_action("打开本地模型目录 (models/)", _open_models_dir)
        menu.popup_under(self.btn_runtime_guide)

    def _download_missing_models(self) -> None:
        if self._dl_running:
            return
        missing = model_kit.missing_models()
        if not missing:
            self.shell.toast("全部本地 AI 模型均已就绪", "", tone="ok")
            self._refresh_env(True)
            return
        self._dl_cancel = threading.Event()
        cancel_ev = self._dl_cancel
        self._dl_running = True
        self.btn_dl_all_models.setEnabled(False)
        self.btn_cancel_dl_models.setEnabled(True)
        self.btn_cancel_dl_models.setVisible(True)
        self.env_dl_prog.setVisible(True)
        self.env_dl_prog.setValue(2)
        self.env_dl_status.setVisible(True)
        mb = model_kit.missing_size_mb(missing)
        self.env_dl_status.setText(f"正在下载 {len(missing)} 个缺失模型（约 {mb:.0f} MB）…")

        def _work() -> None:
            try:
                model_kit.install(
                    missing,
                    lambda pct, msg: self._dl_progress.emit(pct, msg),
                    cancelled=cancel_ev.is_set,
                )
                self._dl_done.emit({"downloaded": missing}, "")
            except InterruptedError as exc:
                self._dl_done.emit({"cancelled": True}, str(exc))
            except Exception as exc:
                self._dl_done.emit(None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def _cancel_model_download(self) -> None:
        if not self._dl_running:
            return
        self._dl_cancel.set()
        self.btn_cancel_dl_models.setEnabled(False)
        self.env_dl_status.setText("正在取消模型下载…")

    def _on_model_dl_progress(self, pct: int, msg: str) -> None:
        self.env_dl_prog.setValue(max(0, min(100, pct)))
        self.env_dl_status.setText(msg)

    def _on_model_dl_done(self, res: Any, err: str) -> None:
        self._dl_running = False
        self.btn_cancel_dl_models.setVisible(False)
        self.env_dl_prog.setVisible(False)
        self._refresh_env(True)
        self.ctx.emit("environment.changed", self.ctx.environment())
        if isinstance(res, dict) and res.get("cancelled"):
            self.env_dl_status.setText(err or "已取消模型下载。")
            self.shell.toast("已取消模型下载", "", tone="warn")
            return
        if err:
            self.env_dl_status.setText("模型下载失败：" + err)
            self.shell.toast("模型下载失败", "可检查网络后重试，或展开查看详情。", tone="error", detail=err)
            return
        downloaded = res.get("downloaded", []) if isinstance(res, dict) else []
        self.env_dl_status.setText("全部缺失模型已下载并校验通过。")
        self.shell.toast("本地 AI 模型已就绪", f"共校验 {len(downloaded)} 个文件", tone="ok")

    def _refresh_env(self, force: bool = False) -> None:
        env = self.ctx.environment(refresh=force)
        py = env["python"]
        m = env["models"]
        kara_ok = "就绪" if model_kit.ready(model_kit.KARA_2) else "未下载"
        rev_ok = "就绪" if model_kit.ready(model_kit.REVERB_HQ) else "未下载"
        devices = [ort_backend.LABELS[k] for k,v in ort_backend.NAMES.items() if v in env["onnx_providers"]]
        self.env_lbl.setText(
            f"ONNX {' / '.join(devices) or '缺失'} · "
            f"Python {py['version']}（{'便携运行时' if py['portable'] else '系统'}） · "
            f"FFmpeg {'就绪' if env['ffmpeg']['found'] else '缺失'} · "
            f"Inst_HQ_3 {'就绪' if m['uvr_mdx']['ready'] else '缺失'} · "
            f"和声 KARA_2 {kara_ok} · 去混响 {rev_ok} · 听音 CTC {'就绪' if m['kana_ctc']['ready'] else '缺失'}"
        )
        missing = list(env.get("missing_models") if "missing_models" in env else model_kit.missing_models())
        if missing:
            mb = float(env.get("missing_models_mb", model_kit.missing_size_mb(missing)))
            self.btn_dl_all_models.setText(f"下载缺失模型 ({len(missing)}项 · ~{mb:.0f}MB)")
            self.btn_dl_all_models.setEnabled(not self._dl_running)
        else:
            self.btn_dl_all_models.setText("AI 模型已全部就绪")
            self.btn_dl_all_models.setEnabled(False)

        actionable = [g for g in ws.runtime_guidance(env) if g.get("severity") in ("error", "warn")]
        if actionable:
            summary = " · ".join(f"{g['title']}：{g['detail']}" for g in actionable)
            self.env_guide_lbl.setText("提示：" + summary)
            self.env_guide_lbl.setVisible(True)
        else:
            self.env_guide_lbl.setText("")
            self.env_guide_lbl.setVisible(False)

        self.tool_tree.clear()
        for key, info in env["tools"].items():
            it = QtWidgets.QTreeWidgetItem([info["label"], info["stage"], "已就绪" if info["found"] else "未找到", info["path"] or "—"])
            it.setData(0, QtCore.Qt.ItemDataRole.UserRole, key)
            self.tool_tree.addTopLevelItem(it)

    def refresh(self) -> None:
        if self.ctx.project_file:
            self.proj_badge.set_tone("ok", "已建工程")
            self.proj_info.setText(f"{self.ctx.song_title} · {self.ctx.project_file}")
            self.proj_info.setVisible(True)
        else:
            self.proj_badge.set_tone("info", "快捷模式")
            self.proj_info.setVisible(False)

        self.asset_tree.clear()
        rows = [
            ("原唱音频", self.ctx.source_audio),
            ("纯伴奏", self.ctx.instrumental_audio),
            ("分离人声", self.ctx.vocals_audio),
            ("留和声伴奏", self.ctx.chorus_audio),
            ("独立和声", self.ctx.exports.get("backing_vocals", "")),
            ("歌词编辑稿", self.ctx.lyrics_file),
            ("逐字打轴 LRC", self.ctx.timed_lrc),
            ("NicoKara 模板", self.ctx.nicokara_project),
            ("MAD 工程", self.ctx.mad_project_file),
        ]
        for lbl, p in rows:
            ok = bool(p and Path(p).is_file())
            self.asset_tree.addTopLevelItem(QtWidgets.QTreeWidgetItem([lbl, "已就绪" if ok else "未设置", p or "—"]))

        rec = ws.recent_projects()
        cur = self.recent_combo.currentText()
        self.recent_combo.clear()
        self.recent_combo.addItems(rec)
        if cur in rec:
            self.recent_combo.setCurrentText(cur)
        self._refresh_env(False)


# =============================================================================
# Step 2: Off Vocal / Inst Separation First + Collapsible Backing Vocals & Waveform Align
# =============================================================================

class AudioPage(BasePage):
    step_id = "audio"

    _sep_progress = QtCore.Signal(int, str)
    _sep_done = QtCore.Signal(object, str)
    _bv_progress = QtCore.Signal(int, str)
    _bv_done = QtCore.Signal(object, str)
    _align_done = QtCore.Signal(object, str)

    def __init__(self, context: ws.ProjectContext, shell: Any, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(context, shell, parent)
        _, body = _scroll_page(
            self,
            "伴奏分离",
            hint="使用本地 UVR-MDX-NET-Inst_HQ_3.onnx 分离 Off Vocal (instrumental.wav) 与人声 (vocals.wav)；和声提取与波形对齐默认折叠，可按需展开。",
        )

        # --- HERO CARD 1: Primary Off Vocal (Inst) & Vocals Separation ---
        self.inst_badge = StatusBadge("检查模型", "info")
        c_main = GlassCard(
            "伴奏与人声分离",
            hint="使用本地 UVR-MDX-NET-Inst_HQ_3.onnx 分离原唱，输出 44.1kHz 立体声 instrumental.wav (Off Vocal) 与 vocals.wav；已有官方伴奏可开启下方开关直接导入。",
            badge=self.inst_badge,
        )

        self._synced: dict[str, str] = {}
        self._stale_jobs = set()
        self._sep_running = False
        self._sep_cancel = threading.Event()
        self._bv_running = False
        self._bv_cancel = threading.Event()
        self._align_running = False
        self.f_main_src = PathField("原唱音频", "选择歌曲文件", "open_file", "音频 (*.flac *.wav *.mp3 *.m4a *.ogg *.aac *.mp4 *.mkv)")
        self.f_main_out = PathField("输出目录", "选择输出文件夹", "open_dir")
        for pf in (self.f_main_src, self.f_main_out):
            pf.set_start_dir_provider(lambda: str(self.ctx.working_dir()))
            c_main.body.addWidget(pf)
        self.f_main_src.changed.connect(self._on_main_src_changed)

        options = QtWidgets.QHBoxLayout()
        options.addWidget(QtWidgets.QLabel("分离设备"))
        self.backend = QtWidgets.QComboBox()
        self.backend.addItem("自动选择", "auto")
        providers = ort_backend.available()
        for key, provider in ort_backend.NAMES.items():
            enabled = provider in providers
            self.backend.addItem(ort_backend.LABELS[key] + ("" if enabled else " · 不可用"), key)
            self.backend.model().item(self.backend.count()-1).setEnabled(enabled)
        self.backend.currentIndexChanged.connect(self._save_backend)
        options.addWidget(self.backend)
        options.addWidget(InfoHint("伴奏与和声共用。自动按 CUDA、DirectML、CPU 顺序尝试，分离过程中显示实际后端。",parent=c_main))
        options.addStretch(1)
        c_main.body.addLayout(options)

        self.sw_import_inst = ToggleSwitch(
            False,
            "导入官方伴奏",
            hint="跳过 AI 分离，直接将现有官方伴奏转码为 44.1kHz 立体声 instrumental.wav",
        )
        self.sw_import_inst.toggled.connect(self._on_import_mode_toggled)
        c_main.body.addWidget(self.sw_import_inst)

        self.sep_prog = QtWidgets.QProgressBar()
        self.sep_prog.setRange(0, 100)
        self.sep_prog.setValue(0)
        self.sep_prog.setVisible(False)
        self.sep_status = QtWidgets.QLabel("")
        self.sep_status.setProperty("role", "subtitle")
        self.sep_status.setVisible(False)
        c_main.body.addWidget(self.sep_prog)
        c_main.body.addWidget(self.sep_status)

        main_btns = QtWidgets.QHBoxLayout()
        main_btns.setSpacing(8)
        self.btn_sep = PillButton("开始分离", variant="primary")
        self.btn_sep.clicked.connect(self._start_primary_separate)
        self.btn_cancel_sep = PillButton("取消", variant="ghost")
        self.btn_cancel_sep.setVisible(False)
        self.btn_cancel_sep.clicked.connect(self._cancel_primary_separate)
        self.btn_open_sep_dir = PillButton("打开输出目录", variant="default")
        self.btn_open_sep_dir.setVisible(False)
        self.btn_open_sep_dir.clicked.connect(lambda: os.startfile(self.f_main_out.path()) if self.f_main_out.path() and Path(self.f_main_out.path()).is_dir() else None)
        self.btn_audio_more = PillButton("进阶功能 ▾", variant="soft")
        self.btn_audio_more.clicked.connect(self._show_audio_menu)
        main_btns.addWidget(self.btn_sep)
        main_btns.addWidget(self.btn_cancel_sep)
        main_btns.addWidget(self.btn_open_sep_dir)
        main_btns.addWidget(self.btn_audio_more)
        main_btns.addStretch(1)
        c_main.body.addLayout(main_btns)
        body.addWidget(c_main)

        # --- COLLAPSIBLE CARD 2: Secondary Backing Vocals Extraction (Collapsed by default) ---
        self.kara_badge = StatusBadge("可选", "muted")
        self.c_bv = CollapsibleGlassCard(
            "和声提取",
            hint="基于 vocals.wav 运行 UVR_MDXNET_KARA_2.onnx 提取 Backing Vocals（backing_vocals.wav）并合成留和声伴奏 chorus_instrumental.wav；支持替换官方底轨、去混响、括号段门控与导出 Audition 三轨工程。",
            badge=self.kara_badge,
            expanded=False,
        )

        self.f_voc = PathField("人声 vocals.wav", "留空自动复用上方人声", "open_file", "WAV 音频 (*.wav *.flac)")
        self.f_voc.changed.connect(lambda p: self.ctx.bind_audio(p, role="vocals_audio") if p else None)
        self.f_bv_out = PathField("和声输出目录", "留空默认原唱同级目录", "open_dir")
        for pf in (self.f_voc, self.f_bv_out):
            pf.set_start_dir_provider(lambda: str(self.ctx.working_dir()))
            self.c_bv.body.addWidget(pf)

        self.sw_mix_inst = ToggleSwitch(
            True,
            "合成留和声伴奏",
            hint="默认开启：将提取的独立和声与纯伴奏防削波混合，输出 chorus_instrumental.wav，并同步至第 5 步预览与第 7 步导出",
        )
        self.f_inst_for_bv = PathField("纯伴奏底轨", "留空自动复用上方纯伴奏", "open_file", "音频 (*.wav *.flac *.mp3 *.m4a)")
        self.f_inst_for_bv.set_start_dir_provider(lambda: str(self.ctx.working_dir()))
        self.f_inst_for_bv.changed.connect(lambda p: self.ctx.bind_audio(p, role="instrumental_audio") if p else None)

        self.sw_official = ToggleSwitch(False, "替换为官方伴奏", hint="自动波形互相关对齐官方纯伴奏，再叠加提取出的独立和声")
        self.f_official = PathField("官方伴奏", "选择官方纯伴奏文件", "open_file", "音频 (*.flac *.wav *.mp3 *.m4a)")
        self.f_official.changed.connect(lambda p: self.ctx.bind_audio(p, role="instrumental_audio") if p else None)
        self.f_official.setVisible(False)
        self.sw_official.toggled.connect(self.f_official.setVisible)

        self.sw_dereverb = ToggleSwitch(False, "和声去混响", hint="调用 Reverb_HQ_By_FoxJoy.onnx 去除独立和声轨中残留的主唱混响尾音")

        self.sw_gate = ToggleSwitch(False, "歌词括号段门控", hint="仅在 LRC 括号 (…) / （…）帮唱段保留满音量，主歌非括号段平滑衰减防漏声")
        self.gate_box = QtWidgets.QWidget()
        g_lay = QtWidgets.QVBoxLayout(self.gate_box)
        g_lay.setContentsMargins(46, 0, 0, 2)
        g_lay.setSpacing(6)
        self.f_lrc = PathField("时间轴 LRC", "读取括号帮唱时间段", "open_file", "LRC 歌词 (*.lrc *.txt)")
        self.f_lrc.changed.connect(lambda p: self.ctx.bind_lyrics(p) if p else None)
        g_lay.addWidget(self.f_lrc)
        g_sl_row = QtWidgets.QHBoxLayout()
        self.gate_db_lbl = QtWidgets.QLabel("非括号衰减：-12 dB")
        self.gate_db_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.gate_db_slider.setRange(-24, -3)
        self.gate_db_slider.setValue(-12)
        self.gate_db_slider.valueChanged.connect(lambda v: self.gate_db_lbl.setText(f"非括号衰减：{v} dB"))
        g_sl_row.addWidget(self.gate_db_lbl)
        g_sl_row.addWidget(self.gate_db_slider, 1)
        g_lay.addLayout(g_sl_row)
        self.gate_box.setVisible(False)
        self.sw_gate.toggled.connect(self.gate_box.setVisible)

        self.sw_au = ToggleSwitch(True, "导出 AU 工程 (.sesx)", hint="含 A1 伴奏 + A2 独立和声 + A3 纯主唱参考（静音）+ 括号 Cue 标记")

        mix_row = QtWidgets.QHBoxLayout()
        self.gain_lbl = QtWidgets.QLabel("和声混音增益：0.0 dB")
        self.gain_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.gain_slider.setRange(-60, 40)
        self.gain_slider.setValue(0)
        self.gain_slider.valueChanged.connect(lambda v: self.gain_lbl.setText(f"和声混音增益：{v / 10.0:+.1f} dB"))
        mix_row.addWidget(self.gain_lbl)
        mix_row.addWidget(self.gain_slider, 1)

        for w in (self.sw_mix_inst, self.f_inst_for_bv, self.sw_official, self.f_official, self.sw_dereverb, self.sw_gate, self.gate_box, self.sw_au):
            self.c_bv.body.addWidget(w)
        self.c_bv.body.addLayout(mix_row)
        self.sw_mix_inst.toggled.connect(self._on_mix_inst_toggled)

        self.bv_prog = QtWidgets.QProgressBar()
        self.bv_prog.setRange(0, 100)
        self.bv_prog.setVisible(False)
        self.bv_status = QtWidgets.QLabel("")
        self.bv_status.setProperty("role", "subtitle")
        self.bv_status.setVisible(False)
        self.c_bv.body.addWidget(self.bv_prog)
        self.c_bv.body.addWidget(self.bv_status)

        bv_btns = QtWidgets.QHBoxLayout()
        self.btn_run_bv = PillButton("提取和声", variant="soft")
        self.btn_run_bv.clicked.connect(self._start_backing_vocals)
        self.btn_cancel_bv = PillButton("取消", variant="ghost")
        self.btn_cancel_bv.setVisible(False)
        self.btn_cancel_bv.clicked.connect(self._cancel_backing_vocals)
        self.btn_dl_models = PillButton("下载和声模型", variant="ghost")
        self.btn_dl_models.clicked.connect(self._download_missing_models)
        bv_btns.addWidget(self.btn_run_bv)
        bv_btns.addWidget(self.btn_cancel_bv)
        bv_btns.addWidget(self.btn_dl_models)
        bv_btns.addStretch(1)
        self.c_bv.body.addLayout(bv_btns)
        self._on_mix_inst_toggled(self.sw_mix_inst.isChecked())
        body.addWidget(self.c_bv)

        # --- COLLAPSIBLE CARD 3: Waveform Auto-Alignment & LUFS (Collapsed by default) ---
        self.c_al = CollapsibleGlassCard(
            "波形对齐与响度",
            hint="毫秒级校正 MV / 原唱 / 伴奏前奏时长差异，测量 EBU R128 响度并带 -1.0 dBTP 防削波保护，可导出 Audition (.sesx)。",
            badge=StatusBadge("可选", "muted"),
            expanded=False,
        )
        self.f_ref = PathField("参考音轨 (A1)", "选择基准音轨", "open_file", "音频 (*.flac *.wav *.mp3 *.m4a *.ogg *.mp4 *.mkv)")
        self.f_tgt = PathField("待对齐音轨 (A2)", "选择待对齐音轨", "open_file", "音频 (*.flac *.wav *.mp3 *.m4a *.ogg *.mp4 *.mkv)")
        self.f_ref.changed.connect(lambda p: self.ctx.bind_audio(p, role="source_audio") if p and not self.ctx.source_audio else None)
        self.f_tgt.changed.connect(lambda p: self.ctx.bind_audio(p, role="instrumental_audio") if p and not self.ctx.instrumental_audio else None)
        self.c_al.body.addWidget(self.f_ref)
        self.c_al.body.addWidget(self.f_tgt)

        al_btns = QtWidgets.QHBoxLayout()
        self.btn_align = PillButton("计算偏移与响度", variant="soft")
        self.btn_align.clicked.connect(self._run_align)
        b_au = PillButton("导出 AU (.sesx)", variant="default")
        b_au.clicked.connect(self._export_align_au)
        b_open_au = PillButton("在 Audition 打开", variant="soft")
        b_open_au.setToolTip("打开已导出的 .sesx 对齐工程（若尚未导出则先导出）到本机 Adobe Audition")
        b_open_au.clicked.connect(self._open_in_audition)
        b_go_mad = PillButton("前往 MAD 剪辑 →", variant="ghost")
        b_go_mad.clicked.connect(lambda: self.shell.go_to("mad"))
        al_btns.addWidget(self.btn_align)
        al_btns.addWidget(b_au)
        al_btns.addWidget(b_open_au)
        al_btns.addStretch(1)
        al_btns.addWidget(b_go_mad)
        self.c_al.body.addLayout(al_btns)

        self.align_lbl = QtWidgets.QLabel("")
        self.align_lbl.setProperty("role", "subtitle")
        self.align_lbl.setWordWrap(True)
        self.align_lbl.setVisible(False)
        self.c_al.body.addWidget(self.align_lbl)
        body.addWidget(self.c_al)

        body.addWidget(_OptionalExtension("audio.advanced_separation", self.shell, self.ctx))
        body.addStretch(1)

        self._sep_progress.connect(self._on_sep_progress)
        self._sep_done.connect(self._on_sep_done)
        self._bv_progress.connect(self._on_bv_progress)
        self._bv_done.connect(self._on_bv_done)
        self._align_done.connect(self._on_align_done)
        self._bind_context_refresh()
        self.refresh()

    def _show_audio_menu(self) -> None:
        menu = FrostedMenu(self)
        menu.add_header("进阶功能")
        from qt_ui import workflow_tools
        menu.add_action("整曲音轨漂移诊断…",lambda:workflow_tools.audio(self),"比较 A1 和 A2，留空时用原唱和伴奏")
        menu.add_action(
            "收起和声提取" if self.c_bv.is_expanded() else "展开和声提取",
            lambda: self.c_bv.toggle(),
            "提取括号帮唱和声并合成伴奏",
        )
        menu.add_action(
            "收起波形对齐" if self.c_al.is_expanded() else "展开波形对齐与响度",
            lambda: self.c_al.toggle(),
            "校正不同版本伴奏/MV前奏时长并导出 AU .sesx",
        )
        menu.add_separator()
        menu.add_action("安装 / 校验 ONNX 模型", self._download_missing_models, "补齐 Inst_HQ_3 / KARA_2 / 去混响模型")
        menu.add_action("经典分离窗口…", self._open_classic_uvr)
        menu.popup_under(self.btn_audio_more)

    def _save_backend(self):
        self.ctx.set_extra("audio_backend", {"name":self.backend.currentData()})

    def _on_import_mode_toggled(self, import_only: bool) -> None:
        self.f_main_src.tag_lbl.setText("官方伴奏" if import_only else "原唱音频")
        self.btn_sep.setText("导入伴奏" if import_only else "开始分离")

    def _on_mix_inst_toggled(self, enabled: bool) -> None:
        self.f_inst_for_bv.setVisible(enabled)
        self.gain_lbl.setEnabled(enabled)
        self.gain_slider.setEnabled(enabled)
        self.btn_run_bv.setText("提取和声并合成" if enabled else "提取和声")

    def on_video_audio_changed(self, path: str) -> None:
        # A worker can still finish after the source was replaced. Its files
        # belong to the previous song and must not change the new bindings.
        for button in (self.btn_sep, self.btn_run_bv, self.btn_align):
            if not button.isEnabled():
                self._stale_jobs.add(button)
        self.sw_import_inst.setChecked(False)
        for field in (self.f_main_out, self.f_voc, self.f_bv_out, self.f_inst_for_bv,
                      self.f_official, self.f_tgt):
            field.set_path("", emit=False)
        self.f_main_src.set_path(path, emit=False)
        self.f_ref.set_path(path, emit=False)
        self._synced.update(main_src=path, ref=path)
        self._auto_fill_main_out(path)
        self.align_lbl.hide()

    def _discard_old_job(self, button, label) -> bool:
        if button not in self._stale_jobs:
            return False
        self._stale_jobs.remove(button)
        label.setText("已切换音源，旧任务的结果未绑定。")
        return True

    def _on_main_src_changed(self, src: str) -> None:
        self._auto_fill_main_out(src)
        if src and Path(src).is_file():
            role = "instrumental_audio" if self.sw_import_inst.isChecked() else "source_audio"
            self.ctx.bind_audio(src, role=role)

    def _auto_fill_main_out(self, src: str) -> None:
        if src and not self.f_main_out.path():
            p = Path(src)
            base_dir = ws.default_save_dir("audio", self.ctx, source_path=p)
            self.f_main_out.set_path(str(base_dir / f"{p.stem} - 分离音轨"), emit=False)

    def can_close(self) -> bool:
        if self._sep_running or self._bv_running or self._align_running:
            self.shell.toast("音频任务仍在运行", "请等待完成或先点击「取消」停止后台处理。", tone="warn")
            return False
        return True

    def cleanup(self) -> None:
        self._sep_cancel.set()
        self._bv_cancel.set()
        super().cleanup()

    def _cancel_primary_separate(self) -> None:
        if not self._sep_running:
            return
        self._sep_cancel.set()
        self.btn_cancel_sep.setEnabled(False)
        self.sep_status.setText("正在取消分离，等待当前片段结束…")

    def _start_primary_separate(self) -> None:
        src, out_dir = self.f_main_src.path(), self.f_main_out.path()
        if not src or not out_dir:
            self.shell.toast("请选择音频与输出目录", "", tone="warn")
            return
        import_only = self.sw_import_inst.isChecked()
        backend = self.backend.currentData()
        self._sep_cancel = threading.Event()
        cancel_ev = self._sep_cancel
        self._sep_running = True
        self.btn_sep.setEnabled(False)
        self.btn_cancel_sep.setEnabled(True)
        self.btn_cancel_sep.setVisible(True)
        self.sep_prog.setVisible(True)
        self.sep_prog.setValue(2)
        self.sep_status.setVisible(True)
        self.sep_status.setText("正在准备音频…")

        def _work():
            try:
                if not import_only and not model_kit.ready(model_kit.MDX):
                    model_kit.install(
                        [model_kit.MDX],
                        lambda p, m: self._sep_progress.emit(min(20, p // 5), m),
                        cancelled=cancel_ev.is_set,
                    )
                    if cancel_ev.is_set():
                        raise InterruptedError("已取消音频分离")
                if import_only:
                    res_inst = sep_mod.import_instrumental(
                        src, out_dir, progress=lambda p, m: self._sep_progress.emit(p, m), cancelled=cancel_ev.is_set
                    )
                    inst = res_inst[0] if isinstance(res_inst, (tuple, list)) else res_inst
                    self._sep_done.emit({"import_only": True, "src": src, "out_dir": out_dir, "instrumental": str(inst)}, "")
                else:
                    inst, voc = sep_mod.separate(
                        src, out_dir, backend=backend,
                        progress=lambda p, m: self._sep_progress.emit(p, m),
                        cancelled=cancel_ev.is_set,
                    )
                    self._sep_done.emit({"import_only": False, "src": src, "out_dir": out_dir, "instrumental": str(inst), "vocals": str(voc)}, "")
            except InterruptedError as exc:
                self._sep_done.emit({"cancelled": True}, str(exc))
            except Exception as exc:
                self._sep_done.emit(None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def _on_sep_progress(self, pct: int, msg: str) -> None:
        self.sep_prog.setValue(max(0, min(100, pct)))
        self.sep_status.setText(msg)

    def _on_sep_done(self, res: Any, err: str) -> None:
        self._sep_running = False
        self.btn_sep.setEnabled(True)
        self.btn_cancel_sep.setVisible(False)
        self._refresh_model_status()
        if self._discard_old_job(self.btn_sep, self.sep_status):
            return
        if isinstance(res, dict) and res.get("cancelled"):
            self.sep_status.setText(err or "已取消音频分离。")
            self.shell.toast("已取消音频分离", "", tone="warn")
            return
        if err:
            self.sep_status.setText("分离失败：" + err)
            self.shell.toast("音频分离失败", "展开查看详细原因。", tone="error", detail=err)
            return
        if isinstance(res, dict):
            self.btn_open_sep_dir.setVisible(True)
            updates: dict[str, Any] = {"instrumental_audio": res["instrumental"]}
            self.f_inst_for_bv.set_path(res["instrumental"], emit=False)
            if not res["import_only"]:
                updates["source_audio"] = res["src"]
                updates["vocals_audio"] = res["vocals"]
                self.f_voc.set_path(res["vocals"], emit=False)
            self.ctx.update(**updates)
            self.sep_status.setText("分离完成，已同步至各步骤。")
            self.shell.toast("Off Vocal 分离完成", Path(res["out_dir"]).name, tone="ok")

    def _missing_models(self) -> list[str]:
        needed = [model_kit.MDX, model_kit.KARA_2]
        if self.sw_dereverb.isChecked():
            needed.append(model_kit.REVERB_HQ)
        return [m for m in needed if not model_kit.ready(m)]

    def _refresh_model_status(self) -> None:
        mdx = model_kit.ready(model_kit.MDX)
        kara = model_kit.ready(model_kit.KARA_2)
        self.inst_badge.set_tone("ok" if mdx else "warn", "Inst_HQ_3 就绪" if mdx else "首次运行将自动下载")
        self.kara_badge.set_tone("ok" if kara else "muted", "KARA_2 就绪" if kara else "可选")

    def _download_missing_models(self) -> None:
        missing = self._missing_models()
        if not missing:
            self.shell.toast("模型均已就绪", "", tone="ok")
            return
        self._bv_cancel = threading.Event()
        cancel_ev = self._bv_cancel
        self._bv_running = True
        self.btn_dl_models.setEnabled(False)
        self.btn_run_bv.setEnabled(False)
        self.btn_cancel_bv.setEnabled(True)
        self.btn_cancel_bv.setVisible(True)
        self.c_bv.set_expanded(True)
        self.bv_prog.setVisible(True)
        self.bv_prog.setValue(2)
        self.bv_status.setVisible(True)
        self.bv_status.setText(f"正在下载：{', '.join(missing)}…")

        def _work():
            try:
                model_kit.install(
                    missing,
                    lambda pct, msg: self._bv_progress.emit(pct, msg),
                    cancelled=cancel_ev.is_set,
                )
                self._bv_done.emit({"downloaded": missing}, "")
            except InterruptedError as exc:
                self._bv_done.emit({"cancelled": True}, str(exc))
            except Exception as exc:
                self._bv_done.emit(None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def _cancel_backing_vocals(self) -> None:
        if not self._bv_running:
            return
        self._bv_cancel.set()
        self.btn_cancel_bv.setEnabled(False)
        self.bv_status.setText("正在取消和声提取，等待当前片段结束…")

    def _start_backing_vocals(self) -> None:
        src = self.f_main_src.path() or self.ctx.source_audio
        if not src:
            self.shell.toast("请先在上方选择原唱音频", "", tone="warn")
            return
        out_dir = self.f_bv_out.path() or str(ws.default_save_dir("audio", self.ctx, source_path=src) / f"{Path(src).stem} - 独立和声")
        if self.sw_gate.isChecked() and not (self.f_lrc.path() or self.ctx.active_lyrics()):
            self.shell.toast("缺少时间轴 LRC", "已开启括号门控，请选择 LRC 文件。", tone="warn")
            return

        self._bv_cancel = threading.Event()
        cancel_ev = self._bv_cancel
        self._bv_running = True
        self.btn_run_bv.setEnabled(False)
        self.btn_dl_models.setEnabled(False)
        self.btn_cancel_bv.setEnabled(True)
        self.btn_cancel_bv.setVisible(True)
        self.bv_prog.setVisible(True)
        self.bv_prog.setValue(2)
        self.bv_status.setVisible(True)
        self.bv_status.setText("正在提取独立和声…")

        kwargs = dict(
            source=src,
            output_dir=out_dir,
            backend=self.backend.currentData(),
            existing_vocals=self.f_voc.path() or None,
            existing_instrumental=self.f_inst_for_bv.path() or self.ctx.instrumental_audio or None,
            official_inst=self.f_official.path() if self.sw_official.isChecked() and self.f_official.path() else None,
            mix_instrumental=self.sw_mix_inst.isChecked(),
            dereverb=self.sw_dereverb.isChecked(),
            lyrics_path=self.f_lrc.path() or self.ctx.active_lyrics() or None,
            bracket_gate=self.sw_gate.isChecked(),
            gate_attenuation_db=float(self.gate_db_slider.value()),
            backing_gain_db=self.gain_slider.value() / 10.0,
            export_au_sesx=self.sw_au.isChecked(),
            auto_download=True,
            cancelled=cancel_ev.is_set,
        )

        def _work():
            try:
                res = bv.extract_backing_vocals(progress=lambda p, m: self._bv_progress.emit(p, m), **kwargs)
                self._bv_done.emit(res, "")
            except InterruptedError as exc:
                self._bv_done.emit({"cancelled": True}, str(exc))
            except Exception as exc:
                self._bv_done.emit(None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def _on_bv_progress(self, pct: int, msg: str) -> None:
        self.bv_prog.setValue(max(0, min(100, pct)))
        self.bv_status.setText(msg)

    def _on_bv_done(self, res: Any, err: str) -> None:
        self._bv_running = False
        self.btn_run_bv.setEnabled(True)
        self.btn_dl_models.setEnabled(True)
        self.btn_cancel_bv.setVisible(False)
        self._refresh_model_status()
        if self._discard_old_job(self.btn_run_bv, self.bv_status):
            return
        if isinstance(res, dict) and res.get("cancelled"):
            self.bv_status.setText(err or "已取消和声提取。")
            self.shell.toast("已取消和声提取", "", tone="warn")
            return
        if err:
            self.bv_status.setText("提取失败：" + err)
            self.shell.toast("独立和声提取失败", "可展开详情查看原因。", tone="error", detail=err)
            return
        if isinstance(res, dict) and "downloaded" in res:
            self.ctx.environment(refresh=True)
            self.bv_status.setText("模型下载校验完成。")
            self.shell.toast("模型已就绪", ", ".join(res["downloaded"]), tone="ok")
            return
        if isinstance(res, dict) and res.get("ok"):
            ex = dict(self.ctx.exports)
            ex["backing_vocals"] = res["backing_vocals"]
            if res.get("lead_vocals"):
                ex["lead_vocals"] = res["lead_vocals"]
            if res.get("audition_sesx"):
                ex["backing_au_sesx"] = res["audition_sesx"]
            updates: dict[str, Any] = {
                "instrumental_audio": res["instrumental"],
                "exports": ex,
            }
            if res.get("chorus_instrumental"):
                updates["chorus_audio"] = res["chorus_instrumental"]
            self.ctx.update(**updates)
            gain = res.get("stem_gain_db", 0)
            if res.get("chorus_instrumental"):
                msg = "已输出纯伴奏、主唱、独立和声与一人卡拉OK留和声伴奏，并自动流转至后续步骤。"
            else:
                msg = "已输出纯伴奏、主唱与独立和声轨（未合成留和声伴奏），已同步至工程上下文。"
            self.bv_status.setText(msg + (f" 为避免削波，输出音轨统一调整 {gain:.2f} dB。" if gain < 0 else ""))
            self.shell.toast("独立和声提取完成", Path(res["output_dir"]).name, tone="ok")

    def _open_classic_uvr(self) -> None:
        py = ROOT / "runtime" / "pythonw.exe"
        exe = str(py) if py.is_file() else sys.executable
        code = (
            "import tkinter as tk; from pathlib import Path; import ui_theme, audio_dialog; "
            "ui_theme.enable_dpi_awareness(); r=tk.Tk(); r.withdraw(); ui_theme.apply_theme(r); "
            f"class P: root=r; path=None; folder=lambda self: Path({str(self.ctx.working_dir())!r}); "
            "w=audio_dialog.show(P()); w.wait_window(); r.destroy()"
        )
        subprocess.Popen([exe, "-X", "utf8", "-c", code], cwd=str(ROOT))

    def _run_align(self) -> None:
        ref, tgt = self.f_ref.path(), self.f_tgt.path()
        if not (ref and tgt):
            self.shell.toast("请选择两条音频", "", tone="warn")
            return
        self._align_running = True
        self.btn_align.setEnabled(False)
        self.align_lbl.setVisible(True)
        self.align_lbl.setText("正在计算偏移与响度…")

        def _work():
            try:
                al = audio_tools.align_audio_offset(ref, tgt)
                mr = audio_tools.measure_loudness(ref)
                mt = audio_tools.measure_loudness(tgt)
                gn = audio_tools.compute_loudness_match(mt["lufs"], mr["lufs"], mt["true_peak_dbtp"])
                self._align_done.emit({"ref_path": ref, "target_path": tgt, **al, "ref_lufs": mr["lufs"], "target_lufs": mt["lufs"], "target_peak_dbtp": mt["true_peak_dbtp"], **gn}, "")
            except Exception as exc:
                self._align_done.emit(None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def _on_align_done(self, data: Any, err: str) -> None:
        self._align_running = False
        self.btn_align.setEnabled(True)
        if self._discard_old_job(self.btn_align, self.align_lbl):
            return
        if err:
            self.align_lbl.setText("分析失败：" + err)
            self.shell.toast("波形对齐失败", err, tone="error")
            return
        self.ctx.update(audio_sync=data)
        self.align_lbl.setText(
            f"偏移 {data['offset_ms']:+.1f} ms（置信度 {data['confidence']:.2f}） · 建议增益 {data['applied_gain_db']:+.2f} dB"
        )
        self.shell.toast("波形对齐完成", f"偏移 {data['offset_ms']:+.1f} ms · 增益 {data['applied_gain_db']:+.2f} dB", tone="ok")

    def _export_align_au(self) -> None:
        ref, tgt = self.f_ref.path(), self.f_tgt.path()
        if not ref:
            self.shell.toast("请先选择参考音频", "", tone="warn")
            return
        save_to, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出 Audition 对齐工程", str(self.ctx.working_dir() / f"{self.ctx.song_title}_sync.sesx"), "Audition 工程 (*.sesx)")
        if not save_to:
            return
        proj = ir.new_empty_project(name=f"{self.ctx.song_title} 波形对齐")
        sync = self.ctx.audio_sync or {}
        r_info = audio_tools.probe_audio_info(ref)
        proj["tracks"]["audio"].append({"id": "A1", "name": Path(ref).stem, "role": "main", "path": ref, "original": ref, "offset_sec": 0.0, "source_in_sec": 0.0, "duration_sec": r_info["duration_sec"], "gain_db": 0.0, "mute": False, "solo": False, "lufs": sync.get("ref_lufs"), "true_peak_dbtp": None, "sync_confidence": 1.0})
        if tgt:
            t_info = audio_tools.probe_audio_info(tgt)
            proj["tracks"]["audio"].append({"id": "A2", "name": Path(tgt).stem, "role": "aux", "path": tgt, "original": tgt, "offset_sec": float(sync.get("offset_sec", 0.0)), "source_in_sec": 0.0, "duration_sec": t_info["duration_sec"], "gain_db": float(sync.get("applied_gain_db", 0.0)), "mute": False, "solo": False, "lufs": sync.get("target_lufs"), "true_peak_dbtp": sync.get("target_peak_dbtp"), "sync_confidence": sync.get("confidence")})
        out = interchange.export_audition_sesx(proj, save_to)
        ex = dict(self.ctx.exports)
        ex["audio_sync_sesx"] = str(out)
        self.ctx.update(exports=ex)
        self.shell.toast("已导出 Audition 工程", out.name, tone="ok")

    def _open_in_audition(self) -> None:
        target = self.ctx.exports.get("audio_sync_sesx") or self.ctx.exports.get("backing_au_sesx") or ""
        if not (target and Path(target).is_file()):
            self._export_align_au()
            target = self.ctx.exports.get("audio_sync_sesx") or ""
        res = nle_launcher.launch_tool("audition", target if (target and Path(target).is_file()) else None)
        if res.get("ok"):
            self.shell.toast("已调用本地 Adobe Audition", res.get("message", ""), tone="ok")
        else:
            self.shell.toast("无法打开 Audition", res.get("error", ""), tone="warn")

    def _sync_field(self, key: str, field: PathField, val: str, on_update: Callable[[str], None] | None = None) -> None:
        if not val:
            return
        prev = self._synced.get(key, "")
        cur = field.path()
        if not cur or cur == prev:
            if cur != val:
                field.set_path(val, emit=False)
                if on_update is not None:
                    on_update(val)
        self._synced[key] = val

    def refresh(self) -> None:
        self._refresh_model_status()
        default_be = ws.load_app_settings().get("audio_backend", "auto")
        choice = self.backend.findData((self.ctx.get_extra("audio_backend") or {}).get("name", default_be))
        if choice < 0 or not self.backend.model().item(choice).isEnabled():
            choice = 0
        with QtCore.QSignalBlocker(self.backend):
            self.backend.setCurrentIndex(choice)
        main_cand = self.ctx.instrumental_audio if self.sw_import_inst.isChecked() else self.ctx.source_audio
        self._sync_field("main_src", self.f_main_src, main_cand, self._auto_fill_main_out)
        self._sync_field("voc", self.f_voc, self.ctx.vocals_audio)
        self._sync_field("inst_bv", self.f_inst_for_bv, self.ctx.instrumental_audio)
        self._sync_field("lrc", self.f_lrc, self.ctx.active_lyrics())
        self._sync_field("ref", self.f_ref, self.ctx.source_audio)
        self._sync_field("tgt", self.f_tgt, self.ctx.instrumental_audio)


# =============================================================================
# Step 3: Modern Lyrics Editor + Width Proof + Multi-Source Name Proofing
# =============================================================================

class _DroppableLyricsEdit(QtWidgets.QPlainTextEdit):
    """QPlainTextEdit that forwards dropped local files to LyricsPage instead of pasting file:// URLs."""

    files_dropped = QtCore.Signal(list)

    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:
        if event.mimeData().hasUrls() and any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QtGui.QDragMoveEvent) -> None:
        if event.mimeData().hasUrls() and any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event: QtGui.QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
            if paths:
                event.acceptProposedAction()
                self.files_dropped.emit(paths)
                return
        super().dropEvent(event)


class LyricsPage(BasePage):
    step_id = "lyrics"
    _proof_done = QtCore.Signal(object, str)

    def __init__(self, context: ws.ProjectContext, shell: Any, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(context, shell, parent)
        self.path: Path | None = None
        self._path_mtime_ns: int = 0
        self._review_project = self.ctx.project_file
        self._last_ctx_audio: str = ""
        self.original: str = ""
        self.saved: str = ""
        self.source_text: str = ""
        self.n3_project: dict | None = None
        self._check_timer = QtCore.QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.setInterval(240)
        self._check_timer.timeout.connect(self._recheck_layout)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(10)

        # Header & Toolbar Glass Card (Scheme A: High-frequency proofing actions directly up front)
        top_card = GlassCard(parent=self)
        top_card.layout().setContentsMargins(14, 10, 14, 10)
        r1 = QtWidgets.QHBoxLayout()
        r1.setSpacing(8)
        b_open = PillButton("打开歌词…", variant="primary")
        b_open.clicked.connect(self.open_file_dialog)
        b_search = PillButton("在线搜词…", variant="soft")
        b_search.clicked.connect(self.open_lyrics_search)
        b_auto_ruby = PillButton("自动注音", variant="soft")
        b_auto_ruby.setToolTip("日语生成汉字平假名 @Ruby；韩语汉谚混写自动在汉字上方生成谚文 @Ruby")
        b_auto_ruby.clicked.connect(lambda: self._annotate("kana"))
        self.lang_combo = QtWidgets.QComboBox(top_card)
        self.lang_combo.setMinimumWidth(98)
        self.lang_combo.setToolTip("歌词语种：自动识别或手动指定（支持日语假名、韩语汉谚混写上方谚文与罗马字、中/英语）")
        for code, lbl in (("auto", "语种：自动"), ("ja", "日语"), ("ko", "韩语 (汉谚)"), ("zh", "中文"), ("en", "英语")):
            self.lang_combo.addItem(lbl, code)
        saved_lang = self.ctx.get_extra("lyrics_lang") or ws.load_app_settings().get("default_lyrics_lang", "auto")
        li = self.lang_combo.findData(saved_lang)
        if li >= 0:
            self.lang_combo.setCurrentIndex(li)
        self.lang_combo.currentIndexChanged.connect(self._on_lang_changed)
        self.btn_audio_proof = PillButton("听音校对", variant="soft")
        self.btn_audio_proof.setToolTip("本地日语 CTC 听音识别，自动定位存疑读音到右侧「注音」画布")
        self.btn_audio_proof.clicked.connect(self.open_audio_proofing)
        self.btn_name_proof = PillButton("联网查人名", variant="soft")
        self.btn_name_proof.setToolTip("依次查询维基、Bangumi、萌娘百科与百度百科，结果标入右侧「注音」画布")
        self.btn_name_proof.clicked.connect(self.open_name_proofing)
        b_save = PillButton("另存编辑稿", variant="default")
        b_save.clicked.connect(lambda: self.save_file(pure=False))
        self.btn_more = PillButton("更多 ▾", variant="default")
        self.btn_more.clicked.connect(self._show_tools_menu)
        for b in (b_open, b_search, self.lang_combo, b_auto_ruby, self.btn_audio_proof, self.btn_name_proof, b_save, self.btn_more):
            r1.addWidget(b)
        r1.addStretch(1)
        self.over_badge = StatusBadge("等待歌词", "muted")
        r1.addWidget(self.over_badge)
        top_card.body.addLayout(r1)

        path_row = QtWidgets.QHBoxLayout()
        path_row.setSpacing(6)
        self.path_lbl = QtWidgets.QLabel("未打开歌词")
        self.path_lbl.setProperty("role", "subtitle")
        self.path_lbl.setWordWrap(True)
        path_row.addWidget(self.path_lbl, 0)
        path_row.addWidget(InfoHint("支持拖入 LRC / TXT / SRT / VTT / ASS / SSA，或点击「在线搜词」。右侧「注音」页可直接点词改音、随听校对。", parent=top_card), 0)
        path_row.addStretch(1)
        self.btn_experiments = PillButton("实验性功能 ▾", variant="soft", parent=top_card)
        self.btn_experiments.clicked.connect(self._show_experiments)
        self._build_experiments()
        path_row.addWidget(self.btn_experiments)
        top_card.body.addLayout(path_row)
        lay.addWidget(top_card)

        # Center Split: Editor (left) + Unified Interactive Ruby Proofreading & Width Proof (right)
        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, self)
        lay.addWidget(split, 1)

        left_card = GlassCard("编辑稿", hint="支持拖入歌词/字幕/音频；Ctrl+Z 撤回，Ctrl+Shift+Z 重做")
        self.edit = _DroppableLyricsEdit()
        self.edit.setFont(QtGui.QFont("BIZ UDPGothic", 11))
        self.edit.textChanged.connect(self._check_timer.start)
        self.edit.files_dropped.connect(self._on_editor_files_dropped)
        left_card.body.addWidget(self.edit, 1)
        split.addWidget(left_card)

        self.right_tabs = QtWidgets.QTabWidget(split)

        ruby_tab = QtWidgets.QWidget()
        dt_lay = QtWidgets.QVBoxLayout(ruby_tab)
        dt_lay.setContentsMargins(10, 10, 10, 10)
        self.dual_preview = RubyProofreadingWidget(ruby_tab)
        self.dual_preview.line_clicked.connect(self._jump_to_line_num)
        self.dual_preview.text_edited.connect(self._on_ruby_edited)
        self.dual_preview.mixed_choice.connect(self._apply_mixed_choice)
        self.dual_preview.dict_saved.connect(
            lambda w, k: self.shell.toast("已存入个人注音词典", f"{w}={k}，跨歌曲通用。", tone="ok")
        )
        self.dual_preview.audio_picked.connect(self._on_audio_picked)
        self.sw_dual = self.dual_preview.sw_dual_ruby
        self._sync_language_controls()
        dt_lay.addWidget(self.dual_preview, 1)
        self.right_tabs.addTab(ruby_tab, "注音")

        width_tab = QtWidgets.QWidget()
        wt_lay = QtWidgets.QVBoxLayout(width_tab)
        wt_lay.setContentsMargins(10, 10, 10, 10)
        wt_lay.setSpacing(6)
        self.table = QtWidgets.QTreeWidget(width_tab)
        self.table.setHeaderLabels(["行", "估宽 px", "正文"])
        self.table.setRootIsDecorated(False)
        self.table.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.table.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.table.header().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.itemDoubleClicked.connect(self._jump_to_row)
        wt_lay.addWidget(self.table, 1)
        m_row = QtWidgets.QHBoxLayout()
        m_row.setSpacing(6)
        self.metrics_lbl = QtWidgets.QLabel("1920×1080 估算")
        self.metrics_lbl.setProperty("role", "muted")
        m_row.addWidget(self.metrics_lbl, 0)
        m_row.addWidget(InfoHint("可在步骤 5 关联 .n3proj 工程以按实际模板字体和分辨率检查超宽。", parent=width_tab), 0)
        m_row.addStretch(1)
        wt_lay.addLayout(m_row)
        self.right_tabs.addTab(width_tab, "宽检查")

        split.addWidget(self.right_tabs)
        split.setStretchFactor(0, 4)
        split.setStretchFactor(1, 6)

        self._proof_done.connect(self._on_proof_done)
        self.ctx.subscribe("context.changed", self._on_context_changed)
        self.ctx.subscribe("lyrics.script_saved", self._on_script_saved)
        self._setup_shortcuts()
        self.dual_preview.reading_edit.installEventFilter(self)
        self._sync_audio_from_context()
        init_lrc = self.ctx.active_lyrics()
        if init_lrc and Path(init_lrc).is_file():
            QtCore.QTimer.singleShot(80, self, self._sync_lyrics_from_context)

    def _setup_shortcuts(self) -> None:
        self._shortcuts: list[QtGui.QShortcut] = []

        def _bind(seq: str, fn: Callable[[], None]) -> None:
            sc = QtGui.QShortcut(QtGui.QKeySequence(seq), self)
            sc.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(fn)
            self._shortcuts.append(sc)

        _bind("Ctrl+Z", self.undo_edit)
        _bind("Ctrl+Shift+Z", self.redo_edit)
        _bind("Ctrl+Y", self.redo_edit)

    def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:
        if watched is self.dual_preview.reading_edit and event.type() == QtCore.QEvent.Type.KeyPress:
            ke = event  # type: ignore[assignment]
            mods = ke.modifiers()
            key = ke.key()
            is_ctrl = bool(mods & QtCore.Qt.KeyboardModifier.ControlModifier) and not bool(mods & QtCore.Qt.KeyboardModifier.AltModifier)
            is_shift = bool(mods & QtCore.Qt.KeyboardModifier.ShiftModifier)
            if is_ctrl and key == QtCore.Qt.Key.Key_Z and not is_shift:
                if not self.dual_preview.reading_edit.isUndoAvailable():
                    self.undo_edit()
                    return True
            elif (is_ctrl and key == QtCore.Qt.Key.Key_Z and is_shift) or (is_ctrl and key == QtCore.Qt.Key.Key_Y and not is_shift):
                if not self.dual_preview.reading_edit.isRedoAvailable():
                    self.redo_edit()
                    return True
        return super().eventFilter(watched, event)

    def _replace_editor_text_undoable(self, new_text: str, *, silent_signal: bool = False) -> bool:
        """Replace editor text as a single atomic QTextDocument edit so Ctrl+Z / Ctrl+Shift+Z undo ruby & tool actions."""
        if new_text == self.edit.toPlainText():
            return False
        scroll_val = self.edit.verticalScrollBar().value()
        orig_pos = self.edit.textCursor().position()
        if silent_signal:
            self.edit.blockSignals(True)
        try:
            cur = self.edit.textCursor()
            cur.beginEditBlock()
            cur.select(QtGui.QTextCursor.SelectionType.Document)
            cur.insertText(new_text)
            cur.endEditBlock()
            cur.setPosition(min(orig_pos, len(new_text)))
            self.edit.setTextCursor(cur)
        finally:
            if silent_signal:
                self.edit.blockSignals(False)
        self.edit.verticalScrollBar().setValue(scroll_val)
        return True

    def undo_edit(self) -> bool:
        """Undo last lyrics or ruby edit across left editor and right proofreading canvas."""
        if self.dual_preview.reading_edit.hasFocus() and self.dual_preview.reading_edit.isUndoAvailable():
            self.dual_preview.reading_edit.undo()
            return True
        if not self.edit.document().isUndoAvailable():
            return False
        self.edit.blockSignals(True)
        try:
            self.edit.undo()
        finally:
            self.edit.blockSignals(False)
        self._recheck_layout()
        return True

    def redo_edit(self) -> bool:
        """Redo last undone lyrics or ruby edit across left editor and right proofreading canvas."""
        if self.dual_preview.reading_edit.hasFocus() and self.dual_preview.reading_edit.isRedoAvailable():
            self.dual_preview.reading_edit.redo()
            return True
        if not self.edit.document().isRedoAvailable():
            return False
        self.edit.blockSignals(True)
        try:
            self.edit.redo()
        finally:
            self.edit.blockSignals(False)
        self._recheck_layout()
        return True

    def _on_context_changed(self, _payload: Any = None) -> None:
        if isinstance(_payload, dict) and _payload.get("all"):
            self.dual_preview.reset_mixed_review()
            self._review_project = None
            self._path_mtime_ns = -1
            self.dual_preview.set_text(self.edit.toPlainText(), force=True)
        QtCore.QTimer.singleShot(0, self, self.refresh)

    def _on_script_saved(self, payload) -> None:
        # Step ④ committed this particular override. Follow the newly timed copy only
        # if it accounts for the entire unsaved change; keep manual lyric/ruby edits.
        source, target, mode = payload
        if self.path == source and self.edit.toPlainText() == main_kana.set_mode(self.saved, mode):
            self.open_file(target, sync_ctx=False, silent=True)

    def _on_audio_picked(self, audio_path: str) -> None:
        if audio_path and Path(audio_path).is_file():
            self.ctx.bind_audio(audio_path)
            self._last_ctx_audio = str(Path(audio_path).resolve())

    def _on_editor_files_dropped(self, raw_paths: list[str]) -> None:
        other: list[str] = []
        for raw in raw_paths:
            p = Path(raw).resolve()
            suf = p.suffix.lower()
            if p.is_file() and suf in lyric_files.EXTENSIONS:
                self.open_file(p)
            elif p.is_file() and suf in ws.AUDIO_EXTS:
                self.ctx.bind_audio(p)
                self._last_ctx_audio = str(p)
                self.dual_preview.set_audio_source(str(p), alt_path=self.dual_preview.audio_path if self.dual_preview.audio_path != str(p) else "")
                self.shell.toast("已绑定校对音频", f"{p.name}（已同步至各步骤）", tone="ok")
            else:
                other.append(str(p))
        if other and self.shell is not None and hasattr(self.shell, "import_paths"):
            has_audio = any(Path(p).suffix.lower() in ws.AUDIO_EXTS for p in raw_paths)
            self.shell.import_paths(other, preserve_step=True, extract_audio=not has_audio)

    def on_video_audio_changed(self, path: str) -> None:
        self._last_ctx_audio = path
        self.dual_preview.set_audio_source(path)

    def _sync_audio_from_context(self) -> None:
        voc = self.ctx.vocals_audio if (self.ctx.vocals_audio and Path(self.ctx.vocals_audio).is_file()) else ""
        src = self.ctx.source_audio if (self.ctx.source_audio and Path(self.ctx.source_audio).is_file()) else ""
        cho = self.ctx.chorus_audio if (self.ctx.chorus_audio and Path(self.ctx.chorus_audio).is_file()) else ""
        ins = self.ctx.instrumental_audio if (self.ctx.instrumental_audio and Path(self.ctx.instrumental_audio).is_file()) else ""
        prim = voc or src or cho or ins or self.ctx.primary_audio()
        alt = next((x for x in (src, voc, cho, ins) if x and x != prim), "")
        cur = self.dual_preview.audio_path
        if prim and (not cur or cur == self._last_ctx_audio):
            self.dual_preview.set_audio_source(prim, alt_path=alt)
            self._last_ctx_audio = prim
        elif prim and cur in (voc, src, cho, ins):
            other = next((x for x in (src, voc, cho, ins) if x and x != cur), "")
            self.dual_preview.set_audio_source(cur, alt_path=other)
            self._last_ctx_audio = prim

    def _sync_lyrics_from_context(self) -> None:
        cand = self.ctx.active_lyrics()
        if not cand or not Path(cand).is_file():
            return
        cand_p = Path(cand).resolve()
        try:
            mtime = cand_p.stat().st_mtime_ns
        except OSError:
            return
        same_path = self.path is not None and self.path.resolve() == cand_p
        if same_path and mtime == self._path_mtime_ns:
            return
        # Never overwrite unsaved manual edits in the text box
        has_unsaved = bool(self.edit.toPlainText().strip()) and (self.edit.toPlainText() != self.saved)
        if has_unsaved:
            return
        self.open_file(cand_p, sync_ctx=False, silent=True)

    def current_lang(self) -> str:
        return str(self.lang_combo.currentData() or "auto")

    def _build_experiments(self) -> None:
        menu = self.experiments = QtWidgets.QMenu(self.btn_experiments)
        menu.setToolTipsVisible(True)
        self.loanword_action = menu.addAction("标注外来词", self._annotate_loanwords)
        self.loanword_action.setToolTip("添加词典收录的日、韩外来词原词上标，保留已有注音。可 Ctrl+Z 撤销。")
        self.mix_action = menu.addAction("汉谚混写", self._convert_mixed)
        self.mix_action.setToolTip("转换确认的韩语汉字词，待核对项显示在右侧。可 Ctrl+Z 撤销。")
        self.script_separator = menu.addSeparator()
        self.script_actions = {}
        for mode, hint in (
            ("", "恢复原文显示，不撤销其他编辑。"),
            (main_kana.KATA, "只替换主歌词的平假名，保留原稿、读音和时间轴。"),
            (main_kana.MANYO, "按字表改写；ん、っ、拗音等用片假名。不是古日语复原。"),
            (main_kana.HENTAI, "用 Unicode 变体假名显示，默认「あ」取安字母。保留现代浊音和小假名。"),
        ):
            action = menu.addAction(main_kana.NAMES.get(mode, "原文"))
            action.setToolTip(hint)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, key=mode: self._choose_script(key))
            self.script_actions[mode] = action
        self.letters_menu = menu.addMenu("变体假名「あ」字母")
        self.letter_actions = {}
        for mode, letter in main_kana.HENTAI_LABELS.items():
            action = self.letters_menu.addAction(letter)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, key=mode: self._choose_script(key))
            self.letter_actions[mode] = action
        self.occurrence_action = menu.addAction("逐字选择变体假名…", self._choose_occurrence)
        self.script_export = menu.addAction("导出改写后主歌词…", self._export_main_script)
        self.script_export.setToolTip("另存已替换字形的正文和原时间轴，不带注音，不改变当前编辑稿。")

    def _show_experiments(self) -> None:
        from qt_ui.theme import THEME
        t = THEME.tokens
        self.experiments.setStyleSheet(
            f"QMenu {{ background: {t.glass_popup}; color: {t.ink_primary}; border: 1px solid {t.border_glass}; padding: 5px; }}"
            "QMenu::item { padding: 7px 26px; border-radius: 5px; }"
            f"QMenu::item:selected {{ background: {t.surface_hover}; }}"
            f"QMenu::separator {{ height: 1px; background: {t.border_subtle}; margin: 4px 8px; }}"
        )
        self._sync_main_script(main_kana.mode_of(self.edit.toPlainText()))
        button = self.btn_experiments
        self.experiments.popup(button.mapToGlobal(QtCore.QPoint(0, button.height() + 3)))

    def _sync_language_controls(self) -> None:
        code = self.current_lang()
        self.btn_experiments.setVisible(code in ("auto", "ja", "ko"))
        self.loanword_action.setVisible(code in ("auto", "ja", "ko"))
        self.mix_action.setVisible(code == "ko")
        self.btn_audio_proof.setVisible(code == "ja")
        self.btn_name_proof.setVisible(code == "ja")
        self._sync_main_script(main_kana.mode_of(self.edit.toPlainText()))
        self.dual_preview.set_language(code)

    def _sync_main_script(self, active: str) -> None:
        japanese = self.current_lang() == "ja"
        selected = main_kana.HENTAI if active in main_kana.HENTAI_A else active
        self.script_separator.setVisible(japanese)
        for key, action in self.script_actions.items():
            action.setVisible(japanese)
            action.setChecked(key == selected)
        letters = japanese and active in main_kana.HENTAI_A
        self.letters_menu.menuAction().setVisible(letters)
        self.occurrence_action.setVisible(letters)
        for key, action in self.letter_actions.items():
            action.setVisible(letters)
            action.setChecked(key == active)
        self.script_export.setVisible(japanese and bool(active))

    def _choose_occurrence(self) -> None:
        text = self.edit.toPlainText()
        mode = main_kana.mode_of(text)
        if self.current_lang() != "ja" or mode not in main_kana.HENTAI_A:
            return
        rows = text.splitlines()
        eligible = [(i, line) for i, line in enumerate(rows)
                    if main_kana.project(line, mode).count]
        if not eligible:
            return
        labels = [f"{i + 1} · {lyrics_mod.plain(line)[:58]}" for i, line in eligible]
        line_label, ok = QtWidgets.QInputDialog.getItem(self, "逐字选形", "歌词行", labels, 0, False)
        if not ok:
            return
        row, raw = eligible[labels.index(line_label)]
        plain = lyrics_mod.plain(raw)
        offsets = [(i, opts) for i in range(len(plain)) if
                   (opts := main_kana.variant_options(raw, mode, i))]
        if not offsets:
            return
        chosen = main_kana.document_choices(text).get(row, {})
        labels = [f"{i + 1} · {plain[i]} ({plain[max(0, i-4):i+5]})" for i, _ in offsets]
        word, ok = QtWidgets.QInputDialog.getItem(self, "逐字选形", "字位（从 1 开始）", labels, 0, False)
        if not ok:
            return
        off, glyphs = offsets[labels.index(word)]
        from kana_variants import glyph_label
        dialog = QtWidgets.QInputDialog(self)
        dialog.setWindowTitle("选择变体假名字形")
        dialog.setLabelText(f"第 {row + 1} 行，第 {off + 1} 字 · {plain[off]}")
        options = ["恢复默认"] + [f"{g}   {glyph_label(g) or ('U+' + format(ord(g), 'X'))}" for g in glyphs]
        dialog.setComboBoxItems(options)
        current = chosen.get(off, ("", ""))[1]
        dialog.setTextValue(options[1 + glyphs.index(current)] if current in glyphs else options[0])
        for combo in dialog.findChildren(QtWidgets.QComboBox):
            combo.setFont(hentaigana_font.qt_fallback(combo.font()))
        if not dialog.exec():
            return
        selection = options.index(dialog.textValue())
        updated = main_kana.choose_variant(text, row, off, glyphs[selection-1] if selection else "")
        self._replace_editor_text_undoable(updated, silent_signal=True)
        self._recheck_layout()

    def _choose_script(self, mode: str) -> None:
        if self.current_lang() == "ja" and main_kana.mode_of(self.edit.toPlainText()) != mode:
            self._set_main_script(mode)
        # Reconcile check marks after a no-op or failed validation too.
        self._sync_main_script(main_kana.mode_of(self.edit.toPlainText()))

    def _publish_preview_script(self, script: str) -> None:
        if self.path:
            override = script if script != main_kana.mode_of(self.saved) else None
            self.ctx.set_preview_script(self.path, self._path_mtime_ns, override)

    def _set_main_script(self, script: str) -> None:
        source = self.edit.toPlainText()
        if script:
            if script in main_kana.HENTAI_A and not hentaigana_font.qt_family():
                self.shell.toast("变体假名字库不可用", "请恢复随工程提供的 NINJAL 字库。", tone="warn")
                return
            rows = [main_kana.project(row, script) for row in source.splitlines()]
            count = sum(row.count for row in rows)
            if not count:
                self.shell.toast("没有可转换的平假名", "只处理主歌词，不改注音、署名或文件标签。", tone="info")
                return
            fallback = sum(row.fallback for row in rows)
            detail = f"已替换 {count} 个平假名"
            if script in main_kana.HENTAI_A:
                letter = main_kana.HENTAI_LABELS[script]
                detail += f"；「あ」选用 {letter}"
                if fallback:
                    detail += f"，保留 {fallback} 个现代假名"
            elif fallback:
                detail += f"，其中 {fallback} 个用片假名保留现代音"
            title = f"主歌词 · {main_kana.NAMES[script]}"
        else:
            title, detail = "已恢复原文", "其余编辑已保留"
        self.right_tabs.setCurrentIndex(0)
        self._replace_editor_text_undoable(main_kana.set_mode(source, script), silent_signal=True)
        self._recheck_layout()
        self.shell.toast(title, detail + "。左侧保留底稿，右侧预览字幕。", tone="ok")

    def _on_lang_changed(self, _idx: int = 0) -> None:
        code = self.current_lang()
        if self.ctx.get_extra("lyrics_lang", "auto") != code:
            self.ctx.set_extra("lyrics_lang", code)
        self._sync_language_controls()

    def refresh(self) -> None:
        saved_lang = self.ctx.get_extra("lyrics_lang") or ws.load_app_settings().get("default_lyrics_lang", "auto")
        if saved_lang != self.current_lang():
            li = self.lang_combo.findData(saved_lang)
            if li >= 0:
                with QtCore.QSignalBlocker(self.lang_combo):
                    self.lang_combo.setCurrentIndex(li)
        self._sync_language_controls()
        self._sync_audio_from_context()
        self._sync_lyrics_from_context()

    def on_leave(self) -> bool:
        self._publish_preview_script(main_kana.mode_of(self.edit.toPlainText()))
        self.dual_preview.stop_play()
        return True

    def cleanup(self) -> None:
        self.ctx.unsubscribe("context.changed", self._on_context_changed)
        self.ctx.unsubscribe("lyrics.script_saved", self._on_script_saved)
        self.dual_preview.cleanup()

    def _on_ruby_edited(self, new_text: str, msg: str) -> None:
        if self._replace_editor_text_undoable(new_text, silent_signal=True):
            self._recheck_layout()
        if msg:
            self.shell.toast("注音已更新", msg, tone="ok")

    def open_audio_proofing(self) -> None:
        text = self.edit.toPlainText()
        if not text.strip():
            self.shell.toast("请先输入或打开歌词", "", tone="warn")
            return
        init_aud = self.dual_preview.audio_path or self.ctx.vocals_audio or self.ctx.primary_audio()
        dlg = AudioProofDialog(
            text,
            initial_audio=init_aud,
            working_dir=str(self.ctx.working_dir()),
            parent=self,
        )
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.right_tabs.setCurrentIndex(0)
            if dlg.audio_source and Path(dlg.audio_source).is_file():
                self.ctx.bind_audio(dlg.audio_source)
                self._last_ctx_audio = str(Path(dlg.audio_source).resolve())
            pending_n = self.dual_preview.merge_findings(
                dlg.findings,
                "听音",
                audio_source=dlg.audio_source,
                audio_times=dlg.audio_times,
            )
            self.shell.toast(
                "听音校对完成",
                f"对齐 {len(dlg.audio_times)} 处，待核对 {pending_n} 处，可直接在右侧试听改音。",
                tone="ok" if pending_n == 0 else "info",
            )

    def open_name_proofing(self) -> None:
        text = self.edit.toPlainText()
        if not text.strip():
            self.shell.toast("请先输入或打开歌词", "", tone="warn")
            return
        dlg = NameProofDialog(text, parent=self)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.right_tabs.setCurrentIndex(0)
            if dlg.audio_source and Path(dlg.audio_source).is_file():
                self.ctx.bind_audio(dlg.audio_source)
                self._last_ctx_audio = str(Path(dlg.audio_source).resolve())
            pending_n = self.dual_preview.merge_findings(dlg.findings, "人名")
            self.shell.toast(
                "多源人名核对完成",
                f"共返回 {len(dlg.findings)} 条证据，当前待核对 {pending_n} 处。",
                tone="ok",
            )

    def open_personal_dictionary(self) -> None:
        dlg = PersonalDictDialog(parent=self)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.shell.toast("个人注音词典已保存", f"共 {len(dlg.dictionary)} 条规则，点击「自动注音」立即应用。", tone="ok")

    def relink_reference_ruby(self) -> None:
        text = self.edit.toPlainText()
        if not text.strip():
            self.shell.toast("请先打开歌词", "", tone="warn")
            return
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "载入打轴前注音参考文件", str(self.ctx.working_dir()), "歌词参考 (*.reference.json)"
        )
        if not path:
            return
        try:
            updated = ruby_positions.relink(text, path)
        except Exception as exc:
            self.shell.toast("无法载入参考注音", str(exc), tone="error")
            return
        self._replace_editor_text_undoable(updated)
        self.shell.toast("已载入打轴前注音", Path(path).name, tone="ok")

    def _show_tools_menu(self) -> None:
        menu = FrostedMenu(self)
        menu.add_header("歌词工具")
        menu.add_action("撤回", self.undo_edit, shortcut="Ctrl+Z", enabled=self.edit.document().isUndoAvailable())
        menu.add_action("重做", self.redo_edit, shortcut="Ctrl+Shift+Z", enabled=self.edit.document().isRedoAvailable())
        menu.add_separator()
        from qt_ui import workflow_tools
        menu.add_action("自动换行", self.auto_wrap, "按安全宽度避开词组与禁则断行")
        menu.add_action("导出纯文本 (.txt)", lambda: self.save_file(pure=True), "剔除时间轴与 @Ruby，供重新打轴")
        menu.add_action("生成罗马音注音", lambda: self._annotate("romaji"), "按当前语种生成罗马音 @Ruby")
        menu.add_separator()
        menu.add_action("个人注音词典…", self.open_personal_dictionary, "跨歌曲通用「汉字=读音」规则，支持导入/导出 JSON")
        menu.add_action("用个人词典校对当前歌词", lambda: workflow_tools.lexicon_from_personal(self), "用个人词典检查并勾选回写当前歌词")
        menu.add_action("词典校对 (JSON)…", lambda: workflow_tools.lexicon(self), "用语境 JSON 词典检查并勾选回写当前歌词")
        menu.add_action("载入打轴前注音…", self.relink_reference_ruby, "从 .reference.json 恢复打轴前注音")
        menu.add_separator()
        menu.add_action("导出双注音 ASS…", self._export_dual_ass, "上方读音 + 下方罗马音，带轴歌词按标记扫色")
        menu.add_action("导出双注音文本…", self._export_dual_txt, "三层对照文本，适合人工核对读音")
        menu.add_separator()
        menu.add_action("去除时间轴", self._strip_clock, "保留分段注音位置")
        menu.add_action("过滤多余注音", self._filter_ruby, "仅保留汉字注音")
        menu.add_separator()
        menu.add_action("经典歌词窗口 (Tk)…", self._open_full_legacy_lyrics, "旧版兼容备用")
        menu.popup_under(self.btn_more)

    def _on_dual_toggle(self, enabled: bool) -> None:
        if enabled:
            self.right_tabs.setCurrentIndex(0)
            self.dual_preview.set_text(self.edit.toPlainText(), force=True)
        else:
            self.right_tabs.setCurrentIndex(1)

    def open_lyrics_search(self) -> None:
        init_q = self.ctx.song_title if (self.ctx.song_title and self.ctx.song_title != "未命名工程") else ""
        dlg = LyricsSearchDialog(initial_query=init_q, parent=self)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted and dlg.selected_lyrics:
            self.original = self.edit.toPlainText() or dlg.selected_lyrics
            self.dual_preview.reset_mixed_review()
            self._replace_editor_text_undoable(dlg.selected_lyrics)
            self.path_lbl.setText(f"来自 LRCLIB · {dlg.selected_title}（未保存）")
            self._recheck_layout()
            self.shell.toast("已载入在线歌词", f"{dlg.selected_title}（记得另存到本地工程）", tone="ok")

    def _export_main_script(self) -> None:
        draft = self.edit.toPlainText()
        mode = main_kana.mode_of(draft)
        if not mode:
            return
        suffix = ".lrc" if lyrics_mod.TAG.search(draft) else ".txt"
        name = (self.path.stem if self.path else "歌词") + " - " + main_kana.NAMES[mode] + suffix
        folder = self.path.parent if self.path else ws.default_save_dir("lyrics", self.ctx)
        target, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "导出改写后主歌词（不含注音）", str(folder / name), "歌词 (*.lrc *.txt)")
        if not target:
            return
        try:
            saved = lyrics_mod.save_copy(target, main_kana.export_main(draft))
        except (OSError, ValueError) as exc:
            self.shell.toast("导出失败", str(exc), tone="error")
            return
        self.shell.toast("已另存主歌词", f"{saved.name} · 不含注音，继续打轴请用编辑稿。", tone="ok")

    def _export_dual_ass(self) -> None:
        text = self.edit.toPlainText()
        if not text.strip():
            self.shell.toast("请先输入或打开歌词", "", tone="warn")
            return
        name = (self.path.stem if self.path else self.ctx.song_title) + " - 双注音.ass"
        target, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出双注音 ASS 字幕", str(ws.default_save_dir("export", self.ctx) / name), "ASS 字幕 (*.ass)")
        if not target:
            return
        try:
            Path(target).write_text(dr.export_dual_ass(text, title=self.ctx.song_title), encoding="utf-8-sig")
        except (OSError, ValueError) as e:
            self.shell.toast("双注音导出失败", str(e), tone="error")
            return
        self.shell.toast("已导出双注音 ASS", Path(target).name, tone="ok")

    def _export_dual_txt(self) -> None:
        text = self.edit.toPlainText()
        if not text.strip():
            self.shell.toast("请先输入或打开歌词", "", tone="warn")
            return
        name = (self.path.stem if self.path else self.ctx.song_title) + " - 双注音对照.txt"
        target, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出双注音三层对照文本", str(ws.default_save_dir("export", self.ctx) / name), "文本 (*.txt)")
        if not target:
            return
        Path(target).write_text(dr.export_dual_text(text), encoding="utf-8")
        self.shell.toast("已导出双注音对照文本", Path(target).name, tone="ok")

    def _open_full_legacy_lyrics(self) -> None:
        if self.path and self.path.is_file():
            _launch_helper_script("legacy_lyrics", str(self.path))
        else:
            _launch_helper_script("legacy_lyrics")
        self.shell.toast("已打开高级注音与听音校对窗口", "保存后可在本页重新打开同步。", tone="info")

    def open_file_dialog(self) -> None:
        init = str(ws.default_save_dir("lyrics", self.ctx))
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "打开歌词或字幕", init, "歌词和字幕 (*.lrc *.txt *.srt *.vtt *.ass *.ssa);;所有文件 (*.*)")
        if path:
            self.open_file(path)

    def open_file(self, path: str | Path, *, sync_ctx: bool = True, silent: bool = False) -> None:
        p = Path(path).resolve(strict=True)
        raw, enc = lyrics_mod.read_text(p)
        text = ruby_positions.with_reference(p, lyric_files.normalize(raw, p.suffix))
        self.path = p
        try:
            self._path_mtime_ns = p.stat().st_mtime_ns
        except OSError:
            self._path_mtime_ns = 0
        self.source_text = raw
        self.original = self.saved = text
        self._review_project = self.ctx.project_file
        self.dual_preview.reset_mixed_review()
        if hentaigana_font.contains(text):
            self.edit.setFont(hentaigana_font.qt_fallback(self.edit.font()))
        self.edit.setPlainText(text)
        self.path_lbl.setText(f"{p.name}  （{enc}）\n{p.parent}")
        if sync_ctx:
            self.ctx.bind_lyrics(p)
        try:
            lyric_files.save_preferences(lyrics_folder=str(p.parent))
        except OSError:
            pass
        self._recheck_layout()
        saved_review = self._saved_mixed_review()
        if saved_review is not None and self.current_lang() == "ko":
            self.dual_preview.start_mixed_review(text, saved_review)
        if not silent:
            self.shell.toast("已载入歌词", f"{p.name}（已自动同步至各步骤）", tone="ok")

    def save_file(self, pure: bool = False) -> Path | None:
        text = self.edit.toPlainText()
        if not text.strip():
            self.shell.toast("内容为空", "请先打开或粘贴歌词。", tone="warn")
            return None
        if pure:
            text = lyrics_mod.pure_text(text)
        suffix = ".txt" if pure else ".lrc"
        default_name = (self.path.stem if self.path else "歌词") + (" - 打轴正文" if pure else " - 编辑稿") + suffix
        save_dir = self.path.parent if self.path and not ws.load_app_settings().get("default_lyrics_dir") else ws.default_save_dir("lyrics", self.ctx)
        target, _ = QtWidgets.QFileDialog.getSaveFileName(self, "另存歌词", str(save_dir / default_name), "歌词 (*.lrc *.txt)")
        if not target:
            return None
        saved = lyrics_mod.save_copy(target, text, self.original or self.edit.toPlainText(), self.source_text or None, self.edit.toPlainText())
        if not pure:
            self.path = saved.resolve()
            try:
                self._path_mtime_ns = self.path.stat().st_mtime_ns
            except OSError:
                self._path_mtime_ns = 0
            self.saved = text
            self.path_lbl.setText(f"{self.path.name}  （utf-8）\n{self.path.parent}")
            self.ctx.bind_lyrics(self.path, clear_stale_timed=False)
            self._review_project = self.ctx.project_file
            self._save_mixed_review()
            self._publish_preview_script(main_kana.mode_of(text))
        self.shell.toast("保存成功", f"{saved.name}（已同步至各步骤并附带 .reference.json）", tone="ok")
        return saved

    def _current_layout(self) -> Layout:
        proj = None
        if self.ctx.nicokara_project and Path(self.ctx.nicokara_project).is_file():
            try:
                proj = load_project(Path(self.ctx.nicokara_project))
            except Exception:
                proj = None
        if proj is not None:
            st, ly = primary(proj)
            w = int(proj["SourceInfo"].get("BackgroundWidth") or 1920)
            h = int(proj["SourceInfo"].get("BackgroundHeight") or 1080)
            return Layout(proj, st, ly, w, h, None, None, 0.05)
        return Layout(None, 0, 0, 1920, 1080, None, None, 0.05)

    def _recheck_layout(self) -> None:
        text = self.edit.toPlainText()
        script = main_kana.mode_of(text)
        self._sync_main_script(script)
        self._publish_preview_script(script)
        metrics = self._current_layout()
        readings = lyrics_mod.ruby_map(text)
        self.table.clear()
        excess = 0
        count = 0
        choices = main_kana.document_choices(text)
        for idx, line in enumerate(text.splitlines(), 1):
            original = lyrics_mod.plain(line)
            projection = main_kana.project_row(line, script, choices.get(idx - 1)) if script else None
            s = projection.main if projection else original
            if not s.strip() or line.startswith("@") or lyrics_mod.META.fullmatch(s):
                continue
            count += 1
            w = metrics.width(original, readings, projection=projection)
            over = w > metrics.limit
            it = QtWidgets.QTreeWidgetItem([str(idx), str(round(w)), s])
            if hentaigana_font.contains(s):
                it.setFont(2, hentaigana_font.qt_fallback(self.table.font()))
            if over:
                excess += 1
                it.setForeground(1, QtGui.QBrush(QtGui.QColor("#DC2626")))
                it.setForeground(2, QtGui.QBrush(QtGui.QColor("#DC2626")))
            self.table.addTopLevelItem(it)
        if count == 0:
            self.over_badge.set_tone("muted", "暂无歌词")
        elif excess > 0:
            self.over_badge.set_tone("err", f"超宽 {excess} 行")
        else:
            self.over_badge.set_tone("ok", f"全部适配 · {count} 行")
        self.metrics_lbl.setText(f"可用宽 {metrics.limit:.0f} px · 超宽 {excess} 行 · {metrics.description}")
        self.dual_preview.set_text(text)

    def _jump_to_line_num(self, line_num: int) -> None:
        row = max(0, int(line_num) - 1)
        block = self.edit.document().findBlockByNumber(row)
        cursor = self.edit.textCursor()
        cursor.setPosition(block.position())
        self.edit.setTextCursor(cursor)
        self.edit.setFocus()

    def _jump_to_row(self, item: QtWidgets.QTreeWidgetItem) -> None:
        self._jump_to_line_num(int(item.text(0)))

    def auto_wrap(self) -> None:
        text = self.edit.toPlainText()
        if not text.strip():
            return
        res, warns = lyrics_mod.wrap(text, self._current_layout())
        self._replace_editor_text_undoable(res)
        if warns:
            self.shell.toast("部分行需人工检查", "\n".join(warns[:4]), tone="warn")
        else:
            self.shell.toast("自动换行完成", "已避开词组与禁则断行。", tone="ok")

    def _strip_clock(self) -> None:
        self._replace_editor_text_undoable(ruby_positions.strip_clock(self.edit.toPlainText()))
        self.shell.toast("已去歌词时间轴", "分段注音已转为位置记录。", tone="ok")

    def _filter_ruby(self) -> None:
        res = lyrics_mod.filter_ruby(self.edit.toPlainText(), list(lyrics_mod.DEFAULT_REMOVE))
        self._replace_editor_text_undoable(res)
        self.shell.toast("已过滤多余注音", "默认清除假名与拉丁字母上方注音。", tone="ok")

    def _annotate_loanwords(self) -> None:
        text = self.edit.toPlainText()
        if not text.strip():
            self.shell.toast("请先输入或打开歌词", "", tone="warn")
            return
        try:
            draft, count = loanword_ruby.annotate(text, self.current_lang())
        except ValueError as exc:
            self.shell.toast("无法标注外来词", str(exc), tone="warn")
            return
        if not count:
            self.shell.toast("没有新的外来词可标注", "仅标注词典收录的片假名和韩语外来词，已有注音不覆盖。", tone="info")
            return
        self.right_tabs.setCurrentIndex(0)
        self._on_ruby_edited(draft, f"外来词原文 · 已标注 {count} 处，可点词修改或 Ctrl+Z 撤销。")

    def _saved_mixed_review(self):
        record = self.ctx.get_extra("korean_review")
        if (not self.path or self._review_project != self.ctx.project_file
                or not isinstance(record, dict) or record.get("source") != str(self.path)):
            return None
        payload = record.get("choices")
        return payload if isinstance(payload, dict) and payload.get("version") == 1 else None

    def _save_mixed_review(self) -> None:
        choices = self.dual_preview.mixed_review_state()
        if not self.path or self._review_project != self.ctx.project_file or choices is None:
            return
        record = dict(source=str(self.path), choices=choices)
        try:
            self.ctx.update(extras=dict(self.ctx.extras, korean_review=record), require_save=True)
        except OSError as exc:
            self.shell.toast("核对选择仅保留在本次会话", str(exc), tone="warn")

    def _convert_mixed(self) -> None:
        text = self.edit.toPlainText()
        try:
            draft, count, pending = korean_mixed.convert_lyrics(text)
        except ValueError as exc:
            self.shell.toast("无法转换", str(exc), tone="warn")
            return
        if not count and not pending:
            self.shell.toast("未找到可转换的韩语词", "仅转换词典已收录的词，未知词和已有注音保留原样。", tone="warn")
            return
        self._replace_editor_text_undoable(draft)
        # A converted verse can contain only Hanja; keep Step 4 from guessing Chinese.
        self.lang_combo.setCurrentIndex(self.lang_combo.findData("ko"))
        self.dual_preview.set_language("ko")
        self.right_tabs.setCurrentIndex(0)
        self.dual_preview.start_mixed_review(draft, self.dual_preview.mixed_review_state()
                                            or self._saved_mixed_review())
        self._save_mixed_review()
        remaining = len(pending) - len(self.dual_preview.mixed_review_state()["kept"])
        self.shell.toast(f"汉谚混写 · 已转换 {count} 处",
                         f"还有 {remaining} 处待核对。可逐处选字或保留谚文，Ctrl+Z 撤销正文修改。",
                         tone="warn" if remaining else "ok")

    def _apply_mixed_choice(self, item: korean_mixed.Occurrence, choice: str) -> None:
        # Recheck before writing: a manual edit may precede the debounced preview.
        text = self.edit.toPlainText()
        if text != self.dual_preview._last_text:
            self._recheck_layout()
            self.shell.toast("歌词已变化", "请在更新后的待核对列表重新选择。", tone="warn")
            return
        try:
            draft = korean_mixed.choose(text, item, choice) if choice else text
        except ValueError as exc:
            self.shell.toast("无法应用候选", str(exc), tone="warn")
            return
        self._replace_editor_text_undoable(draft)
        self.dual_preview.accept_mixed_choice(item, draft)
        self._save_mixed_review()

    def _annotate(self, mode: str) -> None:
        text = self.edit.toPlainText()
        if not text.strip():
            self.shell.toast("请先输入或打开歌词", "", tone="warn")
            return
        dictionary = lyric_files.load_preferences().get("dictionary", {})
        lang = self.current_lang()
        res, warns = readings.annotate(text, mode, dictionary, lang=lang)
        self._replace_editor_text_undoable(res)
        self.right_tabs.setCurrentIndex(0)
        self.dual_preview.set_language(lang)
        self.dual_preview.set_warnings(warns)
        self.dual_preview.set_text(res, force=True)
        import multilang_align as mla
        eff = mla.detect_language(res) if lang == "auto" else lang
        if eff == "ko":
            mode_lbl = "韩语汉字上方谚文" if mode == "kana" else "韩语罗马字"
        elif eff == "zh":
            mode_lbl = "中文注音" if mode == "kana" else "汉语拼音"
        else:
            mode_lbl = "平假名" if mode == "kana" else "赫本式罗马音"
        hint_msg = f"发现 {len(warns)} 条待核对提示，请在右侧逐处核对。" if warns else "可直接点击右侧任意词条精修读音。"
        self.shell.toast(f"自动注音完成（{mode_lbl}）", hint_msg, tone="ok")

    def _run_multisource_name_check(self) -> None:
        text = self.edit.toPlainText()
        lines, words = ruby_positions.index_text(text)
        names = proofing.name_list(lines)
        if not names:
            self.shell.toast("未识别到汉字人名", "支持从署名、CV 标记和日语分词中自动提取人名。", tone="info")
            return
        self.shell.toast("正在多源联网核对人名…", f"待查 {len(names)} 个姓名（维基 → Bangumi → 萌娘 → 百度百科）", tone="info")

        def _work():
            try:
                findings = proofing.check_names(names, lines, words, lambda *_: None)
                self._proof_done.emit(findings, "")
            except Exception as exc:
                self._proof_done.emit(None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def _on_proof_done(self, findings: Any, err: str) -> None:
        if err:
            self.shell.toast("人名核对失败", err, tone="error")
            return
        if not findings:
            self.shell.toast("核对完成", "未发现待修正的人名读音。", tone="ok")
            return
        summary = "\n".join(f"• {f.note}" + (f" → 建议「{f.kana}」" if f.kana else "") for f in findings[:8])
        self.shell.toast(f"多源人名核对完成（{len(findings)} 条结果）", "点击展开详情查看来源与建议读音。", tone="ok", detail=summary, duration_ms=10000)

    def can_close(self) -> bool:
        if self.edit.toPlainText() == self.saved:
            return True
        ans = QtWidgets.QMessageBox.question(self, "未保存退出", "歌词编辑稿尚未保存，放弃修改并退出？")
        return ans == QtWidgets.QMessageBox.StandardButton.Yes


# =============================================================================
# Step 4: Built-in Multilingual Auto-Timing + Syllable Ribbon Workbench
# =============================================================================

class TimingPage(BasePage):
    step_id = "timing"

    def __init__(self, context: ws.ProjectContext, shell: Any, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(context, shell, parent)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self.workbench = SyllableRibbonWorkbench(context=self.ctx, shell=self.shell, parent=self)
        lay.addWidget(self.workbench, 1)

        # Keep timing.auto_align extension slot registered (hidden unless an external plugin mounts into it)
        lay.addWidget(_OptionalExtension("timing.auto_align", self.shell, self.ctx), 0)

    def on_enter(self, payload: Any = None) -> None:
        self.workbench.refresh()
        self.workbench.ribbon.setFocus(QtCore.Qt.FocusReason.OtherFocusReason)

    def on_leave(self) -> bool:
        self.workbench.stop_play()
        return True

    def on_video_audio_changed(self, path: str) -> None:
        self.workbench.load_audio(path, silent=True)

    def refresh(self) -> None:
        self.workbench.refresh()

    def can_close(self) -> bool:
        if getattr(self.workbench, "_align_running", False):
            self.shell.toast("正在自动打轴", "请等待完成或先点击「取消打轴」。", tone="warn")
            return False
        return True

    def cleanup(self) -> None:
        self.workbench.cleanup()


# =============================================================================
# Step 5: NicoKara Maker 3 & Cue Font
# =============================================================================


class NicoKaraPage(BasePage):
    step_id = "nicokara"

    def __init__(self, context: ws.ProjectContext, shell: Any, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(context, shell, parent)
        _, body = _scroll_page(
            self,
            "字幕与样式",
            "支持多色标渐变、双描边、自定义 ● 提示点，兼容 NicoKara Maker 3 (.n3proj) 双向读写",
        )

        c1 = GlassCard("NicoKara 模板与工具", hint="关联 .n3proj 可导入样式，并与第 3 步宽检查同步")
        self.f_n3 = PathField(".n3proj 模板", "可选，导入已有 .n3proj 样式", "open_file", "NicoKara 工程 (*.n3proj)")
        self.f_n3.changed.connect(self._on_n3_path_changed)
        c1.body.addWidget(self.f_n3)

        btns = QtWidgets.QHBoxLayout()
        b_load_tpl = PillButton("载入模板样式", variant="primary")
        b_load_tpl.setToolTip("读取上方 .n3proj 的全部字体、6 组渐变画刷、双描边和排版模式")
        b_load_tpl.clicked.connect(self._load_template_into_studio)
        b_cue = PillButton("自定义提示点 (●)…", variant="soft")
        b_cue.clicked.connect(self._open_cue_dialog)
        b_open_n3 = PillButton("在 NicoKara 3 打开", variant="default")
        b_open_n3.clicked.connect(lambda: self.karaoke.open_in_nicokara())
        b_chk = PillButton("检查超宽 →", variant="ghost")
        b_chk.clicked.connect(lambda: self.shell.go_to("lyrics"))
        btns.addWidget(b_load_tpl)
        btns.addWidget(b_cue)
        btns.addWidget(b_open_n3)
        btns.addStretch(1)
        btns.addWidget(b_chk)
        c1.body.addLayout(btns)
        body.addWidget(c1)

        from qt_ui.karaoke_studio import Studio
        self.karaoke = Studio(self.ctx, self.shell)
        body.addWidget(self.karaoke)
        body.addWidget(_OptionalExtension("nicokara.studio_bridge", self.shell, self.ctx))
        body.addStretch(1)
        self._bind_context_refresh()
        self.refresh()

    def _on_n3_path_changed(self, path: str) -> None:
        self.ctx.update(nicokara_project=path)
        if path and Path(path).is_file():
            self.karaoke.import_n3proj_file(path, announce=True)

    def _load_template_into_studio(self) -> None:
        path = self.f_n3.path() or self.ctx.nicokara_project
        if not path or not Path(path).is_file():
            self.karaoke.import_n3proj_dialog()
            return
        self.karaoke.import_n3proj_file(path, announce=True)

    def _open_cue_dialog(self) -> None:
        from qt_ui.cue_font_dialog import CueFontDialog

        CueFontDialog(ctx=self.ctx, shell=self.shell, parent=self).exec()
        self.karaoke.refresh()

    def on_leave(self) -> bool:
        self.karaoke.stop_play()
        return True

    def cleanup(self) -> None:
        super().cleanup()
        self.karaoke.cleanup()

    def on_video_audio_changed(self, path: str) -> None:
        self.karaoke.stop_play()
        self.karaoke.select_audio_track("source")

    def refresh(self) -> None:
        self.karaoke.refresh()
        if self.f_n3.path() != self.ctx.nicokara_project:
            self.f_n3.set_path(self.ctx.nicokara_project, emit=False)


# =============================================================================
# Step 6: MAD Minimal NLE Page
# =============================================================================

class MadPage(BasePage):
    step_id = "mad"

    def __init__(self, context: ws.ProjectContext, shell: Any, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(context, shell, parent)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.editor = QtMadEditorWidget(context=self.ctx, shell=self.shell, parent=self)
        lay.addWidget(self.editor, 1)

    def on_leave(self) -> bool:
        self.editor.stop_play()
        return True

    def can_close(self) -> bool:
        self.editor.stop_play()
        if not self.editor.session.dirty:
            return True
        ans = QtWidgets.QMessageBox.question(self, "未保存退出", "MAD 工程有未保存修改，确定放弃并退出？")
        return ans == QtWidgets.QMessageBox.StandardButton.Yes

    def cleanup(self) -> None:
        self.editor.cleanup()


# =============================================================================
# Step 7: Delivery & Batch Export
# =============================================================================

class ExportPage(BasePage):
    step_id = "export"

    _merge_progress = QtCore.Signal(str)
    _merge_done = QtCore.Signal(object, str, object, bool, bool)

    def __init__(self, context: ws.ProjectContext, shell: Any, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(context, shell, parent)
        self._merge_running = False
        self._merge_cancel = threading.Event()
        _, body = _scroll_page(self, "导出与交付", "核对产物，导出 PR / AE / 达芬奇 / AU / EDL 工程及多版本视频")

        c1 = GlassCard("产物清单与工程导出", hint="基于当前 MAD 工程导出 PR / AE / 达芬奇 / AU / EDL 工程")
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setHeaderLabels(["产物类别", "状态", "完整路径"])
        self.tree.setRootIsDecorated(False)
        self.tree.setMinimumHeight(200)
        self.tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
        c1.body.addWidget(self.tree)

        btns = QtWidgets.QHBoxLayout()
        b_all = PillButton("导出全部工程", variant="primary")
        b_all.clicked.connect(self._batch_export)
        self.btn_merge_nle = PillButton("合并 PR/AE 字幕", variant="soft")
        self.btn_merge_nle.setToolTip("将第 6 步剪辑工程（或背景视频）与第 5 步扫色字幕自动合并导出到 PR / AE")
        self.btn_merge_nle.clicked.connect(self._export_merged_nle)
        self.btn_cancel_merge = PillButton("取消合并", variant="ghost")
        self.btn_cancel_merge.setVisible(False)
        self.btn_cancel_merge.clicked.connect(self._cancel_merged_nle)
        self.btn_open_local_nle = PillButton("本地软件打开 ▾", variant="soft")
        self.btn_open_local_nle.setToolTip("直接将导出的工程发送到本机已安装的 Premiere Pro / After Effects / Audition / 达芬奇 / NicoKara Maker 3")
        self.btn_open_local_nle.clicked.connect(self._show_open_local_nle_menu)
        b_json = PillButton("复制工程 JSON", variant="soft")
        b_json.clicked.connect(self._copy_json)
        b_dir = PillButton("打开导出目录", variant="default")
        b_dir.clicked.connect(self._open_dir)
        btns.addWidget(b_all)
        btns.addWidget(InfoHint("基于当前 MAD 工程一次性写出 Premiere (.xml) / After Effects (.jsx) / DaVinci (.fcpxml) / Audition (.sesx) / CMX3600 (.edl)。", parent=c1))
        btns.addWidget(self.btn_merge_nle)
        btns.addWidget(self.btn_cancel_merge)
        btns.addWidget(self.btn_open_local_nle)
        btns.addWidget(b_json)
        btns.addStretch(1)
        btns.addWidget(b_dir)
        c1.body.addLayout(btns)

        merge_row = QtWidgets.QHBoxLayout()
        merge_row.setSpacing(14)
        self.sw_merge_subs = ToggleSwitch(
            True,
            "自动合并字幕 (PR / AE)",
            hint="导出工程时，若已存在第 4 步逐字 LRC，自动写出含可编辑字幕合成的 AE 合并脚本及含歌词标记/SRT 的 PR 合并 XML。",
            parent=c1,
        )
        self.sw_pr_alpha = ToggleSwitch(
            False,
            "附带透明字幕轨 (.mov)",
            hint="勾选后在合并 PR 工程时渲染带 Alpha 通道的原生渐变双描边 .mov 并自动挂载到 PR V2 轨道。",
            parent=c1,
        )
        merge_row.addWidget(self.sw_merge_subs)
        merge_row.addWidget(self.sw_pr_alpha)
        merge_row.addStretch(1)
        c1.body.addLayout(merge_row)

        self._merge_status = QtWidgets.QLabel("")
        self._merge_status.setProperty("role", "subtitle")
        self._merge_status.setWordWrap(True)
        self._merge_status.setVisible(False)
        c1.body.addWidget(self._merge_status)
        body.addWidget(c1)

        from qt_ui.karaoke_studio import Delivery
        self.karaoke = Delivery(self.ctx, self.shell)
        body.addWidget(self.karaoke)
        body.addWidget(_OptionalExtension("export.mux_and_package", self.shell, self.ctx))
        body.addStretch(1)
        self._merge_progress.connect(self._on_merge_progress)
        self._merge_done.connect(self._finish_merged_nle)
        self._bind_context_refresh()
        self.refresh()

    def can_close(self) -> bool:
        if self.karaoke.running:
            self.shell.toast("正在交付", "请等待完成或先取消交付。", tone="warn")
            return False
        if self._merge_running:
            self.shell.toast("正在渲染透明字幕轨", "请等待完成或先点击「取消合并」。", tone="warn")
            return False
        return True

    def cleanup(self) -> None:
        self._merge_cancel.set()
        super().cleanup()

    def _on_merge_progress(self, msg: str) -> None:
        self._merge_status.setVisible(True)
        self._merge_status.setText(msg)

    def _cancel_merged_nle(self) -> None:
        if not self._merge_running:
            return
        self._merge_cancel.set()
        self.btn_cancel_merge.setEnabled(False)
        self._merge_status.setVisible(True)
        self._merge_status.setText("正在取消透明字幕轨渲染…")

    def _export_merged_nle(self, *, out_dir: Path | None = None, mad_proj: dict[str, Any] | None = None, announce_open: bool = True) -> None:
        import n3_model
        import nle_merge

        lrc = self.ctx.timed_lrc or self.ctx.active_lyrics()
        if not lrc or not Path(lrc).is_file():
            self.shell.toast("缺少逐字时间轴 LRC", "请先在第 4 步保存逐字打轴 LRC 后再合并 PR / AE 字幕。", tone="warn")
            return
        if mad_proj is None and self.ctx.mad_project_file and Path(self.ctx.mad_project_file).is_file():
            mad_proj = ir.TimelineSession.load(self.ctx.mad_project_file).project
        bg_video = None
        audio_list: list[str] = []
        if mad_proj is None:
            from qt_ui import karaoke_studio
            cand_v = karaoke_studio.video_path(self.ctx)
            if not cand_v:
                raw_v = self.ctx.get_extra("karaoke_video")
                if isinstance(raw_v, dict):
                    cand_v = str(raw_v.get("path") or "")
                elif isinstance(raw_v, str):
                    cand_v = raw_v
            if not cand_v or not Path(cand_v).is_file():
                self.shell.toast("缺少画面工程或背景视频", "请先在第 6 步加载 MAD 工程，或在下方选择背景视频。", tone="warn")
                return
            bg_video = cand_v
            audio_list = [p for p in (self.ctx.source_audio, self.ctx.instrumental_audio, self.ctx.chorus_audio) if p and Path(p).is_file()]

        target_dir = out_dir or (Path(self.ctx.export_dir) if self.ctx.export_dir else self.ctx.working_dir() / "exports")
        target_dir.mkdir(parents=True, exist_ok=True)
        sk = nle_merge.style_kwargs_from_context(self.ctx)
        saved_nico = self.ctx.get_extra("nicokara_studio")
        nico_cfg = n3_model.NicoKaraConfig.from_dict(saved_nico) if isinstance(saved_nico, dict) else n3_model.default_config()
        if self.ctx.cue_font_file:
            nico_cfg.cue_font_file = self.ctx.cue_font_file
        render_alpha = self.sw_pr_alpha.isChecked()

        if not render_alpha:
            try:
                res = nle_merge.export_merged_pr_bundle(
                    lrc,
                    target_dir,
                    mad_project=mad_proj,
                    background_video=bg_video,
                    audio_paths=audio_list,
                    nico_config=nico_cfg,
                    style_kwargs=sk,
                    render_alpha_mov=False,
                )
                ex = dict(self.ctx.exports)
                ex["pr_merged_xml"] = res["pr_xml"]
                ex["pr_subtitles_srt"] = res["srt"]
                ex["ae_merged_jsx"] = res["ae_jsx"]
                self.ctx.update(export_dir=str(target_dir.resolve()), exports=ex)
                self.shell.toast(
                    "PR / AE 字幕合并完成",
                    " ".join(res["warnings"]) or f"已生成合并 PR XML（{res['lyric_markers_added']} 条歌词标记）、SRT 与 AE 合并脚本",
                    tone="ok",
                )
                if announce_open:
                    os.startfile(str(target_dir))
            except Exception as exc:
                self.shell.toast("PR / AE 合并失败", str(exc), tone="error")
            return

        self._merge_cancel = threading.Event()
        cancel_ev = self._merge_cancel
        self._merge_running = True
        self.btn_merge_nle.setEnabled(False)
        self.btn_cancel_merge.setEnabled(True)
        self.btn_cancel_merge.setVisible(True)
        self._merge_status.setText("正在渲染透明字幕轨并合并 PR / AE 工程…")
        self._merge_status.setVisible(True)
        self.shell.toast("正在渲染透明字幕轨并合并 PR / AE 工程…", target_dir.name, tone="info")

        def _work():
            try:
                res = nle_merge.export_merged_pr_bundle(
                    lrc,
                    target_dir,
                    mad_project=mad_proj,
                    background_video=bg_video,
                    audio_paths=audio_list,
                    nico_config=nico_cfg,
                    style_kwargs=sk,
                    render_alpha_mov=True,
                    progress=lambda msg: self._merge_progress.emit(str(msg)),
                    cancelled=cancel_ev.is_set,
                )
                self._merge_done.emit(res, "", target_dir, announce_open, False)
            except InterruptedError as exc:
                self._merge_done.emit(None, str(exc), target_dir, announce_open, True)
            except Exception as exc:
                self._merge_done.emit(None, str(exc), target_dir, announce_open, False)

        threading.Thread(target=_work, daemon=True).start()

    def _finish_merged_nle(
        self,
        res: dict[str, Any] | None,
        err: str,
        target_dir: Path,
        announce_open: bool,
        cancelled: bool = False,
    ) -> None:
        self._merge_running = False
        self.btn_merge_nle.setEnabled(True)
        self.btn_cancel_merge.setVisible(False)
        if cancelled:
            self._merge_status.setText(err or "已取消透明字幕轨合并。")
            self.shell.toast("已取消 PR / AE 合并", "", tone="warn")
            return
        if err or not res:
            self._merge_status.setText("合并失败：" + (err or "未知错误"))
            self.shell.toast("PR / AE 合并失败", err or "未知错误", tone="error")
            return
        self._merge_status.setText(f"透明字幕轨合并完成：{Path(res['pr_xml']).name}")
        ex = dict(self.ctx.exports)
        ex["pr_merged_xml"] = res["pr_xml"]
        ex["pr_subtitles_srt"] = res["srt"]
        ex["ae_merged_jsx"] = res["ae_jsx"]
        if res.get("alpha_mov"):
            ex["pr_subtitle_alpha_mov"] = res["alpha_mov"]
        self.ctx.update(export_dir=str(target_dir.resolve()), exports=ex)
        self.shell.toast("PR / AE 含透明字幕轨合并完成", " ".join(res["warnings"]) or f"{Path(res['pr_xml']).name}", tone="ok")
        if announce_open:
            try:
                os.startfile(str(target_dir))
            except OSError:
                pass

    def _batch_export(self) -> None:
        mp = self.ctx.mad_project_file
        if not mp or not Path(mp).is_file():
            self.shell.toast("尚未打开 MAD 工程", "请先在「MAD 剪辑」中生成或加载一个 MAD 工程。", tone="warn")
            return
        sess = ir.TimelineSession.load(mp)
        out_dir = Path(self.ctx.export_dir) if self.ctx.export_dir else sess.path.parent / "exports"
        try:
            res = interchange.export_targets(sess.project, out_dir, list(interchange.EXPORT_TARGETS))
        except Exception as exc:
            self.shell.toast("工程导出失败", str(exc), tone="error")
            return
        out_dir = Path(next(iter(res.values()))).parent
        ex = dict(self.ctx.exports)
        ex.update(res)
        self.ctx.update(export_dir=str(out_dir.resolve()), exports=ex)
        lrc = self.ctx.timed_lrc or self.ctx.active_lyrics()
        if self.sw_merge_subs.isChecked() and lrc and Path(lrc).is_file():
            self._export_merged_nle(out_dir=out_dir, mad_proj=sess.project, announce_open=True)
            return
        warnings = interchange.export_warnings(sess.project, res)
        self.shell.toast("工程导出完成", " ".join(warnings) or f"已生成 {len(res)} 份文件到 {out_dir.name}",
                         tone="warn" if warnings else "ok")
        os.startfile(str(out_dir))

    def _show_open_local_nle_menu(self) -> None:
        menu = FrostedMenu(self)
        menu.add_header("本机软件")
        tools_info = {t["key"]: t for t in nle_launcher.available_tools()}
        entries = [
            ("premiere", "Premiere Pro (.xml)", "pr_xml", "pr_xml"),
            ("after_effects", "After Effects (.jsx)", "ae_jsx", "ae_jsx"),
            ("audition", "Adobe Audition (.sesx)", "au_sesx", "au_sesx"),
            ("davinci", "DaVinci Resolve (.fcpxml)", "fcpxml", "fcpxml"),
            ("nicokara", "NicoKara Maker 3 (.n3proj)", "nico_copy", None),
        ]
        for tool_key, label, export_key, ir_target in entries:
            found = tools_info.get(tool_key, {}).get("found", False)
            sub = "已检测" if found else "未安装（可在第 1 步指定）"
            menu.add_action(
                f"{'✓ ' if found else '○ '}{label}",
                lambda tk=tool_key, ek=export_key, it=ir_target: self._open_in_local_nle(tk, ek, it),
                sub,
            )
        menu.popup_under(self.btn_open_local_nle)

    def _open_in_local_nle(self, tool_key: str, export_key: str, ir_target: str | None) -> None:
        target = nle_launcher.resolve_export_target(
            self.ctx.exports,
            tool_key,
            export_key=export_key,
            nicokara_project=self.ctx.nicokara_project,
        )
        # If MAD project exists and requested NLE file isn't exported yet, generate it automatically
        if (not target or not Path(target).is_file()) and ir_target and self.ctx.mad_project_file and Path(self.ctx.mad_project_file).is_file():
            try:
                sess = ir.TimelineSession.load(self.ctx.mad_project_file)
                out_dir = Path(self.ctx.export_dir) if self.ctx.export_dir else sess.path.parent / "exports"
                res = interchange.export_targets(sess.project, out_dir, [ir_target])
                ex_new = dict(self.ctx.exports)
                ex_new.update(res)
                self.ctx.update(export_dir=str(out_dir.resolve()), exports=ex_new)
                target = next(iter(res.values()), "")
            except Exception as exc:
                self.shell.toast("导出工程失败", str(exc), tone="error")
                return
        res = nle_launcher.launch_tool(tool_key, target if (target and Path(target).is_file()) else None)
        if res.get("ok"):
            self.shell.toast("已调用本地软件", res.get("message", ""), tone="ok")
        else:
            self.shell.toast("无法启动本地软件", res.get("error", ""), tone="warn")

    def _copy_json(self) -> None:
        QtWidgets.QApplication.clipboard().setText(json.dumps(self.ctx.to_dict(), ensure_ascii=False, indent=2))
        self.shell.toast("已复制工程 JSON", "可直接粘贴给 GPT / Codex / Antigravity 继续编排。", tone="ok")

    def _open_dir(self) -> None:
        target = Path(self.ctx.export_dir) if self.ctx.export_dir else self.ctx.working_dir()
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))

    def refresh(self) -> None:
        self.karaoke.refresh()
        self.tree.clear()
        rows = [
            ("单曲工程清单", str(self.ctx.project_file) if self.ctx.project_file else ""),
            ("歌词编辑稿", self.ctx.lyrics_file),
            ("逐字打轴 LRC", self.ctx.timed_lrc),
            ("原唱", self.ctx.source_audio),
            ("纯伴奏", self.ctx.instrumental_audio),
            ("留和声伴奏", self.ctx.chorus_audio),
            ("NicoKara 模板", self.ctx.nicokara_project),
            ("MAD 工程", self.ctx.mad_project_file),
        ]
        for k, v in self.ctx.exports.items():
            rows.append((f"导出 · {k}", v))
        for lbl, p in rows:
            ok = bool(p and Path(p).exists())
            self.tree.addTopLevelItem(QtWidgets.QTreeWidgetItem([lbl, "已就绪" if ok else "未生成", p or "—"]))


def default_qt_steps() -> list[QtStepSpec]:
    return [
        QtStepSpec("project", 1, "工程与环境", "①  工程与环境", "工程文件、环境检测与 CLI", "阶段 1", ProjectPage),
        QtStepSpec("audio", 2, "伴奏分离", "②  伴奏分离", "伴奏、人声、和声提取与波形对齐", "阶段 2", AudioPage),
        QtStepSpec("lyrics", 3, "歌词与注音", "③  歌词与注音", "歌词编辑、注音校对与宽检查", "阶段 3", LyricsPage),
        QtStepSpec("timing", 4, "逐字打轴", "④  逐字打轴", "自动打轴、音节微调与外部打轴桥接", "阶段 4", TimingPage),
        QtStepSpec("nicokara", 5, "字幕与样式", "⑤  字幕与样式", "扫色预览、ASS 与 .n3proj 导出", "阶段 5", NicoKaraPage),
        QtStepSpec("mad", 6, "MAD 剪辑", "⑥  MAD 剪辑", "多轨剪辑与 PR / AE / 达芬奇 / AU 互通", "阶段 6", MadPage),
        QtStepSpec("export", 7, "导出与交付", "⑦  导出与交付", "成品混流与工程导出", "阶段 7", ExportPage),
    ]
