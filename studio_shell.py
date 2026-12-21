"""Unified Utatsumugi (歌紡ぎ) Workflow Shell (7-step stepper, shared context, GPT extension slots)."""
from __future__ import annotations

from pathlib import Path
import sys
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import traceback
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor"), str(ROOT / "audio_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tkinterdnd2 import COPY, DND_FILES, REFUSE_DROP, TkinterDnD

import lyric_files
import ui_theme
import workflow_state as ws
import workflow_steps as steps_mod


class StudioShell:
    """Main desktop shell coordinating steps 1-7, shared ProjectContext, and GPT ExtensionSlots."""

    def __init__(self, root: tk.Tk, initial_step: str = "lyrics") -> None:
        self.root = root
        self.ctx = ws.ProjectContext()
        self._specs: list[steps_mod.StepSpec] = []
        self._spec_map: dict[str, steps_mod.StepSpec] = {}
        self._mounted: dict[str, steps_mod.BaseStepPanel] = {}
        self._step_buttons: dict[str, ttk.Button] = {}
        self._slot_widgets: dict[str, steps_mod.ExtensionSlot] = {}
        self._slot_factories: dict[str, Callable[[tk.Misc, ws.ProjectContext, "StudioShell"], tk.Widget]] = {}
        self.current_step_id: str | None = None

        root.title("歌紡ぎ (Utatsumugi)  ·  自动 MAD 与卡拉OK工作站")
        ui_theme.apply_theme(root)
        ui_theme.fit_window(root, 1340, 860, 1020, 620)

        self.project_badge_var = tk.StringVar(value="快捷模式 · 未绑定工程")
        self.step_subtitle_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="支持拖入歌词、音频、.n3proj、mad_project.json、PR XML / 达芬奇 FCPXML / AU SESX。")

        for spec in steps_mod.default_step_specs():
            self._specs.append(spec)
            self._spec_map[spec.step_id] = spec

        self._build_chrome()
        self.ctx.subscribe("context.changed", lambda _p: self.root.after_idle(self._refresh_chrome))
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        if hasattr(root, "TkdndVersion"):
            root.drop_target_register(DND_FILES)
            root.dnd_bind("<<Drop>>", self._on_drop)

        self.go_to(initial_step if initial_step in self._spec_map else self._specs[0].step_id)

    def _p(self, v: float) -> int:
        return ui_theme.px(self.root, v)

    # ------------------------------------------------------------------ Chrome UI
    def _build_chrome(self) -> None:
        p = self._p
        outer = ttk.Frame(self.root, style="TFrame")
        outer.pack(fill="both", expand=True)

        # 1. Top Studio Header Bar
        header = ttk.Frame(outer, style="Surface.TFrame", padding=(p(14), p(8)))
        header.pack(fill="x")

        ttk.Label(header, text="歌紡ぎ · Utatsumugi", style="Title.TLabel").pack(side="left")
        ttk.Frame(header, style="Divider.TFrame", width=1, height=p(18)).pack(side="left", padx=(p(10), p(10)))
        ttk.Label(header, textvariable=self.step_subtitle_var, style="SurfaceMuted.TLabel").pack(side="left")

        right = ttk.Frame(header, style="Surface.TFrame")
        right.pack(side="right")
        ttk.Label(right, textvariable=self.project_badge_var, style="PillInfo.TLabel").pack(side="left", padx=(0, p(8)))
        ttk.Button(right, text="切换 / 新建工程", style="Compact.TButton", command=self._quick_open_project).pack(side="left")

        ttk.Frame(outer, style="Divider.TFrame", height=1).pack(fill="x")

        # 2. Horizontal 7-Step Workflow Stepper Bar
        self.stepper = ttk.Frame(outer, style="Subtle.TFrame", padding=(p(12), p(6)))
        self.stepper.pack(fill="x")
        self._rebuild_stepper()

        ttk.Frame(outer, style="Divider.TFrame", height=1).pack(fill="x")

        # 3. Bottom Global Navigation & Status Bar (packed before central host)
        ttk.Frame(outer, style="Divider.TFrame", height=1).pack(side="bottom", fill="x")
        footer = ttk.Frame(outer, style="Surface.TFrame", padding=(p(12), p(6)))
        footer.pack(side="bottom", fill="x")

        self.status_dot = ttk.Label(footer, image=ui_theme.icon(self.root, "dot_info", "dot"), style="Surface.TLabel")
        self.status_dot.pack(side="left", padx=(0, p(6)))
        self.status_label = ttk.Label(footer, textvariable=self.status_var, style="SurfacePath.TLabel")
        self.status_label.pack(side="left", fill="x", expand=True)

        nav = ttk.Frame(footer, style="Surface.TFrame")
        nav.pack(side="right", padx=(p(10), 0))
        self.prev_btn = ttk.Button(nav, text="← 上一步", style="Compact.TButton", command=self.go_prev)
        self.prev_btn.pack(side="left", padx=(0, p(6)))
        self.next_btn = ttk.Button(nav, text="下一步 →", style="Soft.TButton", command=self.go_next)
        self.next_btn.pack(side="left")

        # 4. Central Step Host Container
        self.host = ttk.Frame(outer, style="TFrame")
        self.host.pack(fill="both", expand=True)

    def _rebuild_stepper(self) -> None:
        p = self._p
        for child in self.stepper.winfo_children():
            child.destroy()
        self._step_buttons.clear()
        for idx, spec in enumerate(self._specs):
            btn = ttk.Button(
                self.stepper,
                text=spec.short_title,
                style="Step.TButton",
                command=lambda sid=spec.step_id: self.go_to(sid),
                compound="left",
                image=ui_theme.icon(self.root, "dot_info", "dot"),
            )
            btn.pack(side="left", padx=(0, p(4)))
            ui_theme.Tooltip(btn, f"{spec.title}（{spec.stage_tag}）\n{spec.subtitle}")
            self._step_buttons[spec.step_id] = btn
            if idx < len(self._specs) - 1:
                ttk.Label(self.stepper, text="›", style="SubtleMuted.TLabel").pack(side="left", padx=(0, p(4)))

    # ------------------------------------------------------------------ Public Extension APIs (for GPT!)
    def register_step(self, spec: steps_mod.StepSpec, index: int | None = None) -> None:
        """Dynamically add or replace a workflow step in the Studio stepper."""
        if spec.step_id in self._spec_map:
            self._specs = [spec if s.step_id == spec.step_id else s for s in self._specs]
            old = self._mounted.pop(spec.step_id, None)
            if old is not None:
                old.cleanup()
                old.destroy()
        elif index is None or index >= len(self._specs):
            self._specs.append(spec)
        else:
            self._specs.insert(max(0, index), spec)
        self._spec_map[spec.step_id] = spec
        self._rebuild_stepper()
        self._refresh_chrome()

    def register_slot_widget(
        self,
        slot_id: str,
        factory: Callable[[tk.Misc, ws.ProjectContext, "StudioShell"], tk.Widget],
    ) -> None:
        """Plug a concrete GPT feature widget into any named ExtensionSlot."""
        self._slot_factories[slot_id] = factory
        existing = self._slot_widgets.get(slot_id)
        if existing is not None and existing.winfo_exists():
            existing.mount_widget(factory)

    def _attach_slot(self, slot: steps_mod.ExtensionSlot) -> None:
        self._slot_widgets[slot.slot_id] = slot
        factory = self._slot_factories.get(slot.slot_id)
        if factory is not None:
            slot.mount_widget(factory)

    def get_step(self, step_id: str) -> steps_mod.BaseStepPanel | None:
        return self._mounted.get(step_id)

    # ------------------------------------------------------------------ Navigation
    def go_to(self, step_id: str, payload: Any = None) -> None:
        if step_id not in self._spec_map:
            raise KeyError(f"Unknown workflow step: {step_id}")
        if self.current_step_id == step_id and step_id in self._mounted:
            self._mounted[step_id].on_enter(payload)
            return

        if self.current_step_id and self.current_step_id in self._mounted:
            cur = self._mounted[self.current_step_id]
            if not cur.on_leave():
                return
            cur.pack_forget()

        panel = self._mounted.get(step_id)
        if panel is None:
            spec = self._spec_map[step_id]
            panel = spec.factory(self.host, self.ctx, self)
            self._mounted[step_id] = panel

        panel.pack(fill="both", expand=True)
        self.current_step_id = step_id
        panel.on_enter(payload)
        self._refresh_chrome()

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

    def _refresh_chrome(self) -> None:
        if self.ctx.project_file:
            self.project_badge_var.set(f"工程：{self.ctx.song_title}")
        else:
            self.project_badge_var.set("快捷模式 · 未绑定工程")

        readiness = self.ctx.step_readiness()
        dot_map = {"ok": "dot_ok", "info": "dot_info", "warn": "dot_warn", "error": "dot_err", "muted": "dot_info"}
        for spec in self._specs:
            btn = self._step_buttons.get(spec.step_id)
            if btn is None:
                continue
            tone, _ = readiness.get(spec.step_id, ("muted", ""))
            is_active = spec.step_id == self.current_step_id
            btn.configure(
                style="StepActive.TButton" if is_active else "Step.TButton",
                image=ui_theme.icon(self.root, dot_map.get(tone, "dot_info"), "dot"),
            )

        if self.current_step_id in self._spec_map:
            spec = self._spec_map[self.current_step_id]
            self.step_subtitle_var.set(f"{spec.title}  ·  {spec.subtitle}")
            ids = [s.step_id for s in self._specs]
            idx = ids.index(self.current_step_id)
            self.prev_btn.configure(state="normal" if idx > 0 else "disabled")
            self.next_btn.configure(state="normal" if idx + 1 < len(ids) else "disabled")

    def set_status(self, message: str, tone: str = "info") -> None:
        self.status_var.set(message)
        icon_map = {
            "info": ("dot_info", "SurfacePath.TLabel"),
            "ok": ("dot_ok", "SurfaceOk.TLabel"),
            "warn": ("dot_warn", "SurfaceWarn.TLabel"),
            "error": ("dot_err", "SurfaceErr.TLabel"),
        }
        dot, style_name = icon_map.get(tone, ("dot_info", "SurfacePath.TLabel"))
        self.status_dot.configure(image=ui_theme.icon(self.root, dot, "dot"))
        self.status_label.configure(style=style_name)

    # ------------------------------------------------------------------ Drag & Drop / Argv Router
    def _quick_open_project(self) -> None:
        self.go_to("project")

    def _on_drop(self, event) -> str:
        paths = self.root.tk.splitlist(event.data)
        if not paths:
            return REFUSE_DROP
        self.root.after_idle(self.import_paths, paths)
        return COPY

    def import_paths(self, raw_paths: list[str] | tuple[str, ...]) -> None:
        paths = [Path(p).resolve() for p in raw_paths if p]
        if not paths:
            return
        first = paths[0]
        suf = first.suffix.lower()

        if first.is_dir() or first.name in (ws.PROJECT_FILENAME, *ws.LEGACY_PROJECT_FILENAMES):
            self.ctx.open_project(first)
            self.go_to("project")
            self.set_status(f"已打开工程：{self.ctx.song_title}", "ok")
            return

        if suf in (".json", ".xml", ".fcpxml", ".sesx"):
            self.go_to("mad")
            mad_step = self.get_step("mad")
            if mad_step is not None and hasattr(mad_step, "editor"):
                mad_step.editor.open_project_file(first)
            return

        if suf == ".n3proj":
            self.ctx.update(nicokara_project=str(first))
            self.go_to("lyrics")
            lyr = self.get_step("lyrics")
            if lyr is not None and hasattr(lyr, "editor"):
                lyr.editor.open_project(first)
            return

        if suf in ws.AUDIO_EXTS:
            self.ctx.update(source_audio=str(first))
            self.go_to("audio")
            self.set_status(f"已绑定原唱音频：{first.name}", "ok")
            return

        if suf in ws.VIDEO_EXTS:
            vids = list(dict.fromkeys([*self.ctx.mad_videos, *(str(p) for p in paths if p.suffix.lower() in ws.VIDEO_EXTS)]))
            self.ctx.update(mad_videos=vids)
            self.go_to("mad")
            self.set_status(f"已将 {len(vids)} 份视频素材加入 MAD 工程上下文。", "ok")
            return

        if any(p.suffix.lower() in lyric_files.EXTENSIONS for p in paths):
            self.go_to("lyrics")
            lyr = self.get_step("lyrics")
            if lyr is not None and hasattr(lyr, "editor"):
                lyr.editor.import_paths([str(p) for p in paths])
            return

        self.set_status(f"未识别的文件类型：{first.name}", "warn")

    def close(self) -> None:
        for panel in list(self._mounted.values()):
            if not panel.can_close():
                return
        for panel in list(self._mounted.values()):
            try:
                panel.cleanup()
            except Exception:
                pass
        self.root.destroy()


def run(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    initial_step = "lyrics"
    files: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--step" and i + 1 < len(args):
            initial_step = args[i + 1]
            i += 2
        else:
            files.append(args[i])
            i += 1

    ui_theme.enable_dpi_awareness()
    root = TkinterDnD.Tk()

    def _error(kind, value, tb):
        traceback.print_exception(kind, value, tb)
        messagebox.showerror("操作提示", str(value), parent=root)

    root.report_callback_exception = _error
    shell = StudioShell(root, initial_step=initial_step)
    if files:
        root.after(60, lambda: shell.import_paths(files))
    root.mainloop()


if __name__ == "__main__":
    run()
