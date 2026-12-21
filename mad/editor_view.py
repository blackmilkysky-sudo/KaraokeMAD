"""Clean, lightweight NLE editor widget for Utatsumugi / 歌紡ぎ (Step 6 & standalone mode)."""
from __future__ import annotations

from collections import OrderedDict
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
PARENT = ROOT.parent
for _p in (str(ROOT), str(PARENT), str(PARENT / "audio_vendor"), str(PARENT / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PIL import Image, ImageTk

import audio_tools
import interchange
import project_ir as ir
import ui_theme
import workflow as mad_workflow


class _FrameDecoder:
    """Single-worker async frame decoder with LRU cache and storyboard thumbnail fallback."""

    MAX_CACHE = 96

    def __init__(self, on_frame_ready: Callable[[tuple[str, int], Image.Image], None]) -> None:
        self._on_ready = on_frame_ready
        self._cache: OrderedDict[tuple[str, int], Image.Image] = OrderedDict()
        self._sheet_cache: OrderedDict[str, Image.Image] = OrderedDict()
        self._lock = threading.Lock()
        self._latest_req: tuple[str, int, float] | None = None
        self._event = threading.Event()
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="km-frame-decoder", daemon=True)
        self._thread.start()

    def get_cached(self, video_path: str, frame: int) -> Image.Image | None:
        key = (video_path, frame)
        with self._lock:
            img = self._cache.get(key)
            if img is not None:
                self._cache.move_to_end(key)
                return img
        return None

    def get_storyboard_thumb(self, video_path: str, shot_key: str) -> Image.Image | None:
        """Instant 0ms fallback thumbnail from scanned *_1.jpg storyboard sheets."""
        if not video_path or not shot_key or "-" not in shot_key:
            return None
        try:
            _, k_str = shot_key.split("-", 1)
            k = int(k_str)
            if k < 1:
                return None
            v = Path(video_path)
            sheet_path = v.with_name(f"{v.stem}_{(k - 1) // 80 + 1}.jpg")
            if not sheet_path.is_file():
                return None
            skey = str(sheet_path)
            with self._lock:
                sheet = self._sheet_cache.get(skey)
                if sheet is None:
                    sheet = Image.open(sheet_path).convert("RGB")
                    self._sheet_cache[skey] = sheet
                    while len(self._sheet_cache) > 8:
                        self._sheet_cache.popitem(last=False)
                else:
                    self._sheet_cache.move_to_end(skey)
            u = ((k - 1) % 10) * 128
            v_y = (((k - 1) % 80) // 10) * 88
            return sheet.crop((u, v_y, u + 128, v_y + 72))
        except Exception:
            return None

    def request(self, video_path: str, frame: int, fps: float) -> None:
        if not video_path or not Path(video_path).is_file():
            return
        # Quantize slightly during scrubbing? Keep exact frame for precision.
        if self.get_cached(video_path, frame) is not None:
            return
        with self._lock:
            self._latest_req = (video_path, frame, fps)
        self._event.set()

    def _decode_one(self, video_path: str, frame: int, fps: float) -> Image.Image | None:
        sec = max(0.0, frame / max(1.0, fps))
        w, h = 640, 360
        cmd = [
            audio_tools.FFMPEG,
            "-nostdin",
            "-loglevel",
            "error",
            "-ss",
            f"{sec:.4f}",
            "-i",
            video_path,
            "-frames:v",
            "1",
            "-vf",
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ]
        try:
            raw = subprocess.check_output(cmd, creationflags=audio_tools.FLAGS, timeout=6)
            expected = w * h * 3
            if len(raw) < expected:
                return None
            return Image.frombytes("RGB", (w, h), raw[:expected])
        except Exception:
            return None

    def _run(self) -> None:
        while not self._stop:
            self._event.wait(0.25)
            self._event.clear()
            while not self._stop:
                with self._lock:
                    req = self._latest_req
                    self._latest_req = None
                if req is None:
                    break
                vpath, frame, fps = req
                if self.get_cached(vpath, frame) is not None:
                    continue
                img = self._decode_one(vpath, frame, fps)
                if img is not None:
                    key = (vpath, frame)
                    with self._lock:
                        self._cache[key] = img
                        while len(self._cache) > self.MAX_CACHE:
                            self._cache.popitem(last=False)
                    try:
                        self._on_ready(key, img)
                    except Exception:
                        pass

    def stop(self) -> None:
        self._stop = True
        self._event.set()


class MadEditorView(ttk.Frame):
    """Lightweight, Agent-friendly MAD NLE embedded in Step 6 or run standalone."""

    RULER_H = 24
    MARKER_H = 22
    VIDEO_Y = 50
    VIDEO_H = 54
    AUDIO_Y0 = 112
    AUDIO_H = 44
    HEADER_W = 86

    def __init__(self, parent: tk.Misc, context: Any = None, shell: Any = None) -> None:
        super().__init__(parent, style="TFrame")
        self.root = parent.winfo_toplevel()
        self.ctx = context
        self.shell = shell

        self.session = ir.TimelineSession(ir.new_empty_project("未打开 MAD 工程"))
        self.shot_library: dict[str, dict[str, Any]] = {}
        self.waveforms: dict[str, dict[str, Any]] = {}
        self.selected_clip_id: str | None = None
        self.playhead_frame: int = 0
        self.pps: float = 28.0  # pixels per second on timeline

        self._audio_player = audio_tools.AudioPlaybackController()
        self._decoder = _FrameDecoder(self._on_async_frame)
        self._monitor_photo: ImageTk.PhotoImage | None = None
        self._shot_preview_photo: ImageTk.PhotoImage | None = None
        self._last_rendered_key: tuple[str, int] | None = None
        self._drag_mode: str | None = None
        self._drag_clip_id: str | None = None
        self._drag_start_x: float = 0.0
        self._drag_orig_len: int = 0
        self._play_after_id: str | None = None
        self._watch_after_id: str | None = None
        self._external_notice_shown = False

        # StringVars
        self.title_var = tk.StringVar(value="尚未加载 MAD 工程  ·  点击「自动初剪」或「打开 / 导入」开始")
        self.tc_var = tk.StringVar(value="00:00.00  (F0)")
        self.clip_badge_var = tk.StringVar(value="无片段")
        self.lyric_overlay_var = tk.StringVar(value="")
        self.status_var = tk.StringVar(value="快捷键：Space 播放 · ←/→ 逐帧 · S 切割 · M 标记 · Del 删镜 · Ctrl+Z 撤销")
        self.zoom_var = tk.DoubleVar(value=28.0)

        self._build_ui()
        self._bind_shortcuts()
        self._start_watcher()

        if self.ctx is not None:
            self.ctx.subscribe("field.mad_project_file", self._on_context_mad_changed)
            if self.ctx.mad_project_file and Path(self.ctx.mad_project_file).is_file():
                self.after(60, lambda: self.open_project_file(self.ctx.mad_project_file, silent=True))

    def _p(self, v: float) -> int:
        return ui_theme.px(self.root, v)

    # ------------------------------------------------------------------ UI Build
    def _build_ui(self) -> None:
        p = self._p

        # 1. Top Compact Action Bar
        top = ttk.Frame(self, style="Surface.TFrame", padding=(p(12), p(7)))
        top.pack(fill="x")

        ttk.Button(top, text="自动初剪…", style="Accent.TButton", command=self.open_auto_wizard).pack(side="left", padx=(0, p(6)))
        ttk.Button(top, text="打开 / 导入…", style="TButton", command=self.browse_open_project).pack(side="left", padx=(0, p(6)))
        self.save_btn = ttk.Button(top, text="保存", style="Compact.TButton", command=self.save_project)
        self.save_btn.pack(side="left", padx=(0, p(6)))
        self.undo_btn = ttk.Button(top, text="撤销", style="Compact.TButton", command=self.undo, state="disabled")
        self.undo_btn.pack(side="left", padx=(0, p(4)))
        self.redo_btn = ttk.Button(top, text="重做", style="Compact.TButton", command=self.redo, state="disabled")
        self.redo_btn.pack(side="left", padx=(0, p(10)))

        ttk.Frame(top, style="Divider.TFrame", width=1, height=p(18)).pack(side="left", padx=(0, p(10)))
        ttk.Button(top, text="导出工程 (PR/AE/达芬奇/AU)…", style="Soft.TButton", command=self.open_export_dialog).pack(
            side="left", padx=(0, p(6))
        )
        ttk.Button(top, text="发送至 AE", style="Compact.TButton", command=lambda: self.launch_adobe("AE")).pack(
            side="left", padx=(0, p(4))
        )
        ttk.Button(top, text="发送至 PR", style="Compact.TButton", command=lambda: self.launch_adobe("PR")).pack(
            side="left", padx=(0, p(10))
        )

        # Agent live sync indicator on the right
        self.agent_sync_btn = ttk.Button(
            top, text="Agent 同步：正常", style="Ghost.TButton", command=self.reload_external_change
        )
        self.agent_sync_btn.pack(side="right")

        ttk.Label(top, textvariable=self.title_var, style="SurfacePath.TLabel").pack(side="right", padx=(0, p(12)))
        ttk.Frame(self, style="Divider.TFrame", height=1).pack(fill="x")

        # 2. Vertical Paned Main Area (Upper: Monitor + Minimal Inspector | Lower: Timeline)
        vsplit = ttk.Panedwindow(self, orient="vertical")
        vsplit.pack(fill="both", expand=True)

        upper = ttk.Frame(vsplit, style="TFrame", padding=(p(10), p(8), p(10), p(4)))
        lower = ttk.Frame(vsplit, style="TFrame", padding=(p(10), p(4), p(10), p(6)))
        vsplit.add(upper, weight=3)
        vsplit.add(lower, weight=2)

        # Upper horizontal split: Monitor (left) + 3-Tab Minimal Inspector (right)
        hsplit = ttk.Panedwindow(upper, orient="horizontal")
        hsplit.pack(fill="both", expand=True)

        mon_wrap = ttk.Frame(hsplit, style="TFrame")
        side_wrap = ttk.Frame(hsplit, style="TFrame")
        hsplit.add(mon_wrap, weight=3)
        hsplit.add(side_wrap, weight=2)

        # --- Video Monitor ---
        mon_box = ttk.Frame(mon_wrap, style="Dark.TFrame")
        mon_box.pack(fill="both", expand=True)

        mon_head = ttk.Frame(mon_box, style="Dark.TFrame", padding=(p(10), p(4)))
        mon_head.pack(fill="x")
        ttk.Label(mon_head, textvariable=self.clip_badge_var, style="Dark.TLabel").pack(side="left")
        ttk.Label(mon_head, textvariable=self.tc_var, style="DarkMono.TLabel").pack(side="right")

        self.monitor = tk.Canvas(mon_box, bg="#09121F", highlightthickness=0, bd=0, height=p(250))
        self.monitor.pack(fill="both", expand=True, padx=p(6), pady=(0, p(4)))
        self.monitor.bind("<Configure>", lambda _e: self._render_monitor_current(force=True))

        lyric_bar = ttk.Frame(mon_box, style="Dark.TFrame", padding=(p(10), p(3)))
        lyric_bar.pack(fill="x")
        ttk.Label(lyric_bar, textvariable=self.lyric_overlay_var, style="Dark.TLabel", anchor="center").pack(fill="x")

        # --- Minimal Transport & Quick-Cut Bar ---
        trans = ttk.Frame(mon_wrap, style="Surface.TFrame", padding=(p(8), p(6)))
        trans.pack(fill="x", pady=(p(5), 0))
        ttk.Button(trans, text="⏮", width=3, style="Compact.TButton", command=self.prev_cut).pack(side="left", padx=(0, p(3)))
        ttk.Button(trans, text="◀", width=3, style="Compact.TButton", command=lambda: self.step_frames(-1)).pack(
            side="left", padx=(0, p(3))
        )
        self.play_btn = ttk.Button(trans, text="▶ 播放", style="Accent.TButton", command=self.toggle_play)
        self.play_btn.pack(side="left", padx=(0, p(3)))
        ttk.Button(trans, text="▶", width=3, style="Compact.TButton", command=lambda: self.step_frames(1)).pack(
            side="left", padx=(0, p(3))
        )
        ttk.Button(trans, text="⏭", width=3, style="Compact.TButton", command=self.next_cut).pack(side="left", padx=(0, p(10)))

        ttk.Frame(trans, style="Divider.TFrame", width=1, height=p(18)).pack(side="left", padx=(0, p(10)))
        ttk.Button(trans, text="切割 (S)", style="Compact.TButton", command=self.split_at_playhead).pack(
            side="left", padx=(0, p(4))
        )
        ttk.Button(trans, text="删镜", style="Compact.TButton", command=self.delete_selected_clip).pack(
            side="left", padx=(0, p(4))
        )
        ttk.Button(trans, text="+ 标记 (M)", style="Compact.TButton", command=self.add_marker_at_playhead).pack(
            side="left", padx=(0, p(4))
        )

        # --- Right 3-Tab Minimal Inspector ---
        self.sidebar = ttk.Notebook(side_wrap)
        self.sidebar.pack(fill="both", expand=True)

        self._build_clip_tab()
        self._build_shot_tab()
        self._build_audio_tab()

        # --- Lower Timeline Zone ---
        tl_bar = ttk.Frame(lower, style="Subtle.TFrame", padding=(p(10), p(4)))
        tl_bar.pack(fill="x")
        ttk.Label(tl_bar, text="多轨时间轴", style="Section.TLabel").pack(side="left")
        ttk.Label(tl_bar, text="拖拽红线预览 · 拖动片段左右边修剪（按住 Shift 卷动编辑）", style="SubtleMuted.TLabel").pack(
            side="left", padx=(p(10), 0)
        )
        ttk.Label(tl_bar, text="缩放", style="SubtleMuted.TLabel").pack(side="right", padx=(p(6), p(4)))
        zoom = ttk.Scale(tl_bar, from_=8.0, to=120.0, variable=self.zoom_var, command=self._on_zoom, length=p(130))
        zoom.pack(side="right")

        tl_box = ui_theme.FocusBox(lower, bg="#0F1B2D")
        tl_box.pack(fill="both", expand=True, pady=(p(4), 0))
        tl_box.rowconfigure(0, weight=1)
        tl_box.columnconfigure(0, weight=1)

        self.timeline = tk.Canvas(tl_box, bg="#122136", highlightthickness=0, bd=0, height=p(210))
        self.timeline.grid(row=0, column=0, sticky="nsew")
        tl_x = ttk.Scrollbar(tl_box, orient="horizontal", command=self.timeline.xview)
        tl_x.grid(row=1, column=0, sticky="ew")
        tl_y = ttk.Scrollbar(tl_box, orient="vertical", command=self.timeline.yview)
        tl_y.grid(row=0, column=1, sticky="ns")
        self.timeline.configure(xscrollcommand=tl_x.set, yscrollcommand=tl_y.set)

        self.timeline.bind("<Button-1>", self._tl_mouse_down)
        self.timeline.bind("<B1-Motion>", self._tl_mouse_drag)
        self.timeline.bind("<ButtonRelease-1>", self._tl_mouse_up)
        self.timeline.bind("<Double-1>", self._tl_double_click)
        self.timeline.bind("<MouseWheel>", self._tl_wheel)
        self.timeline.bind("<Configure>", lambda _e: self._draw_timeline())

        # Bottom micro status strip
        stat = ttk.Frame(self, style="Subtle.TFrame", padding=(p(12), p(4)))
        stat.pack(fill="x")
        ttk.Label(stat, textvariable=self.status_var, style="InfoBar.TLabel").pack(side="left", fill="x", expand=True)

    def _build_clip_tab(self) -> None:
        p = self._p
        tab = ttk.Frame(self.sidebar, style="Surface.TFrame", padding=p(10))
        self.sidebar.add(tab, text="片段")
        tab.columnconfigure(1, weight=1)

        self.c_meta_var = tk.StringVar(value="在下方时间轴单击任意视频片段以编辑属性。")
        ttk.Label(tab, textvariable=self.c_meta_var, style="SurfaceMuted.TLabel", wraplength=p(300)).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, p(8))
        )

        self.c_effect = tk.StringVar(value="cut")
        self.c_scale = tk.StringVar(value="100")
        self.c_trans_in = tk.StringVar(value="0")
        self.c_lyric = tk.StringVar(value="")
        self.c_note = tk.StringVar(value="")

        ttk.Label(tab, text="效果", style="Surface.TLabel").grid(row=1, column=0, sticky="w", pady=p(4))
        cb = ttk.Combobox(tab, textvariable=self.c_effect, values=list(ir.VALID_EFFECTS), state="readonly", width=16)
        cb.grid(row=1, column=1, sticky="ew", padx=(p(8), 0), pady=p(4))

        ttk.Label(tab, text="缩放 %", style="Surface.TLabel").grid(row=2, column=0, sticky="w", pady=p(4))
        ttk.Entry(tab, textvariable=self.c_scale, width=10).grid(row=2, column=1, sticky="ew", padx=(p(8), 0), pady=p(4))

        ttk.Label(tab, text="入点叠化(帧)", style="Surface.TLabel").grid(row=3, column=0, sticky="w", pady=p(4))
        ttk.Entry(tab, textvariable=self.c_trans_in, width=10).grid(row=3, column=1, sticky="ew", padx=(p(8), 0), pady=p(4))

        ttk.Label(tab, text="歌词锚点", style="Surface.TLabel").grid(row=4, column=0, sticky="w", pady=p(4))
        ttk.Entry(tab, textvariable=self.c_lyric).grid(row=4, column=1, sticky="ew", padx=(p(8), 0), pady=p(4))

        ttk.Label(tab, text="Agent 备注", style="Surface.TLabel").grid(row=5, column=0, sticky="w", pady=p(4))
        ttk.Entry(tab, textvariable=self.c_note).grid(row=5, column=1, sticky="ew", padx=(p(8), 0), pady=p(4))

        ttk.Button(tab, text="应用片段属性", style="Accent.TButton", command=self.apply_clip_inspector).grid(
            row=6, column=0, columnspan=2, sticky="ew", pady=(p(8), p(6))
        )

        row_slip = ttk.Frame(tab, style="Surface.TFrame")
        row_slip.grid(row=7, column=0, columnspan=2, sticky="ew", pady=p(2))
        ttk.Button(row_slip, text="◀ 源帧 -5", style="Compact.TButton", command=lambda: self.slip_selected(-5)).pack(
            side="left", expand=True, fill="x", padx=(0, p(4))
        )
        ttk.Button(row_slip, text="源帧 +5 ▶", style="Compact.TButton", command=lambda: self.slip_selected(5)).pack(
            side="left", expand=True, fill="x"
        )

        row_move = ttk.Frame(tab, style="Surface.TFrame")
        row_move.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(p(4), 0))
        ttk.Button(row_move, text="◀ 片段前移", style="Compact.TButton", command=lambda: self.move_selected(-1)).pack(
            side="left", expand=True, fill="x", padx=(0, p(4))
        )
        ttk.Button(row_move, text="片段后移 ▶", style="Compact.TButton", command=lambda: self.move_selected(1)).pack(
            side="left", expand=True, fill="x"
        )

    def _build_shot_tab(self) -> None:
        p = self._p
        tab = ttk.Frame(self.sidebar, style="Surface.TFrame", padding=p(8))
        self.sidebar.add(tab, text="镜头库")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        top = ttk.Frame(tab, style="Surface.TFrame")
        top.grid(row=0, column=0, sticky="ew", pady=(0, p(6)))
        self.shot_filter_var = tk.StringVar()
        self.shot_filter_var.trace_add("write", lambda *_: self._refresh_shot_list())
        ttk.Label(top, text="筛选", style="SurfaceMuted.TLabel").pack(side="left", padx=(0, p(6)))
        ttk.Entry(top, textvariable=self.shot_filter_var).pack(side="left", fill="x", expand=True)

        box = ui_theme.FocusBox(tab)
        box.grid(row=1, column=0, sticky="nsew")
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        self.shot_tree = ttk.Treeview(box, columns=("shot", "len", "motion"), show="headings", height=7)
        self.shot_tree.heading("shot", text="镜头")
        self.shot_tree.heading("len", text="可用帧")
        self.shot_tree.heading("motion", text="动感")
        self.shot_tree.column("shot", width=p(74), anchor="w")
        self.shot_tree.column("len", width=p(68), anchor="e")
        self.shot_tree.column("motion", width=p(64), anchor="e")
        sy = ttk.Scrollbar(box, orient="vertical", command=self.shot_tree.yview)
        self.shot_tree.configure(yscrollcommand=sy.set)
        self.shot_tree.grid(row=0, column=0, sticky="nsew")
        sy.grid(row=0, column=1, sticky="ns")
        self.shot_tree.bind("<<TreeviewSelect>>", self._on_shot_pick)
        self.shot_tree.bind("<Double-1>", lambda _e: self.replace_with_selected_shot())

        self.shot_thumb_lbl = tk.Label(tab, bg="#0F1B2D", fg="#9CC3F0", text="选中镜头预览缩略图", height=5)
        self.shot_thumb_lbl.grid(row=2, column=0, sticky="ew", pady=(p(6), p(6)))

        btns = ttk.Frame(tab, style="Surface.TFrame")
        btns.grid(row=3, column=0, sticky="ew")
        ttk.Button(btns, text="替换当前片段", style="Accent.TButton", command=self.replace_with_selected_shot).pack(
            side="left", expand=True, fill="x", padx=(0, p(4))
        )
        ttk.Button(btns, text="追加到末尾", style="Compact.TButton", command=self.append_selected_shot).pack(
            side="left", expand=True, fill="x"
        )

    def _build_audio_tab(self) -> None:
        p = self._p
        tab = ttk.Frame(self.sidebar, style="Surface.TFrame", padding=p(8))
        self.sidebar.add(tab, text="音频 / AU")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)

        box = ui_theme.FocusBox(tab)
        box.grid(row=0, column=0, sticky="nsew")
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)

        self.audio_tree = ttk.Treeview(box, columns=("id", "name", "offset", "gain", "lufs"), show="headings", height=5)
        for col, lbl, w, anc in (
            ("id", "轨", p(36), "center"),
            ("name", "名称", p(100), "w"),
            ("offset", "偏移ms", p(62), "e"),
            ("gain", "增益dB", p(58), "e"),
            ("lufs", "LUFS", p(54), "e"),
        ):
            self.audio_tree.heading(col, text=lbl, anchor=anc)
            self.audio_tree.column(col, width=w, minwidth=p(32), anchor=anc)
        self.audio_tree.grid(row=0, column=0, sticky="nsew")
        sy = ttk.Scrollbar(box, orient="vertical", command=self.audio_tree.yview)
        sy.grid(row=0, column=1, sticky="ns")
        self.audio_tree.configure(yscrollcommand=sy.set)

        r1 = ttk.Frame(tab, style="Surface.TFrame")
        r1.grid(row=1, column=0, sticky="ew", pady=(p(6), p(4)))
        ttk.Button(r1, text="+ 添加音轨", style="Compact.TButton", command=self.add_audio_track_dialog).pack(
            side="left", expand=True, fill="x", padx=(0, p(4))
        )
        ttk.Button(r1, text="静音切换", style="Compact.TButton", command=self.toggle_selected_audio_mute).pack(
            side="left", expand=True, fill="x", padx=(0, p(4))
        )
        ttk.Button(r1, text="移出", style="Compact.TButton", command=self.remove_selected_audio_track).pack(
            side="left", expand=True, fill="x"
        )

        r2 = ttk.Frame(tab, style="Surface.TFrame")
        r2.grid(row=2, column=0, sticky="ew", pady=p(2))
        ttk.Button(r2, text="波形自动对齐 (vs A1)", style="Soft.TButton", command=self.align_selected_audio).pack(
            side="left", expand=True, fill="x", padx=(0, p(4))
        )
        ttk.Button(r2, text="LUFS 响度匹配", style="Soft.TButton", command=self.match_selected_audio_lufs).pack(
            side="left", expand=True, fill="x"
        )

        r3 = ttk.Frame(tab, style="Surface.TFrame")
        r3.grid(row=3, column=0, sticky="ew", pady=(p(6), 0))
        ttk.Button(r3, text="导出 AU (.sesx)", style="Compact.TButton", command=self.export_au_quick).pack(
            side="left", expand=True, fill="x", padx=(0, p(4))
        )
        ttk.Button(r3, text="导入 AU 同步", style="Compact.TButton", command=self.import_au_sync).pack(
            side="left", expand=True, fill="x"
        )

    # ------------------------------------------------------------------ Shortcuts
    def _bind_shortcuts(self) -> None:
        def _guard(fn: Callable[[], None]):
            def _handler(_event=None):
                if not self.winfo_ismapped():
                    return
                focus = self.root.focus_get()
                if isinstance(focus, (tk.Entry, ttk.Entry, tk.Text, ttk.Combobox)):
                    return
                fn()
                return "break"

            return _handler

        self.root.bind("<space>", _guard(self.toggle_play), add="+")
        self.root.bind("<Left>", _guard(lambda: self.step_frames(-1)), add="+")
        self.root.bind("<Right>", _guard(lambda: self.step_frames(1)), add="+")
        self.root.bind("<Shift-Left>", _guard(lambda: self.step_frames(-10)), add="+")
        self.root.bind("<Shift-Right>", _guard(lambda: self.step_frames(10)), add="+")
        self.root.bind("<s>", _guard(self.split_at_playhead), add="+")
        self.root.bind("<S>", _guard(self.split_at_playhead), add="+")
        self.root.bind("<m>", _guard(self.add_marker_at_playhead), add="+")
        self.root.bind("<M>", _guard(self.add_marker_at_playhead), add="+")
        self.root.bind("<Delete>", _guard(self.delete_selected_clip), add="+")
        self.root.bind("<Control-z>", _guard(self.undo), add="+")
        self.root.bind("<Control-y>", _guard(self.redo), add="+")

    # ------------------------------------------------------------------ Project Load / Save / Sync
    def _on_context_mad_changed(self, path: str) -> None:
        if path and Path(path).is_file() and (self.session.path is None or Path(path).resolve() != self.session.path):
            self.open_project_file(path, silent=True)

    def open_project_file(self, path: str | Path, silent: bool = False) -> None:
        self.stop_play()
        p = Path(path).resolve(strict=True)
        if p.suffix.lower() == ".json":
            self.session = ir.TimelineSession.load(p)
        else:
            imported = interchange.import_nle(p)
            self.session = ir.TimelineSession.save_import(imported, p.parent)

        self.shot_library = ir.load_shot_library(self.session.project, self.session.path)
        self.selected_clip_id = self.session.video_clips[0]["id"] if self.session.video_clips else None
        self.playhead_frame = 0
        self._external_notice_shown = False

        if self.ctx is not None and self.session.path:
            self.ctx.update(mad_project_file=str(self.session.path))

        self._load_waveforms_async()
        self._refresh_all()
        if not silent:
            self._set_status(f"已载入工程：{p.name}（{len(self.session.video_clips)} 个片段，{len(self.session.audio_tracks)} 条音轨）")

    def browse_open_project(self) -> None:
        init_dir = str(self.ctx.working_dir()) if self.ctx else str(ROOT)
        path = filedialog.askopenfilename(
            parent=self.root,
            initialdir=init_dir,
            title="打开或导入 MAD / NLE 工程",
            filetypes=[
                ("所有支持工程", "*.json *.xml *.fcpxml *.sesx"),
                ("歌紡ぎ (Utatsumugi) 工程", "*.json"),
                ("Premiere / 达芬奇 XML", "*.xml *.fcpxml"),
                ("Adobe Audition 工程", "*.sesx"),
            ],
        )
        if path:
            self.open_project_file(path)

    def save_project(self) -> Path | None:
        target = self.session.path
        if target is None:
            init_dir = str(self.ctx.working_dir()) if self.ctx else str(ROOT)
            chosen = filedialog.asksaveasfilename(
                parent=self.root,
                initialdir=init_dir,
                initialfile="mad_project.json",
                defaultextension=".json",
                filetypes=[("歌紡ぎ (Utatsumugi) MAD 工程", "*.json")],
            )
            if not chosen:
                return None
            target = Path(chosen)
        try:
            saved = self.session.save(target, also_write_legacy=True)
        except (OSError, ValueError) as exc:
            self._set_status(f"未能保存工程：{exc}")
            return None
        if self.ctx is not None:
            self.ctx.update(mad_project_file=str(saved))
        self._refresh_header()
        self._set_status(f"已保存工程：{saved.name}（并同步 timeline.json）")
        return saved

    def _start_watcher(self) -> None:
        def _tick():
            try:
                if not self.winfo_exists():
                    return
                if self.session.has_external_change():
                    if not self.session.dirty:
                        self.session.reload_from_disk()
                        self.shot_library = ir.load_shot_library(self.session.project, self.session.path)
                        self._load_waveforms_async()
                        self._refresh_all()
                        self._set_status("检测到外部 Agent 修改了工程文件，已自动热重载。")
                        self.agent_sync_btn.configure(text="Agent 已同步 ✓", style="Soft.TButton")
                    elif not self._external_notice_shown:
                        self._external_notice_shown = True
                        self.agent_sync_btn.configure(text="Agent 已更新 · 点击刷新", style="Accent.TButton")
                        self._set_status("外部 Agent 修改了磁盘工程，点击右上角「点击刷新」加载最新版本。")
            except Exception:
                pass
            self._watch_after_id = self.after(1200, _tick)

        self._watch_after_id = self.after(1200, _tick)

    def reload_external_change(self) -> None:
        if not self.session.path or not self.session.path.is_file():
            self._set_status("当前尚未绑定磁盘工程文件。")
            return
        if self.session.dirty and not messagebox.askyesno(
            "刷新工程", "当前界面有未保存修改，确定从磁盘重新加载最新工程吗？", parent=self.root
        ):
            return
        self.session.reload_from_disk()
        self.shot_library = ir.load_shot_library(self.session.project, self.session.path)
        self._external_notice_shown = False
        self.agent_sync_btn.configure(text="Agent 同步：正常", style="Ghost.TButton")
        self._load_waveforms_async()
        self._refresh_all()
        self._set_status("已从磁盘重新加载最新工程。")

    # ------------------------------------------------------------------ Waveforms
    def _load_waveforms_async(self) -> None:
        tracks = list(self.session.audio_tracks)
        cache_dir = (self.session.path.parent / ".cache") if self.session.path else None

        def _job():
            for tr in tracks:
                ap = tr.get("path")
                if not ap or not Path(ap).is_file() or ap in self.waveforms:
                    continue
                try:
                    wf = audio_tools.extract_waveform_peaks(ap, bins_per_sec=40, cache_dir=cache_dir)
                    self.waveforms[ap] = wf
                    self.after(0, self._draw_timeline)
                except Exception:
                    pass

        threading.Thread(target=_job, daemon=True).start()

    # ------------------------------------------------------------------ Refresh UI
    def _set_status(self, msg: str) -> None:
        self.status_var.set(msg)
        if self.shell is not None and hasattr(self.shell, "set_status"):
            self.shell.set_status(msg, "info")

    def _refresh_header(self) -> None:
        name = self.session.project.get("name", "未命名")
        mark = " *" if self.session.dirty else ""
        n_clips = len(self.session.video_clips)
        dur = self.session.project.get("duration_sec", 0.0)
        bpm = self.session.project.get("bpm", 120.0)
        self.title_var.set(f"{name}{mark}  ·  {n_clips} 镜头 · {dur:.1f}s · {bpm:.1f} BPM")
        self.undo_btn.configure(state="normal" if self.session.can_undo else "disabled")
        self.redo_btn.configure(state="normal" if self.session.can_redo else "disabled")

    def _refresh_all(self) -> None:
        self._refresh_header()
        self._refresh_clip_inspector()
        self._refresh_shot_list()
        self._refresh_audio_list()
        self._draw_timeline()
        self._render_monitor_current(force=True)

    def _refresh_clip_inspector(self) -> None:
        fps = self.session.fps
        if not self.selected_clip_id:
            self.c_meta_var.set("未选中视频片段。")
            return
        try:
            idx, c = self.session.find_clip(self.selected_clip_id)
        except KeyError:
            self.selected_clip_id = None
            self.c_meta_var.set("未选中视频片段。")
            return
        s_sec = c["start"] / fps
        len_sec = c["length"] / fps
        self.c_meta_var.set(
            f"#{idx + 1} ({c['id']})  镜头 {c['shot']}  ·  时间 {s_sec:.2f}s ~ {s_sec + len_sec:.2f}s "
            f"({c['length']} 帧 / {len_sec:.2f}s)  ·  源入点 F{c['frame']}"
        )
        self.c_effect.set(c.get("effect", "cut"))
        self.c_scale.set(f"{float(c.get('scale', 100.0)):g}")
        self.c_trans_in.set(str(int(c.get("transition_in", 0))))
        self.c_lyric.set(c.get("lyric", ""))
        self.c_note.set(c.get("note", ""))

    def _refresh_shot_list(self) -> None:
        self.shot_tree.delete(*self.shot_tree.get_children())
        q = self.shot_filter_var.get().strip().lower()
        for key, s in self.shot_library.items():
            if q and q not in key.lower():
                continue
            span = int(s["end"]) - int(s["start"])
            self.shot_tree.insert("", "end", iid=key, values=(key, span, f"{float(s.get('motion', 0)):.2f}"))

    def _refresh_audio_list(self) -> None:
        self.audio_tree.delete(*self.audio_tree.get_children())
        for tr in self.session.audio_tracks:
            off_ms = f"{float(tr.get('offset_sec', 0.0)) * 1000:+.0f}"
            gain = f"{float(tr.get('gain_db', 0.0)):+.1f}"
            lufs = f"{tr['lufs']:.1f}" if tr.get("lufs") is not None else "--"
            name = ("[静音] " if tr.get("mute") else "") + str(tr.get("name") or tr["id"])
            self.audio_tree.insert("", "end", iid=tr["id"], values=(tr["id"], name, off_ms, gain, lufs))

    # ------------------------------------------------------------------ Monitor Rendering & Playback
    def _render_monitor_current(self, force: bool = False) -> None:
        fps = self.session.fps
        sec = self.playhead_frame / fps
        self.tc_var.set(ir.format_tc(sec, fps))

        idx, clip = self.session.clip_at_frame(self.playhead_frame)
        if clip is None:
            self.clip_badge_var.set("空白区间")
            self.lyric_overlay_var.set("")
            if force:
                self.monitor.delete("all")
                w = max(120, self.monitor.winfo_width())
                h = max(80, self.monitor.winfo_height())
                self.monitor.create_text(w // 2, h // 2, text="无视频画面", fill="#6C85A3", font=ui_theme.ui_font(self.root, 10))
            return

        self.clip_badge_var.set(f"#{idx + 1} · {clip['id']} · 镜头 {clip['shot']} · {clip['effect']}")
        # Find active lyric marker or clip lyric
        lyric = clip.get("lyric", "")
        if not lyric and self.session.markers:
            for m in reversed(self.session.markers):
                if float(m["time"]) <= sec + 0.05:
                    lyric = m["name"]
                    break
        self.lyric_overlay_var.set(lyric)

        videos = self.session.project["media"]["videos"]
        vpath = videos[clip["source"]]["path"] if 0 <= clip["source"] < len(videos) else ""
        src_frame = int(clip["frame"]) + (self.playhead_frame - int(clip["start"]))
        key = (vpath, src_frame)
        if not force and key == self._last_rendered_key:
            return
        self._last_rendered_key = key

        img = self._decoder.get_cached(vpath, src_frame)
        if img is not None:
            self._paint_monitor_image(img)
        else:
            # Instant storyboard preview while async exact frame decodes
            thumb = self._decoder.get_storyboard_thumb(vpath, clip.get("shot", ""))
            if thumb is not None:
                self._paint_monitor_image(thumb)
            self._decoder.request(vpath, src_frame, fps)

    def _on_async_frame(self, key: tuple[str, int], img: Image.Image) -> None:
        def _apply():
            if not self.winfo_exists():
                return
            if key == self._last_rendered_key:
                self._paint_monitor_image(img)

        self.after(0, _apply)

    def _paint_monitor_image(self, img: Image.Image) -> None:
        cw = max(160, self.monitor.winfo_width())
        ch = max(90, self.monitor.winfo_height())
        iw, ih = img.size
        scale = min(cw / iw, ch / ih)
        tw, th = max(1, int(iw * scale)), max(1, int(ih * scale))
        resized = img.resize((tw, th), Image.Resampling.BILINEAR)
        self._monitor_photo = ImageTk.PhotoImage(resized)
        self.monitor.delete("all")
        self.monitor.create_image(cw // 2, ch // 2, image=self._monitor_photo, anchor="center")

    def toggle_play(self) -> None:
        if self._audio_player.is_playing or self._play_after_id is not None:
            self.stop_play()
        else:
            self.start_play()

    def start_play(self) -> None:
        total_frames = max(1, int(self.session.project.get("duration_frames", 0)))
        if self.playhead_frame >= total_frames - 1:
            self.playhead_frame = 0
        fps = self.session.fps
        start_sec = self.playhead_frame / fps
        total_sec = max(0.2, float(self.session.project.get("duration_sec", total_frames / fps)))
        has_audio = self._audio_player.play_from(start_sec, self.session.audio_tracks, total_sec)
        self._play_wall_fallback = None
        if not has_audio:
            import time

            self._play_wall_fallback = (time.perf_counter(), start_sec)
        self.play_btn.configure(text="⏸ 暂停")
        self._schedule_play_tick()

    def _schedule_play_tick(self) -> None:
        import time

        fps = self.session.fps
        total_frames = max(1, int(self.session.project.get("duration_frames", 1)))
        if self._audio_player.is_playing:
            cur_sec = self._audio_player.current_time()
        elif self._play_wall_fallback is not None:
            t0, s0 = self._play_wall_fallback
            cur_sec = s0 + (time.perf_counter() - t0)
        else:
            self.stop_play()
            return

        new_frame = int(round(cur_sec * fps))
        if new_frame >= total_frames:
            self.playhead_frame = total_frames - 1
            self.stop_play()
            self._render_monitor_current(force=True)
            self._update_playhead_line()
            return

        if new_frame != self.playhead_frame:
            self.playhead_frame = new_frame
            self._render_monitor_current()
            self._update_playhead_line()
        self._play_after_id = self.after(33, self._schedule_play_tick)

    def stop_play(self) -> None:
        if self._play_after_id is not None:
            try:
                self.after_cancel(self._play_after_id)
            except tk.TclError:
                pass
            self._play_after_id = None
        self._audio_player.stop()
        self._play_wall_fallback = None
        if self.winfo_exists():
            self.play_btn.configure(text="▶ 播放")

    def seek_frame(self, frame: int) -> None:
        was_playing = self._play_after_id is not None
        if was_playing:
            self.stop_play()
        total = max(1, int(self.session.project.get("duration_frames", 1)))
        self.playhead_frame = max(0, min(total - 1, int(frame)))
        _, c = self.session.clip_at_frame(self.playhead_frame)
        if c is not None and c["id"] != self.selected_clip_id:
            self.selected_clip_id = c["id"]
            self._refresh_clip_inspector()
            self._draw_timeline()
        else:
            self._update_playhead_line()
        self._render_monitor_current(force=True)
        if was_playing:
            self.start_play()

    def step_frames(self, delta: int) -> None:
        self.seek_frame(self.playhead_frame + delta)

    def prev_cut(self) -> None:
        starts = [int(c["start"]) for c in self.session.video_clips]
        prev = [s for s in starts if s < self.playhead_frame]
        self.seek_frame(prev[-1] if prev else 0)

    def next_cut(self) -> None:
        starts = [int(c["start"]) for c in self.session.video_clips]
        nxt = [s for s in starts if s > self.playhead_frame]
        if nxt:
            self.seek_frame(nxt[0])

    # ------------------------------------------------------------------ Timeline Drawing & Interaction
    def _frame_to_x(self, frame: int) -> float:
        return self.HEADER_W + (frame / self.session.fps) * self.pps

    def _sec_to_x(self, sec: float) -> float:
        return self.HEADER_W + sec * self.pps

    def _x_to_frame(self, canvas_x: float) -> int:
        sec = max(0.0, (canvas_x - self.HEADER_W) / max(1.0, self.pps))
        return int(round(sec * self.session.fps))

    def _on_zoom(self, *_args) -> None:
        self.pps = float(self.zoom_var.get())
        self._draw_timeline()

    def _draw_timeline(self) -> None:
        c = self.timeline
        if not c.winfo_exists():
            return
        c.delete("all")
        dur_sec = max(10.0, float(self.session.project.get("duration_sec", 0.0)) + 2.0)
        n_audio = max(1, len(self.session.audio_tracks))
        total_w = max(c.winfo_width(), int(self._sec_to_x(dur_sec)) + 80)
        total_h = max(c.winfo_height(), self.AUDIO_Y0 + n_audio * (self.AUDIO_H + 6) + 16)
        c.configure(scrollregion=(0, 0, total_w, total_h))

        # Track backgrounds
        c.create_rectangle(0, 0, total_w, self.RULER_H, fill="#0D192B", outline="")
        c.create_rectangle(0, self.RULER_H, total_w, self.VIDEO_Y - 2, fill="#13233A", outline="")
        c.create_rectangle(0, self.VIDEO_Y, total_w, self.VIDEO_Y + self.VIDEO_H, fill="#162842", outline="")

        # Time ruler ticks
        step_sec = 1 if self.pps >= 48 else (2 if self.pps >= 24 else (5 if self.pps >= 12 else 10))
        t = 0
        while t <= int(dur_sec) + step_sec:
            x = self._sec_to_x(t)
            c.create_line(x, 12, x, self.RULER_H, fill="#587495")
            mins, secs = divmod(t, 60)
            c.create_text(x + 3, 10, text=f"{mins:02d}:{secs:02d}", anchor="w", fill="#9BB6D6", font=ui_theme.mono_font(self.root, 8))
            t += step_sec

        # Markers lane
        c.create_text(8, self.RULER_H + self.MARKER_H // 2, text="标记 M1", anchor="w", fill="#7EA6D4", font=ui_theme.ui_font(self.root, 8, "bold"))
        for m in self.session.markers:
            mx = self._sec_to_x(float(m["time"]))
            my = self.RULER_H + self.MARKER_H // 2
            color = "#38BDF8" if m.get("kind") == "lyric" else ("#F59E0B" if m.get("kind") == "beat" else "#34D399")
            c.create_polygon(mx, my - 5, mx + 5, my, mx, my + 5, mx - 5, my, fill=color, outline="", tags=("marker", m["id"]))
            if self.pps >= 20 and m.get("name"):
                c.create_text(mx + 8, my, text=m["name"][:12], anchor="w", fill="#BBD5F3", font=ui_theme.ui_font(self.root, 8))

        # Video Track V1
        c.create_rectangle(0, self.VIDEO_Y, self.HEADER_W, self.VIDEO_Y + self.VIDEO_H, fill="#0D192B", outline="#1F3554")
        c.create_text(8, self.VIDEO_Y + self.VIDEO_H // 2, text="视频 V1", anchor="w", fill="#D7E8FB", font=ui_theme.ui_font(self.root, 8, "bold"))

        for idx, clip in enumerate(self.session.video_clips):
            x0 = self._frame_to_x(int(clip["start"]))
            x1 = self._frame_to_x(int(clip["start"]) + int(clip["length"]))
            is_sel = clip["id"] == self.selected_clip_id
            eff = clip.get("effect", "cut")
            fill = "#2563EB" if is_sel else ("#2A548A" if eff != "cut" else ("#1D416E" if idx % 2 == 0 else "#224B7D"))
            outline = "#93C5FD" if is_sel else "#0D192B"
            c.create_rectangle(
                x0 + 1, self.VIDEO_Y + 3, max(x0 + 3, x1 - 1), self.VIDEO_Y + self.VIDEO_H - 3,
                fill=fill, outline=outline, width=2 if is_sel else 1, tags=("clip", clip["id"])
            )
            if x1 - x0 > 34:
                label = f"#{idx + 1} {clip['shot']}"
                if eff != "cut":
                    label += f" [{eff}]"
                c.create_text(
                    x0 + 6, self.VIDEO_Y + 18, text=label, anchor="w", fill="#F1F7FF",
                    font=ui_theme.ui_font(self.root, 8, "bold" if is_sel else "normal"),
                    tags=("clip", clip["id"]),
                )
            if x1 - x0 > 60 and clip.get("lyric"):
                c.create_text(
                    x0 + 6, self.VIDEO_Y + 38, text=clip["lyric"][:16], anchor="w", fill="#B9D5F7",
                    font=ui_theme.ui_font(self.root, 8), tags=("clip", clip["id"]),
                )

        # Audio Tracks + Waveforms
        for a_idx, tr in enumerate(self.session.audio_tracks):
            y0 = self.AUDIO_Y0 + a_idx * (self.AUDIO_H + 6)
            y1 = y0 + self.AUDIO_H
            mid = (y0 + y1) / 2
            c.create_rectangle(self.HEADER_W, y0, total_w, y1, fill="#112438" if not tr.get("mute") else "#141D2A", outline="#1E3450")
            c.create_rectangle(0, y0, self.HEADER_W, y1, fill="#0D192B", outline="#1F3554")
            lbl = f"{tr['id']} " + ("(静)" if tr.get("mute") else f"{float(tr.get('gain_db', 0)):+.0f}dB")
            c.create_text(6, mid, text=lbl, anchor="w", fill="#7DD3FC" if not tr.get("mute") else "#64748B", font=ui_theme.ui_font(self.root, 8))

            wf = self.waveforms.get(tr.get("path", ""))
            offset_sec = float(tr.get("offset_sec", 0.0))
            src_in_sec = float(tr.get("source_in_sec", 0.0))
            gain_scale = min(1.8, max(0.15, float(10.0 ** (float(tr.get("gain_db", 0.0)) / 20.0))))
            bar_color = "#38BDF8" if a_idx == 0 else "#34D399"
            if tr.get("mute"):
                bar_color = "#475569"

            if wf and wf.get("peaks"):
                peaks = wf["peaks"]
                bps = max(1, int(wf.get("bins_per_sec", 40)))
                start_bin = max(0, int(round(src_in_sec * bps)))
                step = max(1, int(round(bps / max(4.0, self.pps / 2.0))))
                max_amp = (self.AUDIO_H * 0.44)
                for b in range(start_bin, len(peaks), step):
                    t_sec = offset_sec + (b - start_bin) / bps
                    if t_sec < 0:
                        continue
                    x = self._sec_to_x(t_sec)
                    amp = min(1.0, peaks[b] * gain_scale) * max_amp
                    if amp >= 0.8:
                        c.create_line(x, mid - amp, x, mid + amp, fill=bar_color)
            else:
                dur = float(tr.get("duration_sec") or self.session.project.get("duration_sec", 0.0))
                ax0 = max(self.HEADER_W, self._sec_to_x(max(0.0, offset_sec)))
                ax1 = self._sec_to_x(max(0.0, offset_sec) + max(1.0, dur - src_in_sec))
                c.create_rectangle(ax0, y0 + 10, ax1, y1 - 10, fill="#1E3A5F", outline=bar_color)
                c.create_text(ax0 + 8, mid, text=tr.get("name", tr["id"]), anchor="w", fill="#CBE7FF", font=ui_theme.ui_font(self.root, 8))

        self._update_playhead_line()

    def _update_playhead_line(self) -> None:
        c = self.timeline
        if not c.winfo_exists():
            return
        c.delete("playhead")
        x = self._frame_to_x(self.playhead_frame)
        sr = c.cget("scrollregion")
        h = int(sr.split()[3]) if sr else max(200, c.winfo_height())
        c.create_line(x, 0, x, h, fill="#F43F5E", width=2, tags=("playhead",))
        c.create_polygon(x - 6, 0, x + 6, 0, x, 10, fill="#F43F5E", outline="", tags=("playhead",))

    def _tl_mouse_down(self, event) -> None:
        cx = self.timeline.canvasx(event.x)
        cy = self.timeline.canvasy(event.y)
        self._drag_mode = None
        self._drag_clip_id = None
        if cx < self.HEADER_W:
            return

        # Clicking video track: check clip edge trim handles first
        if self.VIDEO_Y <= cy <= self.VIDEO_Y + self.VIDEO_H:
            for clip in self.session.video_clips:
                x0 = self._frame_to_x(int(clip["start"]))
                x1 = self._frame_to_x(int(clip["start"]) + int(clip["length"]))
                if abs(cx - x1) <= 6 and x1 - x0 >= 12:
                    self._drag_mode = "trim_out"
                    self._drag_clip_id = clip["id"]
                    self._drag_start_x = cx
                    self._drag_orig_len = int(clip["length"])
                    self.selected_clip_id = clip["id"]
                    self._refresh_clip_inspector()
                    return
                if abs(cx - x0) <= 6 and x1 - x0 >= 12:
                    self._drag_mode = "trim_in"
                    self._drag_clip_id = clip["id"]
                    self._drag_start_x = cx
                    self._drag_orig_len = int(clip["length"])
                    self.selected_clip_id = clip["id"]
                    self._refresh_clip_inspector()
                    return
                if x0 <= cx <= x1:
                    self.selected_clip_id = clip["id"]
                    self._refresh_clip_inspector()
                    break

        self._drag_mode = "scrub"
        self.seek_frame(self._x_to_frame(cx))

    def _tl_mouse_drag(self, event) -> None:
        cx = self.timeline.canvasx(event.x)
        if self._drag_mode == "scrub":
            self.seek_frame(self._x_to_frame(cx))
        elif self._drag_mode in ("trim_out", "trim_in") and self._drag_clip_id:
            # Visual preview line during edge drag
            self.timeline.delete("trim_guide")
            self.timeline.create_line(cx, self.VIDEO_Y, cx, self.VIDEO_Y + self.VIDEO_H, fill="#FACC15", width=2, tags=("trim_guide",))

    def _tl_mouse_up(self, event) -> None:
        self.timeline.delete("trim_guide")
        if self._drag_mode in ("trim_out", "trim_in") and self._drag_clip_id:
            cx = self.timeline.canvasx(event.x)
            delta_sec = (cx - self._drag_start_x) / max(1.0, self.pps)
            delta_frames = int(round(delta_sec * self.session.fps))
            if abs(delta_frames) >= 1:
                ripple = not bool(event.state & 0x0001)  # Shift = rolling trim (keep total duration)
                try:
                    if self._drag_mode == "trim_out":
                        self.session.apply_op({"op": "trim_clip", "clip_id": self._drag_clip_id, "delta_out": delta_frames, "ripple": ripple})
                    else:
                        self.session.apply_op({"op": "trim_clip", "clip_id": self._drag_clip_id, "delta_in": delta_frames, "ripple": ripple})
                    self._refresh_all()
                    self._set_status(f"已修剪 {self._drag_clip_id}（{'波纹' if ripple else '卷动'} {delta_frames:+d} 帧）")
                except Exception as exc:
                    self._set_status(f"修剪未生效：{exc}")
        self._drag_mode = None
        self._drag_clip_id = None

    def _tl_double_click(self, event) -> None:
        cy = self.timeline.canvasy(event.y)
        cx = self.timeline.canvasx(event.x)
        if self.RULER_H <= cy <= self.VIDEO_Y:
            sec = max(0.0, (cx - self.HEADER_W) / max(1.0, self.pps))
            # Check nearest marker within 10px
            for m in self.session.markers:
                if abs(self._sec_to_x(float(m["time"])) - cx) <= 10:
                    new_name = simpledialog.askstring("编辑标记", "标记文本（留空删除）：", initialvalue=m["name"], parent=self.root)
                    if new_name is None:
                        return
                    if new_name.strip():
                        self.session.apply_op({"op": "update_marker", "marker_id": m["id"], "name": new_name.strip()})
                    else:
                        self.session.apply_op({"op": "delete_marker", "marker_id": m["id"]})
                    self._refresh_all()
                    return
            self.playhead_frame = int(round(sec * self.session.fps))
            self.add_marker_at_playhead()

    def _tl_wheel(self, event) -> None:
        if event.state & 0x0004:  # Ctrl + wheel -> zoom
            factor = 1.15 if event.delta > 0 else 1 / 1.15
            self.pps = max(8.0, min(120.0, self.pps * factor))
            self.zoom_var.set(self.pps)
            self._draw_timeline()
        else:
            self.timeline.xview_scroll(int(-1 * (event.delta / 120) * 3), "units")

    # ------------------------------------------------------------------ Editing Actions
    def undo(self) -> None:
        if self.session.undo():
            self._refresh_all()
            self._set_status("已撤销上一步操作。")

    def redo(self) -> None:
        if self.session.redo():
            self._refresh_all()
            self._set_status("已重做。")

    def split_at_playhead(self) -> None:
        try:
            res = self.session.apply_op({"op": "split_clip", "at_frame": self.playhead_frame})
            self.selected_clip_id = res["right_id"]
            self._refresh_all()
            self._set_status(res["summary"])
        except Exception as exc:
            self._set_status(str(exc))

    def delete_selected_clip(self) -> None:
        if not self.selected_clip_id:
            return
        try:
            res = self.session.apply_op({"op": "delete_clip", "clip_id": self.selected_clip_id, "extend_neighbor": True})
            self.selected_clip_id = self.session.video_clips[0]["id"] if self.session.video_clips else None
            self._refresh_all()
            self._set_status(res["summary"] + "（已延展相邻镜头保持总时长不变）")
        except Exception as exc:
            self._set_status(str(exc))

    def add_marker_at_playhead(self) -> None:
        t = round(self.playhead_frame / self.session.fps, 3)
        name = simpledialog.askstring("添加标记", f"在 {t:.2f}s 添加标记名称：", parent=self.root)
        if name is None or not name.strip():
            return
        res = self.session.apply_op({"op": "add_marker", "time": t, "name": name.strip(), "kind": "cue"})
        self._refresh_all()
        self._set_status(res["summary"])

    def apply_clip_inspector(self) -> None:
        if not self.selected_clip_id:
            return
        try:
            scale = float(self.c_scale.get().strip() or "100")
            trans_in = int(self.c_trans_in.get().strip() or "0")
            res = self.session.apply_op(
                {
                    "op": "set_clip_props",
                    "clip_id": self.selected_clip_id,
                    "effect": self.c_effect.get(),
                    "scale": scale,
                    "transition_in": trans_in,
                    "lyric": self.c_lyric.get(),
                    "note": self.c_note.get(),
                }
            )
            self._refresh_all()
            self._set_status(res["summary"])
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc), parent=self.root)

    def slip_selected(self, delta: int) -> None:
        if not self.selected_clip_id:
            return
        res = self.session.apply_op({"op": "slip_clip", "clip_id": self.selected_clip_id, "delta_frame": delta})
        self._refresh_all()
        self._set_status(res["summary"])

    def move_selected(self, step: int) -> None:
        if not self.selected_clip_id:
            return
        idx, _ = self.session.find_clip(self.selected_clip_id)
        target = max(0, min(len(self.session.video_clips) - 1, idx + step))
        if target == idx:
            return
        res = self.session.apply_op({"op": "move_clip", "clip_id": self.selected_clip_id, "target_index": target})
        self._refresh_all()
        self._set_status(res["summary"])

    # ------------------------------------------------------------------ Shot Bin Actions
    def _on_shot_pick(self, _event=None) -> None:
        sel = self.shot_tree.selection()
        if not sel:
            return
        key = sel[0]
        s = self.shot_library.get(key)
        if not s:
            return
        videos = self.session.project["media"]["videos"]
        src_idx = int(s.get("source", 0))
        vpath = videos[src_idx]["path"] if 0 <= src_idx < len(videos) else ""
        thumb = self._decoder.get_storyboard_thumb(vpath, key)
        if thumb is not None:
            resized = thumb.resize((224, 126), Image.Resampling.BILINEAR)
            self._shot_preview_photo = ImageTk.PhotoImage(resized)
            self.shot_thumb_lbl.configure(image=self._shot_preview_photo, text="")
        else:
            self.shot_thumb_lbl.configure(image="", text=f"镜头 {key}  (F{s['start']}~F{s['end']})")

    def replace_with_selected_shot(self) -> None:
        sel = self.shot_tree.selection()
        if not sel or not self.selected_clip_id:
            messagebox.showinfo("提示", "请先在时间轴选中目标片段，再在镜头库选中要替换的镜头。", parent=self.root)
            return
        res = self.session.apply_op({"op": "replace_shot", "clip_id": self.selected_clip_id, "shot": sel[0]})
        self._refresh_all()
        self._set_status(res["summary"])

    def append_selected_shot(self) -> None:
        sel = self.shot_tree.selection()
        if not sel:
            return
        key = sel[0]
        s = self.shot_library[key]
        span = max(24, min(60, int(s["end"]) - int(s["start"])))
        res = self.session.apply_op(
            {"op": "insert_clip", "shot": key, "source": int(s["source"]), "frame": int(s["start"]), "length": span}
        )
        self.selected_clip_id = res["clip_id"]
        self._refresh_all()
        self._set_status(res["summary"])

    # ------------------------------------------------------------------ Audio & AU Actions
    def _selected_audio_id(self) -> str | None:
        sel = self.audio_tree.selection()
        return sel[0] if sel else (self.session.audio_tracks[-1]["id"] if self.session.audio_tracks else None)

    def add_audio_track_dialog(self) -> None:
        init_dir = str(self.ctx.working_dir()) if self.ctx else str(ROOT)
        path = filedialog.askopenfilename(
            parent=self.root,
            initialdir=init_dir,
            title="添加音频轨道（伴奏 / 人声 / 音效）",
            filetypes=[("音频", "*.wav *.flac *.mp3 *.m4a *.aac *.ogg"), ("全部", "*.*")],
        )
        if not path:
            return
        res = self.session.apply_op({"op": "add_audio_track", "path": path})
        self._load_waveforms_async()
        self._refresh_all()
        self._set_status(res["summary"])

    def toggle_selected_audio_mute(self) -> None:
        aid = self._selected_audio_id()
        if not aid:
            return
        _, tr = self.session.find_audio_track(aid)
        self.session.apply_op({"op": "update_audio_track", "track_id": aid, "mute": not tr.get("mute", False)})
        self._refresh_all()

    def remove_selected_audio_track(self) -> None:
        aid = self._selected_audio_id()
        if not aid:
            return
        self.session.apply_op({"op": "delete_audio_track", "track_id": aid})
        self._refresh_all()

    def align_selected_audio(self) -> None:
        aid = self._selected_audio_id()
        if not aid or len(self.session.audio_tracks) < 2:
            messagebox.showinfo("波形对齐", "请至少添加 2 条音轨，并选中要与 A1 对齐的目标音轨。", parent=self.root)
            return
        ref_id = self.session.audio_tracks[0]["id"]
        if aid == ref_id:
            aid = self.session.audio_tracks[1]["id"]
        self._set_status(f"正在计算 {aid} 相对 {ref_id} 的波形互相关偏移…")

        def _work():
            try:
                res = self.session.apply_op({"op": "align_audio", "ref_track_id": ref_id, "target_track_id": aid})
                self.after(0, lambda: (self._refresh_all(), self._set_status(res["summary"])))
            except Exception as exc:
                self.after(0, lambda: messagebox.showerror("波形对齐失败", str(exc), parent=self.root))

        threading.Thread(target=_work, daemon=True).start()

    def match_selected_audio_lufs(self) -> None:
        aid = self._selected_audio_id()
        if not aid:
            return
        ref_id = self.session.audio_tracks[0]["id"] if len(self.session.audio_tracks) >= 2 and aid != self.session.audio_tracks[0]["id"] else None
        self._set_status(f"正在使用 FFmpeg EBU R128 测量 {aid} 响度并计算安全增益…")

        def _work():
            try:
                res = self.session.apply_op(
                    {"op": "match_loudness", "ref_track_id": ref_id, "target_track_id": aid, "target_lufs": None if ref_id else -14.0}
                )
                self.after(0, lambda: (self._refresh_all(), self._set_status(res["summary"])))
            except Exception as exc:
                self.after(0, lambda: messagebox.showerror("响度匹配失败", str(exc), parent=self.root))

        threading.Thread(target=_work, daemon=True).start()

    def export_au_quick(self) -> None:
        out_dir = self.session.path.parent if self.session.path else (self.ctx.working_dir() if self.ctx else ROOT)
        target = filedialog.asksaveasfilename(
            parent=self.root,
            initialdir=str(out_dir),
            initialfile="MAD_audition.sesx",
            defaultextension=".sesx",
            filetypes=[("Adobe Audition 多轨工程", "*.sesx")],
        )
        if not target:
            return
        saved = interchange.export_audition_sesx(self.session.project, target)
        if self.ctx is not None:
            exports = dict(self.ctx.exports)
            exports["au_sesx"] = str(saved)
            self.ctx.update(exports=exports)
        self._set_status(f"已导出 Audition 多轨工程：{saved.name}（含音轨偏移、LUFS 增益与歌词标记）")

    def import_au_sync(self) -> None:
        init_dir = str(self.session.path.parent) if self.session.path else str(ROOT)
        path = filedialog.askopenfilename(
            parent=self.root,
            initialdir=init_dir,
            title="从 Adobe Audition (.sesx) 同步音轨偏移、增益与标记",
            filetypes=[("Adobe Audition 多轨工程", "*.sesx")],
        )
        if not path:
            return
        merged = interchange.import_audition_sesx(path, base_project=self.session.project)
        self.session._snapshot()
        self.session.project = merged
        self.session._dirty = True
        self._load_waveforms_async()
        self._refresh_all()
        self._set_status(f"已从 {Path(path).name} 同步音轨参数与标记。")

    # ------------------------------------------------------------------ Cross-NLE Export & Launch
    def open_export_dialog(self) -> None:
        p = self._p
        win = tk.Toplevel(self.root)
        ui_theme.setup_toplevel(win, "导出跨软件 NLE 工程", parent=self.root, target_w=520, target_h=380, min_w=460, min_h=330, modal=True)
        body = ttk.Frame(win, style="Surface.TFrame", padding=p(16))
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="选择要导出的剪辑软件工程格式", style="DialogTitle.TLabel").pack(anchor="w")
        ttk.Label(body, text="所有格式均基于当前时间轴、音轨偏移、LUFS 增益与歌词标记生成。", style="SurfaceMuted.TLabel").pack(
            anchor="w", pady=(p(2), p(10))
        )

        checks: dict[str, tk.BooleanVar] = {}
        for key, (label, fname) in interchange.EXPORT_TARGETS.items():
            var = tk.BooleanVar(win, value=key in ("pr_xml", "fcpxml", "au_sesx", "ae_jsx"))
            checks[key] = var
            ttk.Checkbutton(body, text=f"{label}  →  {fname}", variable=var, style="Surface.TCheckbutton").pack(anchor="w", pady=p(3))

        dir_row = ttk.Frame(body, style="Surface.TFrame")
        dir_row.pack(fill="x", pady=(p(10), p(8)))
        default_dir = str(self.session.path.parent) if self.session.path else str(self.ctx.working_dir() if self.ctx else ROOT)
        dir_var = tk.StringVar(win, value=default_dir)
        ttk.Label(dir_row, text="输出目录", style="Surface.TLabel").pack(side="left", padx=(0, p(6)))
        ttk.Entry(dir_row, textvariable=dir_var).pack(side="left", fill="x", expand=True, padx=(0, p(6)))
        ttk.Button(
            dir_row,
            text="浏览",
            style="Compact.TButton",
            command=lambda: dir_var.set(filedialog.askdirectory(parent=win, initialdir=dir_var.get()) or dir_var.get()),
        ).pack(side="right")

        def _do_export():
            picked = [k for k, v in checks.items() if v.get()]
            if not picked:
                return
            out_map = interchange.export_targets(self.session.project, dir_var.get(), picked)
            if self.ctx is not None:
                merged = dict(self.ctx.exports)
                merged.update(out_map)
                self.ctx.update(exports=merged)
            self._set_status(f"已导出 {len(out_map)} 份工程文件到 {dir_var.get()}")
            win.destroy()
            os.startfile(dir_var.get())

        foot = ttk.Frame(body, style="Surface.TFrame")
        foot.pack(fill="x", pady=(p(8), 0))
        ttk.Button(foot, text="导出并打开目录", style="Accent.TButton", command=_do_export).pack(side="right")
        ttk.Button(foot, text="取消", command=win.destroy).pack(side="right", padx=(0, p(8)))

    def launch_adobe(self, target: str) -> None:
        out_dir = self.session.path.parent if self.session.path else (self.ctx.working_dir() if self.ctx else ROOT)
        if target == "AE":
            script = interchange.export_ae_jsx(self.session.project, out_dir / "AE.jsx")
        else:
            _, script = interchange.export_pr_jsx(self.session.project, out_dir / "PR.jsx")

        ae_path_str = self.ctx.tool_path("after_effects") if self.ctx is not None else ""
        if not ae_path_str:
            try:
                from workflow_state import detect_tool_path
                ae_path_str = detect_tool_path("after_effects") or ""
            except Exception:
                ae_path_str = ""
        ae_path = Path(ae_path_str) if ae_path_str else Path()
        if not ae_path_str or not ae_path.is_file():
            chosen = filedialog.askopenfilename(parent=self.root, title="选择 AfterFX.exe", filetypes=[("After Effects", "AfterFX.exe")])
            if not chosen:
                return
            ae_path = Path(chosen)
            if self.ctx is not None:
                self.ctx.set_tool_path("after_effects", str(ae_path))

        running = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq AfterFX.exe"], capture_output=True, creationflags=audio_tools.FLAGS
        ).stdout.lower().count(b"afterfx.exe")
        if not running:
            subprocess.Popen([str(ae_path)])
            self._set_status("正在启动 After Effects，请等 AE 启动完毕后再次点击发送。")
            return
        subprocess.Popen([str(ae_path), "-r", str(script)])
        self._set_status(f"已将 {script.name} 发送至 After Effects。")

    # ------------------------------------------------------------------ Auto-Cut Wizard Modal
    def open_auto_wizard(self) -> None:
        p = self._p
        win = tk.Toplevel(self.root)
        ui_theme.setup_toplevel(win, "自动 MAD 初剪向导", parent=self.root, target_w=680, target_h=450, min_w=560, min_h=390, modal=True)
        body = ttk.Frame(win, style="Surface.TFrame", padding=p(16))
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)

        ttk.Label(body, text="分析音视频并生成可编辑的 MAD 工程", style="DialogTitle.TLabel").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, p(10)))

        vals: dict[str, tk.StringVar] = {}
        init_audio = self.ctx.primary_audio() if self.ctx else ""
        init_lrc = self.ctx.active_lyrics() if self.ctx else ""
        init_videos = "|".join(self.ctx.mad_videos) if (self.ctx and self.ctx.mad_videos) else ""
        init_out = (self.ctx.mad_work_dir if self.ctx and self.ctx.mad_work_dir else "") or (
            str(Path(init_audio).parent / "MAD" / Path(init_audio).stem) if init_audio else ""
        )

        rows = [
            ("audio", "歌曲音频", init_audio),
            ("lyrics", "时间轴 LRC（可选）", init_lrc),
            ("videos", "视频素材（可多选）", init_videos),
            ("output", "MAD 工作目录", init_out),
        ]

        def _pick(k: str) -> None:
            if k == "videos":
                fs = filedialog.askopenfilenames(parent=win, filetypes=[("视频", "*.mp4 *.mkv *.mov *.avi *.webm *.m4v")])
                if fs:
                    vals[k].set("|".join(fs))
            elif k == "output":
                d = filedialog.askdirectory(parent=win)
                if d:
                    vals[k].set(d)
            elif k == "lyrics":
                f = filedialog.askopenfilename(parent=win, filetypes=[("歌词", "*.lrc *.txt")])
                if f:
                    vals[k].set(f)
            else:
                f = filedialog.askopenfilename(parent=win, filetypes=[("歌曲", "*.flac *.wav *.mp3 *.m4a *.aac *.ogg *.mp4")])
                if f:
                    vals[k].set(f)
                    if not vals["output"].get():
                        vals["output"].set(str(Path(f).parent / "MAD" / Path(f).stem))

        for i, (key, lbl, default) in enumerate(rows, 1):
            vals[key] = tk.StringVar(win, value=default)
            ttk.Label(body, text=lbl, style="Surface.TLabel").grid(row=i, column=0, sticky="w", pady=p(4))
            ent = ttk.Entry(body, textvariable=vals[key])
            ent.grid(row=i, column=1, sticky="ew", padx=p(8), pady=p(4))
            ui_theme.bind_path_entry(ent, vals[key])
            ttk.Button(body, text="浏览", style="Compact.TButton", command=lambda k=key: _pick(k)).grid(row=i, column=2, pady=p(4))

        margins = tk.StringVar(win, value="0 0")
        exclude = tk.StringVar(win)
        lock = tk.StringVar(win)
        effects = tk.BooleanVar(win, value=True)
        for i, (lbl, var) in enumerate([("跳过片头 / 片尾（秒）", margins), ("排除镜头 (1-15 2-20)", exclude), ("锁定段落 (3=1-15)", lock)], 5):
            ttk.Label(body, text=lbl, style="Surface.TLabel").grid(row=i, column=0, sticky="w", pady=p(4))
            ttk.Entry(body, textvariable=var).grid(row=i, column=1, columnspan=2, sticky="ew", padx=(p(8), 0), pady=p(4))

        ttk.Checkbutton(body, text="自动加入柔和推拉与焦点过渡", variable=effects, style="Surface.TCheckbutton").grid(
            row=8, column=0, columnspan=3, sticky="w", pady=(p(6), p(8))
        )

        prog_var = tk.StringVar(win, value="准备就绪。完成后将直接在轻剪辑时间轴中打开。")
        ttk.Label(body, textvariable=prog_var, style="SurfaceMuted.TLabel").grid(row=9, column=0, columnspan=3, sticky="w", pady=(0, p(8)))

        ev_q: queue.Queue = queue.Queue()
        run_btn = ttk.Button(body, text="开始分析并生成初剪", style="Accent.TButton")
        run_btn.grid(row=10, column=0, columnspan=3, sticky="ew")

        def _poll():
            if not win.winfo_exists():
                return
            try:
                while True:
                    kind, val = ev_q.get_nowait()
                    if kind == "progress":
                        prog_var.set(str(val))
                    elif kind == "error":
                        run_btn.configure(state="normal")
                        messagebox.showerror("初剪失败", str(val), parent=win)
                    elif kind == "ready":
                        out_dir = Path(val)
                        proj_file = out_dir / "mad_project.json"
                        if not proj_file.is_file():
                            proj_file = out_dir / "timeline.json"
                        if self.ctx is not None:
                            self.ctx.update(
                                mad_videos=vals["videos"].get().split("|"),
                                mad_work_dir=vals["output"].get(),
                                mad_project_file=str(proj_file),
                            )
                        win.destroy()
                        self.open_project_file(proj_file)
                        return
            except queue.Empty:
                pass
            win.after(150, _poll)

        def _start():
            if not all(vals[k].get().strip() for k in ("audio", "videos", "output")):
                messagebox.showinfo("缺少输入", "请选择歌曲、视频素材和工作目录。", parent=win)
                return
            try:
                skip = [float(v) for v in margins.get().split()]
                if len(skip) != 2 or min(skip) < 0:
                    raise ValueError
                locks = dict(pair.split("=") for pair in lock.get().split())
            except ValueError:
                messagebox.showerror("格式错误", "片头/片尾请填两个非负秒数；锁定示例 3=1-15", parent=win)
                return
            job = {
                "audio": vals["audio"].get().strip(),
                "lyrics": vals["lyrics"].get().strip(),
                "videos": [v for v in vals["videos"].get().split("|") if v.strip()],
                "output": vals["output"].get().strip(),
                "skip": skip,
                "shots": locks,
                "effects": effects.get(),
                "exclude": exclude.get().split(),
            }
            run_btn.configure(state="disabled")
            prog_var.set("正在转码与扫描镜头，首次分析长视频可能需要数分钟…")

            def _worker():
                try:
                    out = mad_workflow.build(job, lambda m: ev_q.put(("progress", m)))
                    ev_q.put(("ready", out))
                except Exception as exc:
                    ev_q.put(("error", exc))

            threading.Thread(target=_worker, daemon=True).start()
            _poll()

        run_btn.configure(command=_start)

    def cleanup(self) -> None:
        self.stop_play()
        self._audio_player.cleanup()
        self._decoder.stop()
        if self._watch_after_id is not None:
            try:
                self.after_cancel(self._watch_after_id)
            except tk.TclError:
                pass
