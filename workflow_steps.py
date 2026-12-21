"""Modular workflow step panels and GPT ExtensionSlot contracts for Utatsumugi (歌紡ぎ)."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
MAD_DIR = ROOT / "mad"
for _p in (str(ROOT), str(MAD_DIR), str(ROOT / "audio_vendor"), str(ROOT / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ui_theme
import workflow_state as ws


@dataclass(frozen=True)
class StepSpec:
    step_id: str
    number: int
    title: str
    short_title: str
    subtitle: str
    stage_tag: str
    factory: Callable[[tk.Misc, ws.ProjectContext, Any], "BaseStepPanel"]


class BaseStepPanel(ttk.Frame):
    """Base contract for every workflow step panel mounted inside StudioShell."""

    step_id: str = ""

    def __init__(self, parent: tk.Misc, context: ws.ProjectContext, shell: Any) -> None:
        super().__init__(parent, style="TFrame")
        self.root = parent.winfo_toplevel()
        self.ctx = context
        self.shell = shell

    def _p(self, v: float) -> int:
        return ui_theme.px(self.root, v)

    def on_enter(self, payload: Any = None) -> None:
        """Called every time the user navigates into this step."""
        self.refresh()

    def on_leave(self) -> bool:
        """Return False to block navigation away from this step."""
        return True

    def refresh(self) -> None:
        """Refresh UI controls from self.ctx."""

    def can_close(self) -> bool:
        """Called before the application exits."""
        return True

    def cleanup(self) -> None:
        """Release background threads, audio handles, or timers on exit."""


class ExtensionSlot(ttk.Frame):
    """Explicit placeholder & dynamic mount point reserved for future GPT feature modules.

    GPT can fill any slot either by:
      1) Calling `shell.register_slot_widget(slot_id, factory)` at startup, where
         `factory(parent, ctx, shell) -> tk.Widget`, OR
      2) Replacing the slot body directly inside the target step module.
    """

    def __init__(
        self,
        parent: tk.Misc,
        slot_id: str,
        title: str,
        description: str,
        ctx_keys: tuple[str, ...] = (),
        shell: Any = None,
        context: ws.ProjectContext | None = None,
    ) -> None:
        super().__init__(parent, style="Slot.TFrame")
        self.slot_id = slot_id
        self.shell = shell
        self.ctx = context
        self._mounted_widget: tk.Widget | None = None

        p = lambda v: ui_theme.px(parent.winfo_toplevel(), v)
        self._body = ttk.Frame(self, style="Slot.TFrame", padding=(p(14), p(10)))
        self._body.pack(fill="both", expand=True)

        head = ttk.Frame(self._body, style="Slot.TFrame")
        head.pack(fill="x")
        ttk.Label(head, text=title, style="SlotTitle.TLabel").pack(side="left")
        ttk.Label(head, text=f"预留插槽 · {slot_id}", style="PillInfo.TLabel").pack(side="right")

        ttk.Label(self._body, text=description, style="SlotNote.TLabel", wraplength=p(760)).pack(
            anchor="w", pady=(p(4), p(4))
        )
        if ctx_keys:
            ttk.Label(
                self._body,
                text="建议读写上下文键：" + "  ·  ".join(ctx_keys),
                style="SlotNote.TLabel",
            ).pack(anchor="w")

        if self.shell is not None and hasattr(self.shell, "_attach_slot"):
            self.shell._attach_slot(self)

    def mount_widget(self, factory: Callable[[tk.Misc, ws.ProjectContext, Any], tk.Widget]) -> tk.Widget:
        """Replace placeholder content with a concrete widget built by a GPT extension."""
        for child in self._body.winfo_children():
            child.destroy()
        self.configure(style="Card.TFrame")
        self._body.configure(style="Surface.TFrame")
        widget = factory(self._body, self.ctx, self.shell)
        widget.pack(fill="both", expand=True)
        self._mounted_widget = widget
        return widget


def _card(parent: tk.Misc, title: str, subtitle: str = "", pad: int = 12) -> tuple[ttk.Frame, ttk.Frame]:
    p = lambda v: ui_theme.px(parent.winfo_toplevel(), v)
    outer = ttk.Frame(parent, style="Card.TFrame")
    inner = ttk.Frame(outer, style="Surface.TFrame", padding=p(pad))
    inner.pack(fill="both", expand=True)
    head = ttk.Frame(inner, style="Surface.TFrame")
    head.pack(fill="x", pady=(0, p(6)))
    ttk.Label(head, text=title, style="SurfaceSection.TLabel").pack(side="left")
    if subtitle:
        ttk.Label(head, text=subtitle, style="SurfaceMuted.TLabel").pack(side="left", padx=(p(10), 0))
    return outer, inner


def _scrollable_page(parent: tk.Misc) -> ttk.Frame:
    """Create a clean vertically scrollable container for form-oriented steps."""
    canvas = tk.Canvas(parent, bg=ui_theme.BG_WINDOW, highlightthickness=0, bd=0)
    sy = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=sy.set)
    sy.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True)
    inner = ttk.Frame(canvas, style="TFrame")
    win_id = canvas.create_window((0, 0), window=inner, anchor="nw")

    def _on_cfg(_e=None):
        canvas.configure(scrollregion=canvas.bbox("all"))

    def _on_canvas_cfg(event):
        canvas.itemconfigure(win_id, width=event.width)

    inner.bind("<Configure>", _on_cfg)
    canvas.bind("<Configure>", _on_canvas_cfg)
    return inner


# =============================================================================
# Step 1: Project Workspace & Environment Detection (Stage 1)
# =============================================================================

class ProjectEnvStep(BaseStepPanel):
    step_id = "project"

    def __init__(self, parent: tk.Misc, context: ws.ProjectContext, shell: Any) -> None:
        super().__init__(parent, context, shell)
        p = self._p
        page = _scrollable_page(self)
        wrap = ttk.Frame(page, style="TFrame", padding=p(14))
        wrap.pack(fill="both", expand=True)

        # Card 1: Single-Song Project Management
        c1, b1 = _card(wrap, "① 单曲工程管理", "统一管理一首歌的音频、歌词、NicoKara 与 MAD 中间产物")
        c1.pack(fill="x", pady=(0, p(10)))

        top_row = ttk.Frame(b1, style="Surface.TFrame")
        top_row.pack(fill="x", pady=(0, p(8)))
        self.proj_path_var = tk.StringVar(value="当前为快捷模式（未绑定单曲工程目录）")
        ttk.Label(top_row, textvariable=self.proj_path_var, style="SurfacePath.TLabel").pack(side="left", fill="x", expand=True)
        ttk.Button(top_row, text="新建单曲工程…", style="Accent.TButton", command=self._new_project).pack(side="right")
        ttk.Button(top_row, text="打开工程 / 文件夹…", style="Soft.TButton", command=self._open_project).pack(
            side="right", padx=(0, p(6))
        )
        ttk.Button(top_row, text="打开工程目录", style="Compact.TButton", command=self._open_folder).pack(
            side="right", padx=(0, p(6))
        )

        # Asset overview grid
        self.asset_tree = ttk.Treeview(b1, columns=("role", "status", "path"), show="headings", height=6)
        self.asset_tree.heading("role", text="素材项")
        self.asset_tree.heading("status", text="状态")
        self.asset_tree.heading("path", text="路径")
        self.asset_tree.column("role", width=p(140), anchor="w")
        self.asset_tree.column("status", width=p(86), anchor="center")
        self.asset_tree.column("path", width=p(560), anchor="w")
        self.asset_tree.pack(fill="x", pady=(0, p(6)))

        rec_row = ttk.Frame(b1, style="Surface.TFrame")
        rec_row.pack(fill="x")
        ttk.Label(rec_row, text="最近工程：", style="SurfaceMuted.TLabel").pack(side="left", padx=(0, p(6)))
        self.recent_combo = ttk.Combobox(rec_row, state="readonly", width=56)
        self.recent_combo.pack(side="left", fill="x", expand=True, padx=(0, p(6)))
        ttk.Button(rec_row, text="载入选中", style="Compact.TButton", command=self._load_recent).pack(side="right")

        # Card 2: Environment & External Software Auto-Detection
        c2, b2 = _card(wrap, "② 本机环境与外部剪辑软件检测", "自动扫描内置模型、FFmpeg、RhythmicaLyrics、NicoKara、AE/PR/达芬奇/AU")
        c2.pack(fill="x", pady=(0, p(10)))

        self.env_summary_var = tk.StringVar(value="正在检测环境…")
        env_head = ttk.Frame(b2, style="Surface.TFrame")
        env_head.pack(fill="x", pady=(0, p(6)))
        ttk.Label(env_head, textvariable=self.env_summary_var, style="SurfacePath.TLabel").pack(side="left", fill="x", expand=True)
        ttk.Button(env_head, text="重新扫描环境", style="Compact.TButton", command=lambda: self._refresh_env(True)).pack(
            side="right"
        )
        ttk.Button(env_head, text="手动指定选中软件路径…", style="Soft.TButton", command=self._override_tool).pack(
            side="right", padx=(0, p(6))
        )

        self.tool_tree = ttk.Treeview(b2, columns=("tool", "stage", "status", "path"), show="headings", height=6)
        for col, lbl, w, anc in (
            ("tool", "软件 / 组件", p(200), "w"),
            ("stage", "对应阶段", p(86), "center"),
            ("status", "状态", p(80), "center"),
            ("path", "检测路径", p(440), "w"),
        ):
            self.tool_tree.heading(col, text=lbl, anchor=anc)
            self.tool_tree.column(col, width=w, anchor=anc)
        self.tool_tree.pack(fill="x")

        # Card 3: Agent CLI Quick Reference
        c3, b3 = _card(wrap, "③ 跨 Agent CLI 调用状态", "支持 Codex / Antigravity / DeepSeek Harness / GPT 以 JSON 协议直接编排全流程")
        c3.pack(fill="x", pady=(0, p(10)))
        cli_text = (
            "• 歌词预处理 CLI：.\\runtime\\python.exe -X utf8 lyrics.py <歌词> --annotate kana\n"
            "• 人名与听音核对 CLI：.\\runtime\\python.exe -X utf8 proof_cli.py <歌词> --audio <原唱>\n"
            "• 伴奏分离 CLI：.\\runtime\\python.exe -X utf8 separate.py <原唱> <输出目录>\n"
            "• MAD 剪辑与 NLE 互通 CLI：.\\runtime\\python.exe -X utf8 mad\\agent_cli.py inspect|edit|align-audio|export <mad_project.json>"
        )
        ttk.Label(b3, text=cli_text, style="SurfaceMuted.TLabel", font=ui_theme.mono_font(self.root, 8)).pack(anchor="w")

        # Reserved Slot for GPT
        ExtensionSlot(
            wrap,
            slot_id="project.extensions",
            title="工程级扩展区（如工程模板、云端同步、批量任务队列）",
            description="后续 GPT 可在此挂载工程向导、多歌曲批处理队列或自定义工作区配置。",
            ctx_keys=("project_dir", "song_title", "extras['project']"),
            shell=self.shell,
            context=self.ctx,
        ).pack(fill="x")

        self.ctx.subscribe("context.changed", lambda _p: self.after_idle(self.refresh))
        self.refresh()

    def _new_project(self) -> None:
        folder = filedialog.askdirectory(parent=self.root, title="选择或新建单曲工程文件夹")
        if not folder:
            return
        p = self.ctx.create_project(folder)
        self.shell.set_status(f"已创建单曲工程：{p.parent.name}", "ok")
        self.refresh()

    def _open_project(self) -> None:
        chosen = filedialog.askopenfilename(
            parent=self.root,
            title="打开 utatsumugi.project.json（或取消后选文件夹）",
            filetypes=[("歌紡ぎ (Utatsumugi) 工程", "utatsumugi.project.json karaokemad.project.json *.json")],
        )
        if not chosen:
            chosen = filedialog.askdirectory(parent=self.root, title="选择歌曲工程文件夹")
        if not chosen:
            return
        p = self.ctx.open_project(chosen)
        self.shell.set_status(f"已打开单曲工程：{p.parent.name}", "ok")
        self.refresh()

    def _load_recent(self) -> None:
        val = self.recent_combo.get().strip()
        if not val:
            return
        if not Path(val).exists():
            messagebox.showwarning("路径失效", f"工程文件不存在：{val}", parent=self.root)
            return
        self.ctx.open_project(val)
        self.shell.set_status(f"已载入工程：{Path(val).parent.name}", "ok")
        self.refresh()

    def _open_folder(self) -> None:
        folder = self.ctx.working_dir()
        if folder.is_dir():
            os.startfile(str(folder))

    def _override_tool(self) -> None:
        sel = self.tool_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在列表中选中一个外部软件条目。", parent=self.root)
            return
        key = sel[0]
        if key not in {s.key for s in ws.TOOL_SPECS}:
            return
        chosen = filedialog.askopenfilename(parent=self.root, title="选择可执行文件", filetypes=[("可执行文件", "*.exe"), ("全部", "*.*")])
        if chosen:
            self.ctx.set_tool_path(key, chosen)
            self._refresh_env(False)

    def _refresh_env(self, force: bool = False) -> None:
        env = self.ctx.environment(refresh=force)
        py = env["python"]
        models = env["models"]
        uvr_ok = "就绪" if models["uvr_mdx"]["ready"] else "缺失"
        ctc_ok = "就绪" if models["kana_ctc"]["ready"] else "缺失"
        gpu_txt = ", ".join(env["onnx_providers"]) or "未检测到 onnxruntime"
        self.env_summary_var.set(
            f"Python {py['version']} ({'便携运行时' if py['portable'] else '系统'})  ·  "
            f"FFmpeg {'就绪' if env['ffmpeg']['found'] else '缺失'}  ·  "
            f"UVR {uvr_ok}  ·  听音模型 {ctc_ok}  ·  ONNX: {gpu_txt}"
        )
        self.tool_tree.delete(*self.tool_tree.get_children())
        for key, info in env["tools"].items():
            st = "已就绪" if info["found"] else "未找到"
            self.tool_tree.insert("", "end", iid=key, values=(info["label"], info["stage"], st, info["path"] or "—"))

    def refresh(self) -> None:
        if self.ctx.project_file:
            self.proj_path_var.set(f"{self.ctx.song_title}  ·  {self.ctx.project_file}")
        else:
            self.proj_path_var.set("快捷模式（未保存单曲工程清单，可直接进入任意步骤）")

        self.asset_tree.delete(*self.asset_tree.get_children())
        rows = [
            ("原唱音频", self.ctx.source_audio),
            ("纯伴奏 (Inst)", self.ctx.instrumental_audio),
            ("分离人声 (Vocals)", self.ctx.vocals_audio),
            ("歌词编辑稿", self.ctx.lyrics_file),
            ("逐字打轴 LRC", self.ctx.timed_lrc),
            ("NicoKara 工程", self.ctx.nicokara_project),
            ("MAD 剪辑工程", self.ctx.mad_project_file),
        ]
        for label, path in rows:
            ok = bool(path and Path(path).is_file())
            self.asset_tree.insert("", "end", values=(label, "已绑定" if ok else "未设置", path or "—"))

        rec = ws.recent_projects()
        self.recent_combo.configure(values=rec)
        if rec and not self.recent_combo.get():
            self.recent_combo.current(0)

        self._refresh_env(False)


# =============================================================================
# Step 2: Audio Separation, Waveform Auto-Alignment & LUFS Matching (Stage 2)
# =============================================================================

class AudioPrepStep(BaseStepPanel):
    step_id = "audio"

    def __init__(self, parent: tk.Misc, context: ws.ProjectContext, shell: Any) -> None:
        super().__init__(parent, context, shell)
        p = self._p
        page = _scrollable_page(self)
        wrap = ttk.Frame(page, style="TFrame", padding=p(14))
        wrap.pack(fill="both", expand=True)

        # Card 1: UVR Stem Separation
        c1, b1 = _card(wrap, "① UVR 人声与伴奏分离", "复用本地 CPU ONNX 模型，分离结果自动回填当前工程")
        c1.pack(fill="x", pady=(0, p(10)))
        self.stems_var = tk.StringVar(value="尚未绑定音轨")
        ttk.Label(b1, textvariable=self.stems_var, style="SurfacePath.TLabel").pack(anchor="w", pady=(0, p(8)))

        row1 = ttk.Frame(b1, style="Surface.TFrame")
        row1.pack(fill="x")
        ttk.Button(row1, text="打开伴奏与人声分离…", style="Accent.TButton", command=self._open_uvr_dialog).pack(
            side="left", padx=(0, p(8))
        )
        ttk.Button(row1, text="绑定已有原唱…", style="Compact.TButton", command=lambda: self._pick_audio("source_audio")).pack(
            side="left", padx=(0, p(6))
        )
        ttk.Button(row1, text="绑定已有伴奏…", style="Compact.TButton", command=lambda: self._pick_audio("instrumental_audio")).pack(
            side="left", padx=(0, p(6))
        )
        ttk.Button(row1, text="绑定已有人声…", style="Compact.TButton", command=lambda: self._pick_audio("vocals_audio")).pack(
            side="left"
        )

        # Card 2: Waveform Auto-Alignment + LUFS Loudness + AU (.sesx) Bridge
        c2, b2 = _card(wrap, "② 波形自动对齐 · LUFS 响度匹配 · AU 工程联动", "解决 MV / CD 原唱 / 伴奏前奏偏移与音量差，可直接导出 Adobe Audition (.sesx)")
        c2.pack(fill="x", pady=(0, p(10)))
        b2.columnconfigure(1, weight=1)

        form = ttk.Frame(b2, style="Surface.TFrame")
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        self.ref_var = tk.StringVar()
        self.tgt_var = tk.StringVar()
        for i, (lbl, var) in enumerate([("参考音轨 (A1)", self.ref_var), ("待对齐音轨 (A2)", self.tgt_var)]):
            ttk.Label(form, text=lbl, style="Surface.TLabel").grid(row=i, column=0, sticky="w", pady=p(4))
            ent = ttk.Entry(form, textvariable=var)
            ent.grid(row=i, column=1, sticky="ew", padx=p(8), pady=p(4))
            ui_theme.bind_path_entry(ent, var)
            ttk.Button(form, text="浏览", style="Compact.TButton", command=lambda v=var: self._pick_var_audio(v)).grid(
                row=i, column=2, pady=p(4)
            )

        act = ttk.Frame(b2, style="Surface.TFrame")
        act.pack(fill="x", pady=(p(8), p(6)))
        self.align_btn = ttk.Button(act, text="计算波形偏移 + LUFS 匹配", style="Soft.TButton", command=self._run_align_lufs)
        self.align_btn.pack(side="left", padx=(0, p(8)))
        ttk.Button(act, text="导出 Audition (.sesx)", style="Compact.TButton", command=self._export_au_sesx).pack(
            side="left", padx=(0, p(6))
        )
        ttk.Button(act, text="带着音轨进入 MAD 剪辑 →", style="Compact.TButton", command=lambda: self.shell.go_to("mad")).pack(
            side="right"
        )

        self.align_result_var = tk.StringVar(value="选择两条音频后点击「计算波形偏移 + LUFS 匹配」。")
        ttk.Label(b2, textvariable=self.align_result_var, style="InfoBar.TLabel", padding=(p(8), p(6))).pack(fill="x")

        # Reserved Slot for GPT
        ExtensionSlot(
            wrap,
            slot_id="audio.advanced_separation",
            title="音频进阶扩展区（独立和声 Backing Vocals 提取 / GPU 加速 / 多段音频拼接）",
            description="后续 GPT 可在此接入二段式和声提取（先分离人声 vocals.wav，再跑 UVR_MDXNET_KARA_2.onnx 或 Mel-Band-Roformer Karaoke 提取纯和声 backing_vocals.wav 与带和声伴奏，并支持按括号歌词时间段门控 / 导出 AU 三轨 .sesx）、ONNX DirectML/CUDA 加速及静音拼接。",
            ctx_keys=("vocals_audio", "chorus_audio", "audio_sync", "extras['audio']"),
            shell=self.shell,
            context=self.ctx,
        ).pack(fill="x")

        self.ctx.subscribe("context.changed", lambda _p: self.after_idle(self.refresh))
        self.refresh()

    def _pick_audio(self, field: str) -> None:
        f = filedialog.askopenfilename(
            parent=self.root,
            initialdir=str(self.ctx.working_dir()),
            filetypes=[("音频", "*.wav *.flac *.mp3 *.m4a *.ogg *.aac *.mp4 *.mkv"), ("全部", "*.*")],
        )
        if f:
            self.ctx.update(**{field: str(Path(f).resolve())})

    def _pick_var_audio(self, var: tk.StringVar) -> None:
        f = filedialog.askopenfilename(
            parent=self.root,
            initialdir=str(self.ctx.working_dir()),
            filetypes=[("音频", "*.wav *.flac *.mp3 *.m4a *.ogg *.aac *.mp4 *.mkv"), ("全部", "*.*")],
        )
        if f:
            var.set(str(Path(f).resolve()))

    def _open_uvr_dialog(self) -> None:
        import audio_dialog

        class _Proxy:
            def __init__(self, root, ctx):
                self.root = root
                self.path = Path(ctx.lyrics_file) if ctx.lyrics_file else None
                self._ctx = ctx

            def folder(self):
                return self._ctx.working_dir()

        def _on_done(src: str, out_dir: str, imported_only: bool):
            updates: dict[str, Any] = {}
            if src and not imported_only:
                updates["source_audio"] = str(Path(src).resolve())
            inst = Path(out_dir) / "instrumental.wav"
            voc = Path(out_dir) / "vocals.wav"
            if inst.is_file():
                updates["instrumental_audio"] = str(inst.resolve())
            if voc.is_file():
                updates["vocals_audio"] = str(voc.resolve())
            if updates:
                self.ctx.update(**updates)

        audio_dialog.show(_Proxy(self.root, self.ctx), on_complete=_on_done)

    def _run_align_lufs(self) -> None:
        ref = self.ref_var.get().strip()
        tgt = self.tgt_var.get().strip()
        if not (ref and Path(ref).is_file() and tgt and Path(tgt).is_file()):
            messagebox.showinfo("提示", "请先选择有效的参考音轨与待对齐音轨。", parent=self.root)
            return
        self.align_btn.configure(state="disabled")
        self.align_result_var.set("正在执行波形互相关对齐与 FFmpeg EBU R128 响度分析…")

        def _work():
            try:
                import audio_tools

                align = audio_tools.align_audio_offset(ref, tgt)
                m_ref = audio_tools.measure_loudness(ref)
                m_tgt = audio_tools.measure_loudness(tgt)
                gain = audio_tools.compute_loudness_match(m_tgt["lufs"], m_ref["lufs"], m_tgt["true_peak_dbtp"])
                summary = {
                    "ref_path": ref,
                    "target_path": tgt,
                    **align,
                    "ref_lufs": m_ref["lufs"],
                    "target_lufs": m_tgt["lufs"],
                    "target_peak_dbtp": m_tgt["true_peak_dbtp"],
                    **gain,
                }

                def _finish():
                    self.align_btn.configure(state="normal")
                    self.ctx.update(audio_sync=summary)
                    self.align_result_var.set(
                        f"偏移：{align['offset_ms']:+.1f} ms（置信度 {align['confidence']:.2f}，{align['method']}）  ·  "
                        f"参考 {m_ref['lufs']} LUFS / 目标 {m_tgt['lufs']} LUFS  ·  "
                        f"建议增益：{gain['applied_gain_db']:+.2f} dB"
                        + ("（已触发 -1 dBTP 防削波保护）" if gain["peak_limited"] else "")
                    )
                    self.shell.set_status("波形对齐与响度匹配完成，结果已存入工程上下文。", "ok")

                self.after(0, _finish)
            except Exception as exc:
                self.after(
                    0,
                    lambda: (
                        self.align_btn.configure(state="normal"),
                        self.align_result_var.set(f"分析失败：{exc}"),
                    ),
                )

        threading.Thread(target=_work, daemon=True).start()

    def _export_au_sesx(self) -> None:
        import audio_tools
        import interchange
        import project_ir as ir

        ref = self.ref_var.get().strip()
        tgt = self.tgt_var.get().strip()
        if not ref or not Path(ref).is_file():
            messagebox.showinfo("提示", "请先选择至少一条参考音频。", parent=self.root)
            return
        save_to = filedialog.asksaveasfilename(
            parent=self.root,
            initialdir=str(self.ctx.working_dir()),
            initialfile=f"{self.ctx.song_title}_audio_sync.sesx",
            defaultextension=".sesx",
            filetypes=[("Adobe Audition 多轨工程", "*.sesx")],
        )
        if not save_to:
            return
        proj = ir.new_empty_project(name=f"{self.ctx.song_title} 音频对齐")
        sync = self.ctx.audio_sync or {}
        r_info = audio_tools.probe_audio_info(ref)
        proj["tracks"]["audio"].append(
            {
                "id": "A1",
                "name": Path(ref).stem,
                "role": "main",
                "path": ref,
                "original": ref,
                "offset_sec": 0.0,
                "source_in_sec": 0.0,
                "duration_sec": r_info["duration_sec"],
                "gain_db": 0.0,
                "mute": False,
                "solo": False,
                "lufs": sync.get("ref_lufs"),
                "true_peak_dbtp": None,
                "sync_confidence": 1.0,
            }
        )
        if tgt and Path(tgt).is_file():
            t_info = audio_tools.probe_audio_info(tgt)
            proj["tracks"]["audio"].append(
                {
                    "id": "A2",
                    "name": Path(tgt).stem,
                    "role": "aux",
                    "path": tgt,
                    "original": tgt,
                    "offset_sec": float(sync.get("offset_sec", 0.0)),
                    "source_in_sec": 0.0,
                    "duration_sec": t_info["duration_sec"],
                    "gain_db": float(sync.get("applied_gain_db", 0.0)),
                    "mute": False,
                    "solo": False,
                    "lufs": sync.get("target_lufs"),
                    "true_peak_dbtp": sync.get("target_peak_dbtp"),
                    "sync_confidence": sync.get("confidence"),
                }
            )
        out = interchange.export_audition_sesx(proj, save_to)
        exports = dict(self.ctx.exports)
        exports["audio_sync_sesx"] = str(out)
        self.ctx.update(exports=exports)
        self.shell.set_status(f"已导出 Audition 对齐工程：{out.name}", "ok")

    def refresh(self) -> None:
        parts = []
        if self.ctx.source_audio:
            parts.append(f"原唱：{Path(self.ctx.source_audio).name}")
        if self.ctx.instrumental_audio:
            parts.append(f"伴奏：{Path(self.ctx.instrumental_audio).name}")
        if self.ctx.vocals_audio:
            parts.append(f"人声：{Path(self.ctx.vocals_audio).name}")
        self.stems_var.set("  ·  ".join(parts) if parts else "尚未绑定原唱/伴奏/人声音轨。")
        if not self.ref_var.get() and self.ctx.source_audio:
            self.ref_var.set(self.ctx.source_audio)
        if not self.tgt_var.get() and self.ctx.instrumental_audio:
            self.tgt_var.set(self.ctx.instrumental_audio)


# =============================================================================
# Step 3: Lyrics Parsing, Furigana/Romaji & Proofing (Stage 3 - Full Embedded Editor)
# =============================================================================

class LyricsStep(BaseStepPanel):
    step_id = "lyrics"

    def __init__(self, parent: tk.Misc, context: ws.ProjectContext, shell: Any) -> None:
        super().__init__(parent, context, shell)
        import app as legacy_app

        self.editor = legacy_app.Editor(self.root, parent=self, context=self.ctx, shell=self.shell, embedded=True)
        if self.ctx.lyrics_file and Path(self.ctx.lyrics_file).is_file():
            self.after(60, lambda: self.editor.open_file(self.ctx.lyrics_file))

    def can_close(self) -> bool:
        if not self.editor.changed():
            return True
        return bool(messagebox.askyesno("退出", "歌词编辑稿尚未保存，放弃修改并退出？", parent=self.root))


# =============================================================================
# Step 4: Character-Level Timing & RhythmicaLyrics (Stage 4)
# =============================================================================

class TimingStep(BaseStepPanel):
    step_id = "timing"

    def __init__(self, parent: tk.Misc, context: ws.ProjectContext, shell: Any) -> None:
        super().__init__(parent, context, shell)
        p = self._p
        page = _scrollable_page(self)
        wrap = ttk.Frame(page, style="TFrame", padding=p(14))
        wrap.pack(fill="both", expand=True)

        c1, b1 = _card(wrap, "① RhythmicaLyrics 联动打轴闭环", "导出打轴正文 → 启动 RhythmicaLyrics → 完成后回载并自动恢复打轴前异读注音")
        c1.pack(fill="x", pady=(0, p(10)))

        self.summary_var = tk.StringVar()
        ttk.Label(b1, textvariable=self.summary_var, style="SurfacePath.TLabel").pack(anchor="w", pady=(0, p(8)))

        row = ttk.Frame(b1, style="Surface.TFrame")
        row.pack(fill="x")
        ttk.Button(row, text="从当前歌词送至 RhythmicaLyrics…", style="Accent.TButton", command=self._send_rl).pack(
            side="left", padx=(0, p(8))
        )
        ttk.Button(row, text="导入打轴完成的 LRC…", style="Soft.TButton", command=self._import_timed_lrc).pack(
            side="left", padx=(0, p(6))
        )
        ttk.Button(row, text="在歌词页恢复打轴前注音 →", style="Compact.TButton", command=self._open_relink).pack(
            side="left"
        )

        ExtensionSlot(
            wrap,
            slot_id="timing.auto_align",
            title="AI 自动逐字打轴扩展区（CTC Forced Alignment 初稿 + 轻量化微调）",
            description="后续 GPT 可直接复用 models/model.int8.onnx (kaiwa-kana-ctc) 实现帧级强制对齐自动导出逐字 LRC 初稿，并在本区域挂载波形微调组件。",
            ctx_keys=("source_audio", "vocals_audio", "lyrics_file", "timed_lrc", "reference_json"),
            shell=self.shell,
            context=self.ctx,
        ).pack(fill="x")

        self.ctx.subscribe("context.changed", lambda _p: self.after_idle(self.refresh))
        self.refresh()

    def _send_rl(self) -> None:
        lyrics_step = self.shell.get_step("lyrics")
        if lyrics_step is not None and hasattr(lyrics_step, "editor"):
            lyrics_step.editor.send()
        else:
            self.shell.go_to("lyrics")

    def _import_timed_lrc(self) -> None:
        f = filedialog.askopenfilename(
            parent=self.root,
            initialdir=str(self.ctx.working_dir()),
            title="选择已完成逐字打轴的 LRC",
            filetypes=[("LRC 歌词", "*.lrc"), ("全部", "*.*")],
        )
        if not f:
            return
        self.ctx.update(timed_lrc=str(Path(f).resolve()))
        self.shell.set_status(f"已绑定打轴 LRC：{Path(f).name}（步骤 6 MAD 剪辑将自动读取歌词锚点）", "ok")

    def _open_relink(self) -> None:
        self.shell.go_to("lyrics")
        lyrics_step = self.shell.get_step("lyrics")
        if lyrics_step is not None and self.ctx.timed_lrc and Path(self.ctx.timed_lrc).is_file():
            lyrics_step.editor.open_file(self.ctx.timed_lrc)

    def refresh(self) -> None:
        rl_path = self.ctx.tool_path("rhythmica_lyrics")
        parts = [
            f"RhythmicaLyrics：{'已就绪' if rl_path else '未配置（可在步骤 1 指定）'}",
            f"当前歌词：{Path(self.ctx.lyrics_file).name if self.ctx.lyrics_file else '未打开'}",
            f"打轴成品：{Path(self.ctx.timed_lrc).name if self.ctx.timed_lrc else '未绑定'}",
        ]
        self.summary_var.set("  ·  ".join(parts))


# =============================================================================
# Step 5: NicoKara Maker 3 & Subtitle Styling (Stage 5)
# =============================================================================

class NicoKaraStep(BaseStepPanel):
    step_id = "nicokara"

    def __init__(self, parent: tk.Misc, context: ws.ProjectContext, shell: Any) -> None:
        super().__init__(parent, context, shell)
        p = self._p
        page = _scrollable_page(self)
        wrap = ttk.Frame(page, style="TFrame", padding=p(14))
        wrap.pack(fill="both", expand=True)

        c1, b1 = _card(wrap, "① NicoKara Maker 3 工程样式与提示点", "已接入字体/渐变预设编辑、自定义 ● 提示点 TTF 生成与像素级宽校验")
        c1.pack(fill="x", pady=(0, p(10)))

        self.n3_var = tk.StringVar()
        ttk.Label(b1, textvariable=self.n3_var, style="SurfacePath.TLabel").pack(anchor="w", pady=(0, p(8)))

        row = ttk.Frame(b1, style="Surface.TFrame")
        row.pack(fill="x")
        ttk.Button(row, text="关联 .n3proj 模板…", style="Soft.TButton", command=self._pick_n3).pack(side="left", padx=(0, p(6)))
        ttk.Button(row, text="编辑渐变与字体预设…", style="Accent.TButton", command=self._open_styles).pack(
            side="left", padx=(0, p(6))
        )
        ttk.Button(row, text="生成自定义提示点 (●) 字体…", style="Compact.TButton", command=self._open_cue).pack(
            side="left", padx=(0, p(6))
        )
        ttk.Button(row, text="回到歌词页做超宽检查 →", style="Compact.TButton", command=lambda: self.shell.go_to("lyrics")).pack(
            side="right"
        )

        ExtensionSlot(
            wrap,
            slot_id="nicokara.studio_bridge",
            title="字幕工程与 AE/ASS 桥接扩展区",
            description="后续 GPT 可在此扩展：从零生成 .n3proj、标准卡拉 OK ASS 导出、双语/多角色配色、以及直通阶段 6 AE 工程的字幕图层脚本。",
            ctx_keys=("nicokara_project", "timed_lrc", "cue_font_file", "extras['nicokara']"),
            shell=self.shell,
            context=self.ctx,
        ).pack(fill="x")

        self.ctx.subscribe("context.changed", lambda _p: self.after_idle(self.refresh))
        self.refresh()

    def _pick_n3(self) -> None:
        f = filedialog.askopenfilename(
            parent=self.root,
            initialdir=str(self.ctx.working_dir()),
            filetypes=[("NicoKara Maker 3 工程", "*.n3proj")],
        )
        if f:
            self.ctx.update(nicokara_project=str(Path(f).resolve()))

    def _open_styles(self) -> None:
        import styles

        n3 = Path(self.ctx.nicokara_project) if self.ctx.nicokara_project else None
        styles.show_dialog(self.root, n3)

    def _open_cue(self) -> None:
        import cue

        cue.show_dialog(self.root)

    def refresh(self) -> None:
        if self.ctx.nicokara_project and Path(self.ctx.nicokara_project).is_file():
            self.n3_var.set(f"已关联模板：{self.ctx.nicokara_project}")
        else:
            self.n3_var.set("尚未关联 .n3proj 模板（仍可随时打开样式编辑或生成提示点字体）。")


# =============================================================================
# Step 6: Lightweight MAD NLE Editor (Stage 6 - Core Focus!)
# =============================================================================

class MadStep(BaseStepPanel):
    step_id = "mad"

    def __init__(self, parent: tk.Misc, context: ws.ProjectContext, shell: Any) -> None:
        super().__init__(parent, context, shell)
        from editor_view import MadEditorView

        self.editor = MadEditorView(self, context=self.ctx, shell=self.shell)
        self.editor.pack(fill="both", expand=True)

    def on_leave(self) -> bool:
        self.editor.stop_play()
        return True

    def can_close(self) -> bool:
        self.editor.stop_play()
        if not self.editor.session.dirty:
            return True
        return bool(messagebox.askyesno("退出", "MAD 剪辑工程有未保存修改，放弃修改并退出？", parent=self.root))

    def cleanup(self) -> None:
        self.editor.cleanup()


# =============================================================================
# Step 7: Delivery, Multi-NLE Exports & Packaging Hub (Stage 7)
# =============================================================================

class ExportStep(BaseStepPanel):
    step_id = "export"

    def __init__(self, parent: tk.Misc, context: ws.ProjectContext, shell: Any) -> None:
        super().__init__(parent, context, shell)
        p = self._p
        page = _scrollable_page(self)
        wrap = ttk.Frame(page, style="TFrame", padding=p(14))
        wrap.pack(fill="both", expand=True)

        c1, b1 = _card(wrap, "① 全流程交付清单与一键跨软件导出", "汇总所有已生成产物，支持一键批量导出 PR / AE / 达芬奇 / AU / EDL")
        c1.pack(fill="x", pady=(0, p(10)))

        self.tree = ttk.Treeview(b1, columns=("kind", "status", "path"), show="headings", height=8)
        self.tree.heading("kind", text="产物类型")
        self.tree.heading("status", text="状态")
        self.tree.heading("path", text="路径")
        self.tree.column("kind", width=p(180), anchor="w")
        self.tree.column("status", width=p(80), anchor="center")
        self.tree.column("path", width=p(540), anchor="w")
        self.tree.pack(fill="x", pady=(0, p(8)))

        btns = ttk.Frame(b1, style="Surface.TFrame")
        btns.pack(fill="x")
        ttk.Button(btns, text="一键导出全套 NLE 工程 (PR/AE/达芬奇/AU/EDL)", style="Accent.TButton", command=self._batch_export_all).pack(
            side="left", padx=(0, p(8))
        )
        ttk.Button(btns, text="复制工程 JSON 摘要给 Agent", style="Soft.TButton", command=self._copy_agent_summary).pack(
            side="left", padx=(0, p(6))
        )
        ttk.Button(btns, text="打开导出目录", style="Compact.TButton", command=self._open_export_dir).pack(side="right")

        ExtensionSlot(
            wrap,
            slot_id="export.mux_and_package",
            title="成品混流与质检扩展区（On Vocal / Off Vocal / 和声版无损封装）",
            description="后续 GPT 可在此接入 FFmpeg 批量多版本混流（FLAC/AAC）、音画时长偏差校验、以及成片快速试看与打包检查。",
            ctx_keys=("export_dir", "exports", "instrumental_audio", "source_audio", "chorus_audio"),
            shell=self.shell,
            context=self.ctx,
        ).pack(fill="x")

        self.ctx.subscribe("context.changed", lambda _p: self.after_idle(self.refresh))
        self.refresh()

    def _batch_export_all(self) -> None:
        import interchange
        import project_ir as ir

        mad_path = self.ctx.mad_project_file
        if not mad_path or not Path(mad_path).is_file():
            messagebox.showinfo("提示", "请先在「⑥ MAD 剪辑」中生成或打开一个 MAD 工程。", parent=self.root)
            return
        sess = ir.TimelineSession.load(mad_path)
        out_dir = Path(self.ctx.export_dir) if self.ctx.export_dir else sess.path.parent / "exports"
        res = interchange.export_targets(sess.project, out_dir, list(interchange.EXPORT_TARGETS.keys()))
        merged = dict(self.ctx.exports)
        merged.update(res)
        self.ctx.update(export_dir=str(out_dir.resolve()), exports=merged)
        self.shell.set_status(f"已批量导出 {len(res)} 份跨软件工程到 {out_dir}", "ok")
        self.refresh()
        os.startfile(str(out_dir))

    def _copy_agent_summary(self) -> None:
        payload = json.dumps(self.ctx.to_dict(), ensure_ascii=False, indent=2)
        self.root.clipboard_clear()
        self.root.clipboard_append(payload)
        self.shell.set_status("已将当前单曲工程 JSON 上下文复制到剪贴板。", "ok")

    def _open_export_dir(self) -> None:
        target = Path(self.ctx.export_dir) if self.ctx.export_dir else self.ctx.working_dir()
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))

    def refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        rows = [
            ("单曲工程清单", str(self.ctx.project_file) if self.ctx.project_file else ""),
            ("歌词编辑稿", self.ctx.lyrics_file),
            ("逐字打轴 LRC", self.ctx.timed_lrc),
            ("纯伴奏 WAV", self.ctx.instrumental_audio),
            ("分离人声 WAV", self.ctx.vocals_audio),
            ("NicoKara 模板", self.ctx.nicokara_project),
            ("MAD 统一工程 (IR)", self.ctx.mad_project_file),
        ]
        for k, v in self.ctx.exports.items():
            rows.append((f"导出 · {k}", v))
        for label, path in rows:
            ok = bool(path and Path(path).exists())
            self.tree.insert("", "end", values=(label, "就绪" if ok else "未生成", path or "—"))


def default_step_specs() -> list[StepSpec]:
    return [
        StepSpec("project", 1, "工程与环境", "① 工程", "单曲工程目录、环境检测与 Agent CLI", "阶段 1", ProjectEnvStep),
        StepSpec("audio", 2, "音频分离与对齐", "② 音频", "UVR 分离、波形自动对齐、LUFS 匹配与 AU 联动", "阶段 2", AudioPrepStep),
        StepSpec("lyrics", 3, "歌词与注音", "③ 歌词", "清洗、振假名/罗马音、维基人名/听音核对、自动换行", "阶段 3", LyricsStep),
        StepSpec("timing", 4, "逐字打轴", "④ 打轴", "RhythmicaLyrics 联动与异读回溯（预留 AI 自动对齐槽位）", "阶段 4", TimingStep),
        StepSpec("nicokara", 5, "字幕与 NicoKara", "⑤ 字幕", "NicoKara 3 预设编辑、自定义提示点字体与宽检查", "阶段 5", NicoKaraStep),
        StepSpec("mad", 6, "MAD 轻剪辑工作台", "⑥ MAD 剪辑", "轻量化多轨剪辑器 · PR/AE/达芬奇/AU 互通 · Agent 协同", "阶段 6", MadStep),
        StepSpec("export", 7, "导出与交付", "⑦ 导出", "全流程产物清单与一键跨 NLE 批量导出", "阶段 7", ExportStep),
    ]
