"""Modern minimalist PySide6 MAD NLE Editor for Utatsumugi (歌紡ぎ) — PR/AE/DaVinci/AU interchange + Agent live sync."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
MAD_DIR = ROOT / "mad"
for _p in (str(ROOT), str(MAD_DIR), str(ROOT / "audio_vendor"), str(ROOT / "vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PIL import Image
from PySide6 import QtCore, QtGui, QtWidgets

import audio_tools
import interchange
import nle_launcher
from native_preview import NativePreview, SIZE as NATIVE_MONITOR_SIZE, large_original_paths
import project_ir as ir
from render import preview_layers
import workflow as mad_workflow
from qt_ui.mad_materials import MaterialDialog
import assets
from qt_ui.theme import THEME
from qt_ui.widgets import FrostedMenu, GlassCard, InfoHint, PathField, PillButton, StatusBadge, ToggleSwitch


def _pil_to_qpixmap(img: Image.Image) -> QtGui.QPixmap:
    rgb = img.convert("RGB")
    data = rgb.tobytes("raw", "RGB")
    qimg = QtGui.QImage(data, rgb.width, rgb.height, rgb.width * 3, QtGui.QImage.Format.Format_RGB888)
    return QtGui.QPixmap.fromImage(qimg.copy())


def _preview_effects(pm, clip, frame, fps):
    """Apply single-shot effects after decoding, leaving the shared source cache untouched."""
    scale = clip.get("scale", 100.) / 100.
    opacity = clip.get("opacity", 1.)
    effect = clip.get("effect")
    last = max(1, clip["length"] - 1)
    fade = max(1, min(clip["length"] // 2, round(fps * .32)))
    if effect == "push":
        scale *= 1 + .02 * (1 - math.cos(math.pi * frame / last))
    elif effect == "fade_in":
        opacity *= min(1., frame / fade)
    elif effect == "fade_out":
        opacity *= min(1., (last - frame) / max(1, fade - 1))
    if scale == 1 and opacity == 1 and effect != "flash":
        return pm
    result = QtGui.QPixmap(pm.size())
    result.fill(QtGui.QColor("black"))
    painter = QtGui.QPainter(result)
    try:
        painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)
        painter.setOpacity(opacity)
        painter.translate(pm.width() * (1 - scale) / 2, pm.height() * (1 - scale) / 2)
        painter.scale(scale, scale)
        painter.drawPixmap(0, 0, pm)
        if effect == "flash":
            # FFmpeg applies the white fade after scaling and opacity.
            painter.resetTransform()
            painter.setOpacity(max(0., 1. - frame / max(1, fade // 2)))
            painter.fillRect(result.rect(), QtCore.Qt.GlobalColor.white)
    finally:
        painter.end()
    return result


class _QtFrameDecoder(QtCore.QObject):
    """Decode bounded source runs off-thread. Create and cache pixmaps on the GUI thread."""

    frames_ready = QtCore.Signal(object, object)
    MAX_CACHE = 96

    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._cache: OrderedDict[tuple[str, int], QtGui.QPixmap] = OrderedDict()
        self._sheet_cache: OrderedDict[str, Image.Image] = OrderedDict()
        self._lock = threading.Lock()
        self._latest_req = None
        self._inflight = None
        self._event = threading.Event()
        self._stop = False
        self._native = NativePreview(audio_tools.FFMPEG, audio_tools.FLAGS)
        self._thread = threading.Thread(target=self._run, name="utatsumugi-qt-decoder", daemon=True)
        self._thread.start()

    def get_cached(self, video_path: str, frame: int) -> QtGui.QPixmap | None:
        key = (video_path, frame)
        with self._lock:
            pm = self._cache.get(key)
            if pm is not None:
                self._cache.move_to_end(key)
                return pm
        return None

    def get_storyboard_pixmap(self, video_path: str, shot_key: str) -> QtGui.QPixmap | None:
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
            vy = (((k - 1) % 80) // 10) * 88
            return _pil_to_qpixmap(sheet.crop((u, vy, u + 128, vy + 72)))
        except Exception:
            return None

    def set_video_sources(self, videos) -> None:
        self._native.set_sources(large_original_paths(videos))

    def native(self, path) -> bool:
        return self._native.enabled(path)

    def request(self, batch, missing, *, playing=False, warm=()) -> None:
        # Coalesce ticks, but never split the two layers of one dissolve.
        with self._lock:
            if batch is not None and batch == self._inflight and not warm:
                self._latest_req = None
                return
            self._latest_req = (batch, tuple(dict.fromkeys(missing)), playing, tuple(dict.fromkeys(warm)))
        self._event.set()

    def cache_frames(self, images):
        # QPixmap is a GUI resource. The worker only produces PIL images.
        for key, image in images.items():
            pm = _pil_to_qpixmap(image)
            with self._lock:
                self._cache[key] = pm
                while len(self._cache) > self.MAX_CACHE:
                    self._cache.popitem(last=False)

    def _decode_run(self, video_path, frame, fps, count):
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
            str(count),
            "-vf",
            f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ]
        try:
            raw = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, creationflags=audio_tools.FLAGS, timeout=6)
            size = w * h * 3
            for idx in range(len(raw) // size):
                yield Image.frombytes("RGB", (w, h), raw[idx*size:(idx+1)*size])
        except (OSError, subprocess.SubprocessError):
            return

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
                    batch, missing, playing, warm = req
                    self._inflight = batch
                images = {}
                native_ready = []
                for path, frame, fps in missing:
                    if self._stop:
                        return
                    with self._lock:
                        if (path, frame) in self._cache or (path, frame) in images:
                            continue
                    if path and Path(path).is_file():
                        if self.native(path):
                            raw = self._native.read(path, frame, fps)
                            if raw is not None:
                                images[path, frame] = Image.frombytes("RGB", NATIVE_MONITOR_SIZE, raw)
                                native_ready.append((path, frame, fps))
                                continue
                        # Keep proxies and unsupported/failed native streams on the original path.
                        count = min(12, max(4, round(fps * .4))) if playing else 1
                        for offset, image in enumerate(self._decode_run(path, frame, fps, count)):
                            images[path, frame + offset] = image
                with self._lock:
                    self._inflight = None
                if images and not self._stop:
                    self.frames_ready.emit(batch, images)
                if playing and not self._stop:
                    # A warmed incoming cut decodes in parallel with the active pipe.
                    # Never wait on it, or delay displaying an already decoded pair.
                    for path, frame, fps in warm:
                        self._native.warm(path, frame, fps)
                    burst = {}
                    for path, frame, fps in native_ready:
                        for advance in range(1, 5):
                            raw = self._native.read(path, frame + advance, fps, immediately=True)
                            if raw is None:
                                break
                            burst[path, frame + advance] = Image.frombytes("RGB", NATIVE_MONITOR_SIZE, raw)
                    if burst and not self._stop:
                        self.frames_ready.emit(None, burst)

    def stop(self) -> None:
        self._stop = True
        self._event.set()
        self._native.close()


class _TimelineCanvas(QtWidgets.QWidget):
    """Crisp antialiased QPainter multi-track timeline (Ruler + Markers + Video V1 + Audio Waveforms)."""

    seek_requested = QtCore.Signal(int)
    clip_selected = QtCore.Signal(str)
    trim_requested = QtCore.Signal(str, str, int, bool)  # clip_id, edge('in'|'out'), delta_frames, ripple
    marker_double_clicked = QtCore.Signal(object, float)  # marker_id or None, sec
    context_menu_requested = QtCore.Signal(QtCore.QPoint, object)  # global_pos, clip_id or None
    zoom_changed = QtCore.Signal(float)

    HEADER_W = 92
    RULER_H = 26
    MARKER_H = 24
    VIDEO_Y = 54
    VIDEO_H = 54
    AUDIO_Y0 = 116
    AUDIO_H = 44

    def __init__(self, editor: "QtMadEditorWidget", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.editor = editor
        self.pps: float = 30.0
        self._drag_mode: str | None = None
        self._drag_clip_id: str | None = None
        self._drag_start_x: float = 0.0
        self._trim_guide_x: float | None = None
        self.setMouseTracking(True)
        self.setMinimumHeight(210)
        THEME.changed.connect(self._on_theme_changed)

    def _on_theme_changed(self, _tokens: Any = None) -> None:
        self.update()

    def set_pps(self, pps: float) -> None:
        self.pps = max(8.0, min(140.0, float(pps)))
        self.recalc_size()
        self.update()

    def recalc_size(self) -> None:
        dur = max(12.0, float(self.editor.session.project.get("duration_sec", 0.0)) + 2.0)
        n_audio = max(1, len(self.editor.session.audio_tracks))
        w = max(720, int(self.HEADER_W + dur * self.pps + 80))
        h = max(206, self.AUDIO_Y0 + n_audio * (self.AUDIO_H + 8) + 18)
        self.setMinimumSize(w, h)
        self.resize(w, h)

    def _frame_to_x(self, frame: int) -> float:
        return self.HEADER_W + (frame / self.editor.session.fps) * self.pps

    def _sec_to_x(self, sec: float) -> float:
        return self.HEADER_W + sec * self.pps

    def _x_to_frame(self, x: float) -> int:
        sec = max(0.0, (x - self.HEADER_W) / max(1.0, self.pps))
        return int(round(sec * self.editor.session.fps))

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        t = THEME.tokens

        # Base dark-slate timeline canvas
        p.fillRect(0, 0, w, h, QtGui.QColor(t.timeline_bg))
        p.fillRect(0, 0, w, self.RULER_H, QtGui.QColor("#0B1525"))
        p.fillRect(0, self.RULER_H, w, self.MARKER_H, QtGui.QColor("#112036"))
        p.fillRect(0, self.VIDEO_Y, w, self.VIDEO_H, QtGui.QColor("#142640"))

        # Ruler ticks
        dur = max(12.0, float(self.editor.session.project.get("duration_sec", 0.0)) + 2.0)
        step = 1 if self.pps >= 50 else (2 if self.pps >= 24 else (5 if self.pps >= 12 else 10))
        p.setFont(QtGui.QFont("Cascadia Mono", 8))
        sec = 0
        while sec <= int(dur) + step:
            x = self._sec_to_x(sec)
            p.setPen(QtGui.QPen(QtGui.QColor("#3E5B7D"), 1))
            p.drawLine(int(x), 14, int(x), self.RULER_H)
            mins, secs = divmod(sec, 60)
            p.setPen(QtGui.QColor("#92B2D8"))
            p.drawText(int(x) + 4, 13, f"{mins:02d}:{secs:02d}")
            sec += step

        # Track left headers
        p.setFont(QtGui.QFont("Microsoft YaHei UI", 8, QtGui.QFont.Weight.DemiBold))
        p.fillRect(0, self.RULER_H, self.HEADER_W, self.MARKER_H, QtGui.QColor("#0B1525"))
        p.setPen(QtGui.QColor("#7DA8DB"))
        p.drawText(10, self.RULER_H + 16, "标记 M1")

        p.fillRect(0, self.VIDEO_Y, self.HEADER_W, self.VIDEO_H, QtGui.QColor("#0B1525"))
        p.setPen(QtGui.QColor("#DCEBFF"))
        p.drawText(10, self.VIDEO_Y + 31, "视频 V1")

        # Markers
        for m in self.editor.session.markers:
            mx = self._sec_to_x(float(m["time"]))
            my = self.RULER_H + self.MARKER_H / 2
            col = QtGui.QColor("#38BDF8" if m.get("kind") == "lyric" else ("#FBBF24" if m.get("kind") == "beat" else "#34D399"))
            poly = QtGui.QPolygonF([
                QtCore.QPointF(mx, my - 5),
                QtCore.QPointF(mx + 5, my),
                QtCore.QPointF(mx, my + 5),
                QtCore.QPointF(mx - 5, my),
            ])
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(col)
            p.drawPolygon(poly)
            if self.pps >= 20 and m.get("name"):
                p.setPen(QtGui.QColor("#C6DEF8"))
                p.drawText(int(mx) + 8, int(my) + 4, m["name"][:14])

        # Rounded Video Clip Pills
        sel_id = self.editor.selected_clip_id
        for idx, clip in enumerate(self.editor.session.video_clips):
            x0 = self._frame_to_x(int(clip["start"])) + 1.5
            x1 = self._frame_to_x(int(clip["start"]) + int(clip["length"])) - 1.5
            cw = max(4.0, x1 - x0)
            is_sel = clip["id"] == sel_id
            eff = clip.get("effect", "cut")
            rect = QtCore.QRectF(x0, self.VIDEO_Y + 4, cw, self.VIDEO_H - 8)
            fill = QtGui.QColor("#2574EA" if is_sel else ("#2A5694" if eff != "cut" else ("#1C3F6B" if idx % 2 == 0 else "#21497A")))
            border = QtGui.QColor("#93C5FD" if is_sel else "#2A4B73")
            p.setPen(QtGui.QPen(border, 2.0 if is_sel else 1.0))
            p.setBrush(fill)
            p.drawRoundedRect(rect, 7.0, 7.0)

            if cw > 38:
                p.save()
                p.setClipRect(rect.adjusted(6, 2, -6, -2))
                p.setPen(QtGui.QColor("#F4F9FF"))
                lbl = f"#{idx + 1} {clip['shot']}" + (f" · {eff}" if eff != "cut" else "")
                p.drawText(int(x0) + 7, self.VIDEO_Y + 22, lbl)
                if cw > 64 and clip.get("lyric"):
                    p.setPen(QtGui.QColor("#BBD8FA"))
                    p.drawText(int(x0) + 7, self.VIDEO_Y + 40, clip["lyric"][:20])
                p.restore()

        # Audio Tracks + Waveform Bars
        for a_idx, tr in enumerate(self.editor.session.audio_tracks):
            y0 = self.AUDIO_Y0 + a_idx * (self.AUDIO_H + 8)
            mid = y0 + self.AUDIO_H / 2
            muted = bool(tr.get("mute"))
            p.fillRect(self.HEADER_W, y0, w - self.HEADER_W, self.AUDIO_H, QtGui.QColor("#112238" if not muted else "#141D2B"))
            p.fillRect(0, y0, self.HEADER_W, self.AUDIO_H, QtGui.QColor("#0B1525"))
            p.setPen(QtGui.QColor("#7DD3FC" if not muted else "#64748B"))
            p.drawText(8, int(mid) + 4, f"{tr['id']} " + ("静音" if muted else f"{float(tr.get('gain_db', 0)):+.0f}dB"))

            wf = self.editor.waveforms.get(tr.get("path", ""))
            off_s = float(tr.get("offset_sec", 0.0))
            src_in_s = float(tr.get("source_in_sec", 0.0))
            gain_sc = min(1.8, max(0.15, float(10.0 ** (float(tr.get("gain_db", 0.0)) / 20.0))))
            bar_col = QtGui.QColor("#475569" if muted else ("#38BDF8" if a_idx == 0 else "#34D399"))
            if wf and wf.get("peaks"):
                peaks = wf["peaks"]
                bps = max(1, int(wf.get("bins_per_sec", 40)))
                start_bin = max(0, int(round(src_in_s * bps)))
                step_b = max(1, int(round(bps / max(4.0, self.pps / 2.0))))
                max_amp = self.AUDIO_H * 0.43
                p.setPen(QtGui.QPen(bar_col, 1.2))
                for b in range(start_bin, len(peaks), step_b):
                    ts = off_s + (b - start_bin) / bps
                    if ts < 0:
                        continue
                    x = self._sec_to_x(ts)
                    amp = min(1.0, peaks[b] * gain_sc) * max_amp
                    if amp >= 0.8:
                        p.drawLine(QtCore.QPointF(x, mid - amp), QtCore.QPointF(x, mid + amp))
            else:
                dur_a = float(tr.get("duration_sec") or self.editor.session.project.get("duration_sec", 0.0))
                ax0 = max(float(self.HEADER_W), self._sec_to_x(max(0.0, off_s)))
                ax1 = self._sec_to_x(max(0.0, off_s) + max(1.0, dur_a - src_in_s))
                p.setPen(QtGui.QPen(bar_col, 1.0))
                p.setBrush(QtGui.QColor("#1A3557"))
                p.drawRoundedRect(QtCore.QRectF(ax0, y0 + 8, max(8.0, ax1 - ax0), self.AUDIO_H - 16), 6.0, 6.0)

        # Trim guide line
        if self._trim_guide_x is not None:
            p.setPen(QtGui.QPen(QtGui.QColor("#FACC15"), 2))
            p.drawLine(int(self._trim_guide_x), self.VIDEO_Y, int(self._trim_guide_x), self.VIDEO_Y + self.VIDEO_H)

        # Playhead cursor
        px = self._frame_to_x(self.editor.playhead_frame)
        p.setPen(QtGui.QPen(QtGui.QColor("#F43F5E"), 2))
        p.drawLine(int(px), 0, int(px), h)
        head = QtGui.QPolygonF([QtCore.QPointF(px - 6, 0), QtCore.QPointF(px + 6, 0), QtCore.QPointF(px, 10)])
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QColor("#F43F5E"))
        p.drawPolygon(head)
        p.end()

    def _hit_clip(self, x: float, y: float) -> tuple[str | None, str | None]:
        if not (self.VIDEO_Y <= y <= self.VIDEO_Y + self.VIDEO_H):
            return None, None
        for clip in self.editor.session.video_clips:
            x0 = self._frame_to_x(int(clip["start"]))
            x1 = self._frame_to_x(int(clip["start"]) + int(clip["length"]))
            if x1 - x0 >= 14:
                if abs(x - x1) <= 6:
                    return clip["id"], "out"
                if abs(x - x0) <= 6:
                    return clip["id"], "in"
            if x0 <= x <= x1:
                return clip["id"], "body"
        return None, None

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        pos = event.position()
        if self._drag_mode == "scrub":
            self.seek_requested.emit(self._x_to_frame(pos.x()))
            return
        if self._drag_mode in ("in", "out"):
            self._trim_guide_x = pos.x()
            self.update()
            return
        _, zone = self._hit_clip(pos.x(), pos.y())
        if zone in ("in", "out"):
            self.setCursor(QtCore.Qt.CursorShape.SizeHorCursor)
        else:
            self.setCursor(QtCore.Qt.CursorShape.ArrowCursor)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        pos = event.position()
        if event.button() == QtCore.Qt.MouseButton.RightButton:
            cid, _ = self._hit_clip(pos.x(), pos.y())
            if cid:
                self.clip_selected.emit(cid)
            self.context_menu_requested.emit(event.globalPosition().toPoint(), cid)
            return
        if event.button() != QtCore.Qt.MouseButton.LeftButton or pos.x() < self.HEADER_W:
            return
        cid, zone = self._hit_clip(pos.x(), pos.y())
        if cid and zone in ("in", "out"):
            self._drag_mode = zone
            self._drag_clip_id = cid
            self._drag_start_x = pos.x()
            self.clip_selected.emit(cid)
            return
        if cid:
            self.clip_selected.emit(cid)
        self._drag_mode = "scrub"
        self.seek_requested.emit(self._x_to_frame(pos.x()))

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        if self._drag_mode in ("in", "out") and self._drag_clip_id:
            dx = event.position().x() - self._drag_start_x
            delta_frames = int(round((dx / max(1.0, self.pps)) * self.editor.session.fps))
            ripple = not bool(event.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier)
            if abs(delta_frames) >= 1:
                self.trim_requested.emit(self._drag_clip_id, self._drag_mode, delta_frames, ripple)
        self._drag_mode = None
        self._drag_clip_id = None
        self._trim_guide_x = None
        self.update()

    def mouseDoubleClickEvent(self, event: QtGui.QMouseEvent) -> None:
        pos = event.position()
        if self.RULER_H <= pos.y() <= self.VIDEO_Y and pos.x() >= self.HEADER_W:
            sec = max(0.0, (pos.x() - self.HEADER_W) / max(1.0, self.pps))
            for m in self.editor.session.markers:
                if abs(self._sec_to_x(float(m["time"])) - pos.x()) <= 10:
                    self.marker_double_clicked.emit(m["id"], float(m["time"]))
                    return
            self.marker_double_clicked.emit(None, sec)

    def wheelEvent(self, event: QtGui.QWheelEvent) -> None:
        if event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier:
            factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
            self.set_pps(self.pps * factor)
            self.zoom_changed.emit(self.pps)
            event.accept()
            return
        super().wheelEvent(event)


class QtMadEditorWidget(QtWidgets.QWidget):
    """Minimal, frosted-glass PySide6 MAD NLE editor with cross-NLE interchange & Agent hot-reload."""

    _bg_signal = QtCore.Signal(str, object)

    def __init__(self, context: Any = None, shell: Any = None, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = context
        self.shell = shell
        self.session = ir.TimelineSession(ir.new_empty_project("未打开 MAD 工程"))
        self.shot_library: dict[str, dict[str, Any]] = {}
        self.waveforms: dict[str, dict[str, Any]] = {}
        self.selected_clip_id: str | None = None
        self.playhead_frame: int = 0
        self._monitor_batch = self._recent_batch = None
        self._play_wall_fallback: tuple[float, float] | None = None
        self._external_noticed = False

        self._audio_player = audio_tools.AudioPlaybackController()
        self._decoder = _QtFrameDecoder(self)
        self._decoder.frames_ready.connect(self._on_frames_ready)
        self._bg_signal.connect(self._on_bg_result)

        self._play_timer = QtCore.QTimer(self)
        self._play_timer.setInterval(33)
        self._play_timer.timeout.connect(self._on_play_tick)

        self._watch_timer = QtCore.QTimer(self)
        self._watch_timer.setInterval(1200)
        self._watch_timer.timeout.connect(self._check_external_change)
        self._watch_timer.start()

        self._build_ui()
        self._setup_shortcuts()

        if self.ctx is not None:
            self.ctx.subscribe("field.mad_project_file", lambda p: QtCore.QTimer.singleShot(0, lambda: self._on_ctx_mad(p)))
            if self.ctx.mad_project_file and Path(self.ctx.mad_project_file).is_file():
                QtCore.QTimer.singleShot(60, lambda: self.open_project_file(self.ctx.mad_project_file, silent=True))

    def _toast(self, title: str, msg: str = "", tone: str = "info", detail: str = "") -> None:
        if self.shell is not None and hasattr(self.shell, "toast"):
            self.shell.toast(title, msg, tone=tone, detail=detail)

    def _build_ui(self) -> None:
        root_lay = QtWidgets.QVBoxLayout(self)
        root_lay.setContentsMargins(16, 12, 16, 12)
        root_lay.setSpacing(10)

        # 1. Clean Top Action Strip (GlassCard)
        bar_card = GlassCard(parent=self)
        bar_card.layout().setContentsMargins(12, 8, 12, 8)
        bar = QtWidgets.QHBoxLayout()
        bar.setSpacing(8)

        btn_auto = PillButton("自动初剪…", variant="primary", parent=bar_card)
        btn_auto.clicked.connect(self.open_auto_wizard)
        bar.addWidget(btn_auto)

        self.btn_director = PillButton("让 Agent 来剪辑", variant="soft", parent=bar_card)
        self.btn_director.setToolTip("先在本机初剪，再让 Codex 或其他 Agent 提议换镜。确认后应用。")
        self.btn_director.clicked.connect(self.open_director)
        bar.addWidget(self.btn_director)

        self.btn_open = PillButton("打开 / 导入 ▾", variant="soft", parent=bar_card)
        self.btn_open.clicked.connect(self._show_open_menu)
        bar.addWidget(self.btn_open)

        btn_save = PillButton("保存", variant="default", parent=bar_card)
        btn_save.clicked.connect(self.save_project)
        bar.addWidget(btn_save)

        self.btn_undo = PillButton("撤销", variant="ghost", parent=bar_card)
        self.btn_undo.setEnabled(False)
        self.btn_undo.clicked.connect(self.undo)
        bar.addWidget(self.btn_undo)

        self.btn_redo = PillButton("重做", variant="ghost", parent=bar_card)
        self.btn_redo.setEnabled(False)
        self.btn_redo.clicked.connect(self.redo)
        bar.addWidget(self.btn_redo)

        self.btn_export = PillButton("导出 ▾", variant="soft", parent=bar_card)
        self.btn_export.clicked.connect(self._show_export_menu)
        bar.addWidget(self.btn_export)

        self.btn_local_nle = PillButton("本地软件 ▾", variant="soft", parent=bar_card)
        self.btn_local_nle.setToolTip("直接导出并用本机已安装的 Premiere Pro / After Effects / Audition / 达芬奇 打开当前时间线")
        self.btn_local_nle.clicked.connect(self._show_local_nle_menu)
        bar.addWidget(self.btn_local_nle)

        bar.addStretch(1)

        self.sync_badge = PillButton("工程同步", variant="ghost", parent=bar_card)
        self.sync_badge.setToolTip("从磁盘重新载入当前工程")
        self.sync_badge.clicked.connect(self.reload_external_change)
        bar.addWidget(self.sync_badge)

        bar_card.body.addLayout(bar)
        root_lay.addWidget(bar_card)

        # 2. Main Vertical Splitter (Monitor+Inspector | Timeline)
        vsplit = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical, self)
        root_lay.addWidget(vsplit, 1)

        # Upper Horizontal Splitter
        hsplit = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, vsplit)
        vsplit.addWidget(hsplit)

        # --- Left: Dark Glass Video Monitor + Transport ---
        mon_wrap = QtWidgets.QWidget(hsplit)
        mon_lay = QtWidgets.QVBoxLayout(mon_wrap)
        mon_lay.setContentsMargins(0, 0, 0, 0)
        mon_lay.setSpacing(8)

        mon_frame = QtWidgets.QFrame(mon_wrap)
        mon_frame.setStyleSheet("background-color: #0B1322; border-radius: 14px; border: 1px solid rgba(92,128,175,0.35);")
        mf_lay = QtWidgets.QVBoxLayout(mon_frame)
        mf_lay.setContentsMargins(12, 8, 12, 8)
        mf_lay.setSpacing(6)

        m_head = QtWidgets.QHBoxLayout()
        self.clip_badge_lbl = QtWidgets.QLabel("等待工程加载", mon_frame)
        self.clip_badge_lbl.setStyleSheet("color: #B8D4F5; font-size: 8.5pt; font-weight: 600;")
        self.tc_lbl = QtWidgets.QLabel("00:00.00  (F0)", mon_frame)
        self.tc_lbl.setStyleSheet("color: #7DB8FF; font-family: 'Cascadia Mono', Consolas; font-size: 9pt; padding-right: 4px;")
        self.tc_lbl.setMinimumWidth(148)
        self.tc_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        m_head.addWidget(self.clip_badge_lbl, 1)
        m_head.addWidget(self.tc_lbl, 0)
        mf_lay.addLayout(m_head)

        self.monitor_lbl = QtWidgets.QLabel("拖入或打开 MAD 工程", mon_frame)
        self.monitor_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.monitor_lbl.setMinimumHeight(230)
        self.monitor_lbl.setStyleSheet("color: #6B85A4; background: #070E1A; border-radius: 10px;")
        mf_lay.addWidget(self.monitor_lbl, 1)

        self.lyric_lbl = QtWidgets.QLabel("", mon_frame)
        self.lyric_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.lyric_lbl.setStyleSheet("color: #E5F0FF; font-size: 10pt; font-weight: 500;")
        self.lyric_lbl.setWordWrap(True)
        mf_lay.addWidget(self.lyric_lbl)
        mon_lay.addWidget(mon_frame, 1)

        # Transport Pill Bar
        trans_card = GlassCard(parent=mon_wrap)
        trans_card.layout().setContentsMargins(10, 6, 10, 6)
        tr_row = QtWidgets.QHBoxLayout()
        tr_row.setSpacing(6)
        for txt, fn in (("⏮", self.prev_cut), ("◀", lambda: self.step_frames(-1))):
            b = PillButton(txt, variant="ghost", parent=trans_card)
            b.clicked.connect(fn)
            tr_row.addWidget(b)
        self.play_btn = PillButton("▶ 播放", variant="primary", parent=trans_card)
        self.play_btn.clicked.connect(self.toggle_play)
        tr_row.addWidget(self.play_btn)
        for txt, fn in (("▶", lambda: self.step_frames(1)), ("⏭", self.next_cut)):
            b = PillButton(txt, variant="ghost", parent=trans_card)
            b.clicked.connect(fn)
            tr_row.addWidget(b)
        tr_row.addStretch(1)
        b_sp = PillButton("切割 (S)", variant="soft", parent=trans_card)
        b_sp.clicked.connect(self.split_at_playhead)
        tr_row.addWidget(b_sp)
        b_mk = PillButton("+ 标记 (M)", variant="ghost", parent=trans_card)
        b_mk.clicked.connect(self.add_marker_at_playhead)
        tr_row.addWidget(b_mk)
        b_del = PillButton("删镜", variant="danger", parent=trans_card)
        b_del.clicked.connect(self.delete_selected_clip)
        tr_row.addWidget(b_del)
        trans_card.body.addLayout(tr_row)
        mon_lay.addWidget(trans_card)
        hsplit.addWidget(mon_wrap)

        # --- Right: Clean 3-Tab Minimal Inspector ---
        self.tabs = QtWidgets.QTabWidget(hsplit)
        self._build_clip_tab()
        self._build_shot_tab()
        self._build_audio_tab()
        hsplit.addWidget(self.tabs)
        hsplit.setStretchFactor(0, 3)
        hsplit.setStretchFactor(1, 2)

        # --- Lower: Multi-Track Timeline ---
        tl_card = GlassCard(parent=vsplit)
        tl_card.layout().setContentsMargins(12, 8, 12, 10)
        tl_head = QtWidgets.QHBoxLayout()
        tl_head.setSpacing(8)
        t_lbl = QtWidgets.QLabel("多轨时间轴", tl_card)
        t_lbl.setProperty("role", "card-title")
        tl_head.addWidget(t_lbl)
        tl_head.addWidget(InfoHint("右键弹出二级剪辑菜单 · 拖动片段左右边修剪（按住 Shift 卷动编辑）· Ctrl+滚轮缩放 · Space 播放 · S 切割 · M 标记 · Del 删镜", parent=tl_card))
        self.summary_lbl = QtWidgets.QLabel("尚未载入工程", tl_card)
        self.summary_lbl.setProperty("role", "subtitle")
        tl_head.addWidget(self.summary_lbl)
        tl_head.addStretch(1)
        self.zoom_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal, tl_card)
        self.zoom_slider.setRange(8, 130)
        self.zoom_slider.setValue(30)
        self.zoom_slider.setFixedWidth(130)
        self.zoom_slider.valueChanged.connect(lambda v: self.timeline.set_pps(float(v)))
        tl_head.addWidget(QtWidgets.QLabel("缩放", tl_card))
        tl_head.addWidget(self.zoom_slider)
        tl_card.body.addLayout(tl_head)

        self.tl_scroll = QtWidgets.QScrollArea(tl_card)
        self.tl_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.tl_scroll.setWidgetResizable(False)
        self.timeline = _TimelineCanvas(self, self.tl_scroll)
        self.timeline.seek_requested.connect(self.seek_frame)
        self.timeline.clip_selected.connect(self.select_clip)
        self.timeline.trim_requested.connect(self._on_trim_requested)
        self.timeline.marker_double_clicked.connect(self._on_marker_dblclick)
        self.timeline.context_menu_requested.connect(self._show_timeline_context_menu)
        self.timeline.zoom_changed.connect(lambda v: self.zoom_slider.setValue(int(round(v))))
        self.tl_scroll.setWidget(self.timeline)
        tl_card.body.addWidget(self.tl_scroll, 1)

        tl_card.setMinimumHeight(272)
        vsplit.addWidget(tl_card)
        vsplit.setStretchFactor(0, 3)
        vsplit.setStretchFactor(1, 2)
        vsplit.setSizes([510, 290])

    def _build_clip_tab(self) -> None:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        self.clip_info_lbl = QtWidgets.QLabel("未选中片段", w)
        self.clip_info_lbl.setProperty("role", "subtitle")
        self.clip_info_lbl.setWordWrap(True)
        lay.addWidget(self.clip_info_lbl)

        form = QtWidgets.QFormLayout()
        form.setSpacing(8)
        self.c_effect = QtWidgets.QComboBox(w)
        self.c_effect.addItems(list(ir.VALID_EFFECTS))
        self.c_scale = QtWidgets.QDoubleSpinBox(w)
        self.c_scale.setRange(10.0, 400.0)
        self.c_scale.setValue(100.0)
        self.c_scale.setSuffix(" %")
        self.c_scale.setToolTip("100% 恢复原构图。可尝试 110% 或 125% 居中放大，避开边缘字幕或水印。")
        self.c_trans = QtWidgets.QSpinBox(w)
        self.c_trans.setRange(0, 60)
        self.c_trans.setSuffix(" 帧")
        self.c_lyric = QtWidgets.QLineEdit(w)
        self.c_note = QtWidgets.QLineEdit(w)
        form.addRow("动效", self.c_effect)
        form.addRow("缩放", self.c_scale)
        form.addRow("入点叠化", self.c_trans)
        form.addRow("歌词锚点", self.c_lyric)
        form.addRow("Agent 备注", self.c_note)
        lay.addLayout(form)

        b_apply = PillButton("应用", variant="primary", parent=w)
        b_apply.clicked.connect(self.apply_clip_inspector)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(b_apply)
        same = PillButton("缩放同源片段", variant="soft", parent=w)
        same.clicked.connect(self.apply_source_scale)
        row.addWidget(same)
        lay.addLayout(row)

        r1 = QtWidgets.QHBoxLayout()
        b_s1 = PillButton("◀ 滑移 -5 帧", variant="soft", parent=w)
        b_s1.clicked.connect(lambda: self.slip_selected(-5))
        b_s2 = PillButton("滑移 +5 帧 ▶", variant="soft", parent=w)
        b_s2.clicked.connect(lambda: self.slip_selected(5))
        r1.addWidget(b_s1)
        r1.addWidget(b_s2)
        lay.addLayout(r1)

        r2 = QtWidgets.QHBoxLayout()
        b_m1 = PillButton("◀ 片段前移", variant="default", parent=w)
        b_m1.clicked.connect(lambda: self.move_selected(-1))
        b_m2 = PillButton("片段后移 ▶", variant="default", parent=w)
        b_m2.clicked.connect(lambda: self.move_selected(1))
        r2.addWidget(b_m1)
        r2.addWidget(b_m2)
        lay.addLayout(r2)
        lay.addStretch(1)
        self.tabs.addTab(w, "片段属性")

    def _build_shot_tab(self) -> None:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        self.shot_filter = QtWidgets.QLineEdit(w)
        self.shot_filter.setPlaceholderText("搜索镜头号、角色、场景…")
        self.shot_filter.textChanged.connect(self._refresh_shot_list)
        lay.addWidget(self.shot_filter)

        self.shot_tree = QtWidgets.QTreeWidget(w)
        self.shot_tree.setHeaderLabels(["镜头", "可用帧", "动感", "角色与场景"])
        for col,width in enumerate((70,65,60)):
            self.shot_tree.setColumnWidth(col,width)
        self.shot_tree.setRootIsDecorated(False)
        self.shot_tree.itemSelectionChanged.connect(self._on_shot_pick)
        self.shot_tree.itemDoubleClicked.connect(lambda *_: self.replace_with_selected_shot())
        lay.addWidget(self.shot_tree, 1)

        self.shot_preview_lbl = QtWidgets.QLabel("选中镜头查看缩略图", w)
        self.shot_preview_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.shot_preview_lbl.setFixedHeight(112)
        self.shot_preview_lbl.setStyleSheet("background: #0B1322; color: #7DA8DB; border-radius: 10px;")
        lay.addWidget(self.shot_preview_lbl)

        btns = QtWidgets.QHBoxLayout()
        b_rep = PillButton("替换当前片段", variant="primary", parent=w)
        b_rep.clicked.connect(self.replace_with_selected_shot)
        b_add = PillButton("追加到末尾", variant="soft", parent=w)
        b_add.clicked.connect(self.append_selected_shot)
        btns.addWidget(b_rep)
        btns.addWidget(b_add)
        lay.addLayout(btns)
        review_bar=QtWidgets.QHBoxLayout()
        review=PillButton("复核镜头",variant="soft")
        review.clicked.connect(self.review_shots)
        save_plan=PillButton("另存选材方案",variant="ghost")
        save_plan.clicked.connect(self.save_review_plan)
        review_bar.addWidget(review)
        review_bar.addWidget(save_plan)
        lay.addLayout(review_bar)
        self.tabs.addTab(w, "镜头库")

    def _build_audio_tab(self) -> None:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        self.audio_tree = QtWidgets.QTreeWidget(w)
        self.audio_tree.setHeaderLabels(["轨", "名称", "偏移ms", "增益dB", "LUFS"])
        self.audio_tree.setRootIsDecorated(False)
        lay.addWidget(self.audio_tree, 1)

        r1 = QtWidgets.QHBoxLayout()
        b_add = PillButton("+ 添加音轨", variant="soft", parent=w)
        b_add.clicked.connect(self.add_audio_track_dialog)
        b_mute = PillButton("静音切换", variant="default", parent=w)
        b_mute.clicked.connect(self.toggle_selected_audio_mute)
        b_rm = PillButton("移出", variant="danger", parent=w)
        b_rm.clicked.connect(self.remove_selected_audio_track)
        for b in (b_add, b_mute, b_rm):
            r1.addWidget(b)
        lay.addLayout(r1)

        r2 = QtWidgets.QHBoxLayout()
        b_al = PillButton("波形自动对齐", variant="primary", parent=w)
        b_al.clicked.connect(self.align_selected_audio)
        b_lu = PillButton("LUFS 响度匹配", variant="soft", parent=w)
        b_lu.clicked.connect(self.match_selected_audio_lufs)
        r2.addWidget(b_al)
        r2.addWidget(b_lu)
        lay.addLayout(r2)

        r3 = QtWidgets.QHBoxLayout()
        b_au_e = PillButton("导出 AU (.sesx)", variant="default", parent=w)
        b_au_e.clicked.connect(self.export_au_quick)
        b_au_i = PillButton("从 AU 同步回读", variant="default", parent=w)
        b_au_i.clicked.connect(self.import_au_sync)
        r3.addWidget(b_au_e)
        r3.addWidget(b_au_i)
        lay.addLayout(r3)
        self.tabs.addTab(w, "音频 · AU")

    def _setup_shortcuts(self) -> None:
        def _bind(seq: str, fn: Callable[[], None]) -> None:
            sc = QtGui.QShortcut(QtGui.QKeySequence(seq), self)
            sc.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)

            def _guarded():
                fw = QtWidgets.QApplication.focusWidget()
                if isinstance(fw, (QtWidgets.QLineEdit, QtWidgets.QPlainTextEdit, QtWidgets.QTextEdit)):
                    return
                fn()

            sc.activated.connect(_guarded)

        _bind("Space", self.toggle_play)
        _bind("Left", lambda: self.step_frames(-1))
        _bind("Right", lambda: self.step_frames(1))
        _bind("Shift+Left", lambda: self.step_frames(-10))
        _bind("Shift+Right", lambda: self.step_frames(10))
        _bind("S", self.split_at_playhead)
        _bind("M", self.add_marker_at_playhead)
        _bind("Delete", self.delete_selected_clip)
        _bind("Ctrl+Z", self.undo)
        _bind("Ctrl+Y", self.redo)
        _bind("Ctrl+S", self.save_project)

    # ------------------------------------------------------------------ Menus (FrostedMenu!)
    def _show_open_menu(self) -> None:
        menu = FrostedMenu(self)
        menu.add_header("打开 / 导入")
        menu.add_action("打开 歌紡ぎ 工程 (.json)", lambda: self._browse_open("*.json"), "mad_project.json / 旧版 timeline.json")
        menu.add_action("从 Premiere Pro 导入 (.xml)", lambda: self._browse_open("*.xml"), "FCP 7 XML，回读镜头与音轨")
        menu.add_action("从达芬奇导入 (.fcpxml)", lambda: self._browse_open("*.fcpxml"), "DaVinci Resolve FCPXML 1.10")
        menu.add_action("从 Adobe Audition 同步 (.sesx)", self.import_au_sync, "保留视频轨，仅合并音轨偏移/增益/标记")
        menu.popup_under(self.btn_open)

    def _render_mp4(self):
        if not self.session.video_clips:
            self._toast("请先生成或打开初剪", tone="warn")
            return
        folder = self.session.path.parent if self.session.path else Path.home()
        name, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出剪辑底片（字幕成片请到第七步）", str(folder/"MAD_底片_60fps.mp4"), "MP4 (*.mp4)",
            options=QtWidgets.QFileDialog.Option.DontConfirmOverwrite)
        if not name:
            return
        if Path(name).exists():
            self._toast("文件已存在，请使用新名称",tone="warn")
            return
        from render import render
        self.stop_play()
        snapshot = deepcopy(self.session.project)
        self._render_song = self.ctx.project_file if self.ctx else None
        stop = threading.Event()
        dialog = QtWidgets.QProgressDialog("正在准备编码", "取消导出", 0, len(self.session.video_clips), self)
        dialog.setWindowTitle("导出 MP4")
        dialog.setAutoClose(False)
        dialog.setMinimumDuration(0)
        dialog.canceled.connect(stop.set)
        self._render_dialog = dialog
        self._cancel_render = stop
        self.btn_export.setEnabled(False)

        def work():
            try:
                def update(index, total):
                    self._bg_signal.emit("render_progress",(index,total))
                render(snapshot,name,progress=update,cancelled=stop.is_set)
                self._bg_signal.emit("render_done",("ok",name))
            except InterruptedError:
                self._bg_signal.emit("render_done",("info","已取消导出"))
            except Exception as exc:
                self._bg_signal.emit("render_done",("error",str(exc)))

        dialog.show()
        threading.Thread(target=work,daemon=True).start()

    def review_shots(self):
        self.stop_play()
        if not self.shot_library:
            self._toast("请先导入带镜头库的工程",tone="warn")
            return
        selected=self._selected_shot_key()
        try:
            from qt_ui.shot_review import ShotReviewDialog
        except ModuleNotFoundError as exc:
            if exc.name!='qt_ui.shot_review':
                raise
            if not selected:
                self._toast("请先在镜头库选择一个镜头",tone="info")
                return
            actions={"标为主角":{"target":True,"skip":False},
                     "标为其他角色":{"target":False,"skip":False},
                     "跳过此镜头":{"skip":True},"恢复自动":None}
            action,ok=QtWidgets.QInputDialog.getItem(self,"复核镜头 "+selected,"用于下次自动初剪",list(actions),0,False)
            if not ok:
                return
            updates={selected:actions[action]}
        else:
            dialog=ShotReviewDialog(deepcopy(self.session.project),deepcopy(self.shot_library),self)
            if selected and hasattr(dialog,'select_shot'):
                dialog.select_shot(selected,ensure_visible=True)
            if dialog.exec()!=QtWidgets.QDialog.DialogCode.Accepted:
                return
            selected=dialog.selected_shot
            updates=dialog.overrides
        try:
            self.shot_library=self.session.review_shots(self.shot_library,updates)
        except (KeyError,ValueError,TypeError) as exc:
            self._toast("镜头标记无效",str(exc),tone="error")
            return
        self.shot_filter.clear()
        self._refresh_all()
        matches=self.shot_tree.findItems(selected or "",QtCore.Qt.MatchFlag.MatchExactly,0)
        if matches:
            self.shot_tree.setCurrentItem(matches[0])
        if updates:
            self._toast("已更新镜头标记","保存工程可保留标记。另存选材方案后可重新初剪，当前时间线保持不变。",tone="ok")

    def save_review_plan(self):
        import shot_vision
        try:
            plan=shot_vision.review_plan(self.session.project)
            path,_=QtWidgets.QFileDialog.getSaveFileName(self,"导出选材方案","reviewed-materials.json",
                  "JSON (*.json)",options=QtWidgets.QFileDialog.Option.DontConfirmOverwrite)
            if not path:
                return
            with Path(path).open('x',encoding='utf8') as f:
                json.dump(plan,f,ensure_ascii=False,indent=2)
            self._toast("已保存复核方案","在自动初剪中导入该方案即可重新选镜。",tone="ok")
        except (ValueError,OSError) as exc:
            self._toast("无法保存方案",str(exc),tone="warn")

    def transition_check(self):
        from qt_ui.mad_quality import TransitionDialog
        self.stop_play()
        if not self.session.video_clips:
            self._toast("请先打开对应的 MAD 工程",tone="warn")
            return
        video,_=QtWidgets.QFileDialog.getOpenFileName(self,"选择当前时间线的成片","","视频 (*.mp4 *.mov *.mkv *.avi *.webm)")
        if video:
            dialog=TransitionDialog(self,video)
            dialog.start()
            dialog.exec()

    def review_cues(self):
        import quality
        from qt_ui.cue_review import CueReviewDialog
        self.stop_play()
        try:
            project = deepcopy(self.session.project)
            report = quality.inspect(project,self.shot_library)
            if not report['lyric_cues']:
                self._toast("没有歌词意象记录","请使用带时间轴的歌词和场景识别重新初剪。",tone="warn")
                return
            dlg = CueReviewDialog(project,deepcopy(self.shot_library),report,self)
            if dlg.exec()!=QtWidgets.QDialog.DialogCode.Accepted:
                return
            if self.session.project != project:
                raise ValueError('工程已变化，请重新打开对照表')
            if dlg.replacements:
                self.session.replace_cue_shots(self.shot_library,dlg.replacements)
                self._refresh_all()
                self._toast("已换镜",f"共 {len(dlg.replacements)} 段，可一次撤销。保存工程后生效。",tone="ok")
            if dlg.selected_frame is not None:
                self.seek_frame(dlg.selected_frame)
        except (KeyError,ValueError,IndexError) as exc:
            self._toast("意象复核失败",str(exc),tone="warn")

    def _quality(self):
        from qt_ui.mad_quality import QualityDialog
        self.stop_play()
        if not self.session.video_clips:
            self._toast("没有可检查的视频片段",tone="warn")
            return
        self._audit=QualityDialog(self)
        self._audit.show()

    def _show_export_menu(self) -> None:
        menu = FrostedMenu(self)
        menu.add_header("输出前检查")
        menu.add_action("歌词与镜头对照…", self.review_cues, "按关键词跳转，批量替换候选镜头")
        menu.add_action("成片转场检查…", self.transition_check, "选择已导出的视频，检查转场闪帧和片尾")
        menu.add_action("时间线与源帧质检…",self._quality,"检查重复、长度、转场边缘、角标和角色，双击问题定位")
        menu.add_header("直接生成视频")
        menu.add_action("MP4 · 1080p 60 fps", self._render_mp4, "使用内置 FFmpeg，混合当前启用的音轨")
        menu.add_separator()
        menu.add_header("导出剪辑工程")
        menu.add_action("导出全部工程", lambda: self._quick_export(list(interchange.EXPORT_TARGETS.keys())), "PR XML + 达芬奇 FCPXML + AU .sesx + AE.jsx + EDL")
        menu.add_action("合并 AE 工程 (剪辑 + 字幕 .jsx)…", lambda: self._export_merged_nle("ae"), "将第 5 步可编辑扫色字幕合成自动叠入 MASTER 60fps")
        menu.add_action("合并 PR 工程 (剪辑 + 字幕 XML / SRT)…", lambda: self._export_merged_nle("pr", render_alpha=False), "写入歌词标记、SRT 与 AE Dynamic Link 脚本")
        menu.add_action("合并 PR 工程 (含透明字幕轨 .mov)…", lambda: self._export_merged_nle("pr", render_alpha=True), "渲染透明 Alpha 扫色字幕 .mov 并挂载到 PR V2 轨")
        menu.add_separator()
        menu.add_action("Premiere Pro FCP7 XML (.xml)", lambda: self._quick_export(["pr_xml"]), "免 AE Bridge 直接导入 PR")
        menu.add_action("达芬奇 DaVinci FCPXML (.fcpxml)", lambda: self._quick_export(["fcpxml"]), "完整保留帧率、音频增益与歌词标记")
        menu.add_action("Adobe Audition 多轨工程 (.sesx)", lambda: self._quick_export(["au_sesx"]), "含对齐偏移、LUFS 增益与 48kHz Cue 标记")
        menu.add_action("After Effects 脚本 (AE.jsx)", lambda: self._quick_export(["ae_jsx"]), "生成 CUT + MASTER 60fps 合成")
        menu.add_action("通用 CMX 3600 EDL (.edl)", lambda: self._quick_export(["edl"]), "通用时间表")
        menu.add_separator()
        menu.add_header("在本机软件打开")
        menu.add_action("导出并用 Premiere Pro 打开 (.xml)", lambda: self.launch_local_nle("premiere"), "直接启动本机 Premiere Pro 打开 FCP7 XML")
        menu.add_action("导出并发送脚本到 After Effects (AE.jsx)", lambda: self.launch_local_nle("after_effects"), "自动探测本机 AfterFX.exe")
        menu.add_action("导出并用 Adobe Audition 打开 (.sesx)", lambda: self.launch_local_nle("audition"), "直接启动本机 Audition 打开多轨工程")
        menu.add_action("导出并用达芬奇打开 (.fcpxml)", lambda: self.launch_local_nle("davinci"), "启动本机 DaVinci Resolve")
        menu.add_action("通过 AE Bridge 发送到 Premiere Pro", lambda: self.launch_adobe("PR"))
        menu.popup_under(self.btn_export)

    def _show_local_nle_menu(self) -> None:
        menu = FrostedMenu(self)
        menu.add_header("在本机软件打开")
        tools_map = {t["key"]: t for t in nle_launcher.available_tools()}
        for key, label, desc in [
            ("premiere", "Premiere Pro (.xml)", "写出 FCP7 XML 并用 PR 打开"),
            ("after_effects", "After Effects (AE.jsx)", "写出 AE.jsx 并发送到 AE"),
            ("audition", "Adobe Audition (.sesx)", "写出多轨 .sesx 并用 AU 打开"),
            ("davinci", "DaVinci Resolve (.fcpxml)", "写出 FCPXML 并用达芬奇打开"),
        ]:
            found = tools_map.get(key, {}).get("found", False)
            sub = desc if found else "未安装（可在第 1 步指定）"
            menu.add_action(f"{'✓ ' if found else '○ '}{label}", lambda k=key: self.launch_local_nle(k), sub)
        menu.add_separator()
        menu.add_action("通过 AE Bridge 发送到 Premiere Pro", lambda: self.launch_adobe("PR"), "使用 PR.jsx 经由 After Effects 桥接")
        menu.popup_under(self.btn_local_nle)

    def _show_timeline_context_menu(self, global_pos: QtCore.QPoint, clip_id: str | None) -> None:
        menu = FrostedMenu(self)
        menu.add_header(f"时间轴操作" + (f" · {clip_id}" if clip_id else ""))
        menu.add_action("在播放头处切割片段", self.split_at_playhead, shortcut="S")
        menu.add_action("在播放头添加标记", self.add_marker_at_playhead, shortcut="M")
        if clip_id:
            menu.add_separator()
            menu.add_action("设为柔和推拉 (push)", lambda: self._quick_effect(clip_id, "push"))
            menu.add_action("设为叠化过渡 (dissolve)", lambda: self._quick_effect(clip_id, "dissolve"))
            menu.add_action("设为硬切 (cut)", lambda: self._quick_effect(clip_id, "cut"))
            menu.add_separator()
            menu.add_action("删除此片段（延展相邻镜头）", self.delete_selected_clip, shortcut="Del", danger=True)
        menu.popup_at(global_pos)

    def _quick_effect(self, clip_id: str, eff: str) -> None:
        res = self.session.apply_op({"op": "set_clip_props", "clip_id": clip_id, "effect": eff})
        self._refresh_all()
        self._toast("已更新效果", res["summary"], tone="ok")

    # ------------------------------------------------------------------ Load / Save / Watch
    def _on_ctx_mad(self, path: str) -> None:
        if path and Path(path).is_file() and (self.session.path is None or Path(path).resolve() != self.session.path):
            self.open_project_file(path, silent=True)

    def _browse_open(self, pattern: str) -> None:
        init = str(self.ctx.working_dir()) if self.ctx else str(MAD_DIR)
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "打开或导入工程", init, f"支持工程 ({pattern});;所有文件 (*.*)")
        if path:
            try:
                self.open_project_file(path)
            except Exception as exc:
                self._toast("无法打开工程", str(exc), tone="error")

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
        self._external_noticed = False
        if self.ctx is not None and self.session.path:
            self.ctx.update(mad_project_file=str(self.session.path))
        self._load_waveforms_async()
        self._refresh_all()
        if not silent:
            project = self.session.project
            skipped = project.get("metadata", {}).get("skipped_assets", [])
            if skipped:
                names = "、".join(Path(item["path"]).name for item in skipped[:3])
                self._toast(f"初剪跳过了 {len(skipped)} 份无法解码的素材", names, tone="warn")
            marks = sum(m.get("kind") == "lyric" for m in project.get("markers", []))
            summary = "意象未分析"
            if (project.get("metadata", {}).get("vision") or {}).get("enabled"):
                summary = "场景识别已启用，意象命中见质检"
            self._toast("已载入 MAD 工程", f"{len(self.session.video_clips)} 片段 · {len(self.session.audio_tracks)} 音轨 · 歌词标记 {marks} · {summary}", tone="ok")

    def save_project(self) -> Path | None:
        target = self.session.path
        if target is None:
            init = str((self.ctx.working_dir() if self.ctx else MAD_DIR) / "mad_project.json")
            chosen, _ = QtWidgets.QFileDialog.getSaveFileName(self, "保存 歌紡ぎ MAD 工程", init, "歌紡ぎ MAD 工程 (*.json)")
            if not chosen:
                return None
            target = Path(chosen)
        try:
            saved = self.session.save(target, also_write_legacy=True)
        except FileExistsError as exc:
            self._toast("工程保存冲突", str(exc), tone="warn")
            chosen, _ = QtWidgets.QFileDialog.getSaveFileName(
                self, "另存到新目录以保留原工程", str(target.parent / "副本" / "mad_project.json"),
                "歌紡ぎ MAD 工程 (*.json)")
            if not chosen:
                return None
            try:
                saved = self.session.save(chosen, also_write_legacy=True)
            except (OSError, ValueError) as error:
                self._toast("未能另存工程", str(error), tone="error")
                return None
        except (OSError, ValueError) as exc:
            self._toast("未能保存工程", str(exc), tone="error")
            return None
        if self.ctx is not None:
            self.ctx.update(mad_project_file=str(saved))
        self._refresh_header()
        try:
            differences = self.session.compare_with_disk()["changes"]
        except (OSError, ValueError, TypeError) as exc:
            self._toast("文件已写入，重开检查失败", str(exc), tone="warn")
        else:
            if differences:
                self._toast("文件已写入，请复核重开差异",
                            f"共 {len(differences)} 处，首项为 {differences[0]['summary']}", tone="warn")
            else:
                self._toast("工程已保存", f"{saved.name}（重开核对一致，已同步 timeline.json）", tone="ok")
        return saved

    def _check_external_change(self) -> None:
        if not self.session.has_external_change():
            return
        if not self.session.dirty:
            try:
                self.session.reload_from_disk()
            except (OSError, ValueError, TypeError) as exc:
                if not self._external_noticed:
                    self._toast("外部工程无法读取，保留当前时间线", str(exc), tone="warn")
                    self._external_noticed = True
                return
            self._external_noticed = False
            self.shot_library = ir.load_shot_library(self.session.project, self.session.path)
            self._load_waveforms_async()
            self._refresh_all()
            self.sync_badge.setText("已刷新 ✓")
            self.sync_badge.set_variant("soft")
            self._toast("Agent 已更新工程", "检测到外部 AI Agent 修改了工程文件，时间轴已自动刷新。", tone="info")
        elif not self._external_noticed:
            self._external_noticed = True
            self.sync_badge.setText("有更新 · 刷新")
            self.sync_badge.set_variant("primary")
            self._toast("外部工程已更新", "你有未保存修改，可点击右上角按钮刷新磁盘版本。", tone="warn")

    def reload_external_change(self) -> None:
        if not self.session.path or not self.session.path.is_file():
            self._toast("尚未绑定磁盘工程", "请先打开或保存一个 MAD 工程。", tone="info")
            return
        if self.session.dirty:
            try:
                differences = self.session.compare_with_disk()["changes"]
            except (OSError, ValueError, TypeError) as exc:
                self._toast("无法核对磁盘工程", str(exc), tone="warn")
                return
            dialog = QtWidgets.QMessageBox(self)
            dialog.setWindowTitle("刷新工程")
            dialog.setText(f"当前时间线与磁盘有 {len(differences)} 处差异。放弃未保存修改并重新载入？")
            if differences:
                dialog.setDetailedText("\n".join(d["summary"] for d in differences))
            dialog.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No)
            dialog.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
            if dialog.exec() != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        self.session.reload_from_disk()
        self.shot_library = ir.load_shot_library(self.session.project, self.session.path)
        self._external_noticed = False
        self.sync_badge.setText("工程同步")
        self.sync_badge.set_variant("ghost")
        self._load_waveforms_async()
        self._refresh_all()
        self._toast("已重新加载最新工程", str(self.session.path.name), tone="ok")

    # ------------------------------------------------------------------ Waveforms & Background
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
                    self._bg_signal.emit("waveform", (ap, wf))
                except Exception:
                    pass

        threading.Thread(target=_job, daemon=True).start()

    def _on_bg_result(self, kind: str, payload: Any) -> None:
        if kind == "render_progress":
            index,total = payload
            if not self._cancel_render.is_set():
                self._render_dialog.setLabelText(f"正在导出第 {index+1} / {total} 段")
                self._render_dialog.setValue(index)
        elif kind == "render_done":
            self._render_dialog.reset()
            self._render_dialog.deleteLater()
            self.btn_export.setEnabled(True)
            tone,message = payload
            if tone == "ok" and self.ctx and self.ctx.project_file == self._render_song:
                self.ctx.update(exports={**self.ctx.exports, "mad_video":message})
            self._toast({"ok":"视频已导出","info":"导出已停止","error":"导出失败"}[tone],message,tone=tone)
        elif kind == "waveform":
            ap, wf = payload
            self.waveforms[ap] = wf
            self.timeline.update()
        elif kind == "op_ok":
            self._refresh_all()
            self._toast("处理完成", str(payload), tone="ok")
        elif kind == "op_err":
            self._toast("操作失败", str(payload), tone="error")

    # ------------------------------------------------------------------ Refresh
    def _refresh_header(self) -> None:
        mark = " *" if self.session.dirty else ""
        self.summary_lbl.setText(
            f"{len(self.session.video_clips)} 镜头 · {self.session.project.get('duration_sec', 0):.1f}s · {self.session.project.get('bpm', 120):.1f} BPM{mark}"
        )
        self.summary_lbl.setToolTip(str(self.session.path or self.session.project.get("name", "")))
        self.btn_undo.setEnabled(self.session.can_undo)
        self.btn_redo.setEnabled(self.session.can_redo)

    def _refresh_all(self) -> None:
        self._refresh_header()
        self._refresh_clip_inspector()
        self._refresh_shot_list()
        self._refresh_audio_list()
        self.timeline.recalc_size()
        self.timeline.update()
        self._render_monitor()

    def _refresh_clip_inspector(self) -> None:
        if not self.selected_clip_id:
            self.clip_info_lbl.setText("未选中片段。")
            return
        try:
            idx, c = self.session.find_clip(self.selected_clip_id)
        except KeyError:
            self.selected_clip_id = None
            return
        fps = self.session.fps
        s0 = c["start"] / fps
        ls = c["length"] / fps
        self.clip_info_lbl.setText(f"#{idx + 1} ({c['id']}) 镜头 {c['shot']} · {s0:.2f}s–{s0 + ls:.2f}s ({c['length']} 帧) · 源入点 F{c['frame']}")
        self.c_effect.setCurrentText(c.get("effect", "cut"))
        self.c_scale.setValue(float(c.get("scale", 100.0)))
        self.c_trans.setValue(int(c.get("transition_in", 0)))
        self.c_lyric.setText(c.get("lyric", ""))
        self.c_note.setText(c.get("note", ""))

    def _refresh_shot_list(self) -> None:
        self.shot_tree.clear()
        q = self.shot_filter.text().strip().lower()
        import shot_vision
        for key, s in self.shot_library.items():
            info=s.get('vision',{})
            label=shot_vision.label(info)
            if q and q not in (key+' '+label).lower():
                continue
            span = int(s["end"]) - int(s["start"])
            it = QtWidgets.QTreeWidgetItem([key, str(span), f"{float(s.get('motion', 0)):.2f}",label])
            it.setToolTip(3,label)
            it.setData(0, QtCore.Qt.ItemDataRole.UserRole, key)
            self.shot_tree.addTopLevelItem(it)

    def _refresh_audio_list(self) -> None:
        self.audio_tree.clear()
        for tr in self.session.audio_tracks:
            off_ms = f"{float(tr.get('offset_sec', 0)) * 1000:+.0f}"
            gain = f"{float(tr.get('gain_db', 0)):+.1f}"
            lufs = f"{tr['lufs']:.1f}" if tr.get("lufs") is not None else "--"
            name = ("[静音] " if tr.get("mute") else "") + str(tr.get("name") or tr["id"])
            it = QtWidgets.QTreeWidgetItem([tr["id"], name, off_ms, gain, lufs])
            it.setData(0, QtCore.Qt.ItemDataRole.UserRole, tr["id"])
            self.audio_tree.addTopLevelItem(it)

    # ------------------------------------------------------------------ Monitor & Playback
    def _render_monitor(self, *, schedule=True) -> None:
        fps = self.session.fps
        sec = self.playhead_frame / fps
        self.tc_lbl.setText(ir.format_tc(sec, fps))

        videos = self.session.project["media"]["videos"]
        self._decoder.set_video_sources(videos)
        idx, clip = self.session.clip_at_frame(self.playhead_frame)
        if clip is None:
            self._monitor_batch = self._recent_batch = None
            self.monitor_lbl.clear()
            self.clip_badge_lbl.setText("空白区间")
            self.lyric_lbl.setText("")
            return

        self.clip_badge_lbl.setText(f"#{idx + 1} · {clip['id']} · 镜头 {clip['shot']} · {clip['effect']}")
        lyric = clip.get("lyric", "")
        if not lyric and self.session.markers:
            for m in reversed(self.session.markers):
                if float(m["time"]) <= sec + 0.05:
                    lyric = m["name"]
                    break
        self.lyric_lbl.setText(lyric)

        layers = list(preview_layers(self.session.video_clips, idx, self.playhead_frame, fps, videos, self.shot_library))
        scene = tuple((layer["id"], path) for path, _, _, layer, _, _ in layers)
        keys = tuple((path, pos) for path, pos, *_ in layers)
        batch = (self.playhead_frame, scene, keys)
        self._monitor_batch = batch
        frames = [self._decoder.get_cached(*key) for key in keys]
        missing = [layer[:3] for layer, pm in zip(layers, frames) if pm is None]
        playing = self._play_timer.isActive()
        warm = ()
        cut = clip["start"] + clip["length"]
        if schedule and playing and 0 < cut - self.playhead_frame <= round(fps * 1.65):
            next_idx, _ = self.session.clip_at_frame(cut)
            if next_idx is not None:
                at_cut = list(preview_layers(self.session.video_clips, next_idx, cut, fps, videos, self.shot_library))
                warm = tuple(l[:3] for l in at_cut[-1:] if self._decoder.native(l[0])
                             and self._decoder.get_cached(*l[:2]) is None)
        if schedule and missing:
            self._decoder.request(batch, missing, playing=playing, warm=warm)
        elif schedule and playing:
            # Proxy sources keep their old burst/lookahead. The native forward
            # pipe must not skip unpainted frames to chase a dot farther ahead.
            ahead = min(self.playhead_frame + max(1, round(fps * .2)), cut)
            next_idx, _ = self.session.clip_at_frame(ahead)
            future = (preview_layers(self.session.video_clips, next_idx, ahead, fps, videos, self.shot_library)
                      if next_idx is not None else ())
            needed = [l[:3] for l in future if not self._decoder.native(l[0])
                      and self._decoder.get_cached(*l[:2]) is None]
            if needed or warm:
                self._decoder.request(None, needed, playing=True, warm=warm)
        if not missing:
            self._recent_batch = batch
        elif self._can_use_recent(self._recent_batch):
            # Both layers must come from the same tick. Animate their effects
            # and blend weight against the live audio clock.
            recent = [self._decoder.get_cached(*key) for key in self._recent_batch[2]]
            if all(pm is not None for pm in recent):
                frames = recent
        composite = None
        for (path, pos, rate, layer, local, alpha), pm in zip(layers, frames):
            if pm is None:
                pm = self._decoder.get_storyboard_pixmap(path, layer.get("shot", ""))
            if pm is None:
                # Hold the last composite while playing, never show a single
                # layer at full opacity or flash black at a slow cut.
                if not playing:
                    self.monitor_lbl.clear()
                return
            pm = _preview_effects(pm, layer, local, fps)
            if composite is None:
                composite = pm
            else:
                composite = composite.copy()
                painter = QtGui.QPainter(composite)
                try:
                    painter.setOpacity(alpha)
                    painter.drawPixmap(composite.rect(), pm)
                finally:
                    painter.end()
        if composite is not None:
            self._paint_pixmap(composite)
        else:
            self.monitor_lbl.clear()

    def _can_use_recent(self, batch):
        return (batch is not None and self._monitor_batch is not None
                and self._play_timer.isActive() and batch[1] == self._monitor_batch[1]
                and 0 <= self.playhead_frame - batch[0] <= self.session.fps * .3)

    def _on_frames_ready(self, batch, images):
        self._decoder.cache_frames(images)
        if self._monitor_batch is None:
            return
        if batch == self._monitor_batch or self._can_use_recent(batch):
            if all(self._decoder.get_cached(*key) is not None for key in batch[2]):
                self._recent_batch = batch
        elif not any(key in images for key in self._monitor_batch[2]):
            return
        self._render_monitor(schedule=False)

    def _paint_pixmap(self, pm: QtGui.QPixmap) -> None:
        sz = self.monitor_lbl.size()
        if sz.width() > 20 and sz.height() > 20:
            scaled = pm.scaled(sz, QtCore.Qt.AspectRatioMode.KeepAspectRatio, QtCore.Qt.TransformationMode.SmoothTransformation)
            self.monitor_lbl.setPixmap(scaled)

    def toggle_play(self) -> None:
        if self._play_timer.isActive():
            self.stop_play()
        else:
            self.start_play()

    def start_play(self) -> None:
        total_f = max(1, int(self.session.project.get("duration_frames", 1)))
        if self.playhead_frame >= total_f - 1:
            self.playhead_frame = 0
        fps = self.session.fps
        start_s = self.playhead_frame / fps
        total_s = max(0.2, float(self.session.project.get("duration_sec", total_f / fps)))
        has_audio = self._audio_player.play_from(start_s, self.session.audio_tracks, total_s)
        self._play_wall_fallback = None if has_audio else (time.perf_counter(), start_s)
        self.play_btn.setText("⏸ 暂停")
        self._play_timer.start()

    def _on_play_tick(self) -> None:
        fps = self.session.fps
        total_f = max(1, int(self.session.project.get("duration_frames", 1)))
        if self._audio_player.is_playing:
            cur_s = self._audio_player.current_time()
        elif self._play_wall_fallback is not None:
            t0, s0 = self._play_wall_fallback
            cur_s = s0 + (time.perf_counter() - t0)
        else:
            self.stop_play()
            return
        nf = int(round(cur_s * fps))
        if nf >= total_f:
            self.playhead_frame = total_f - 1
            self.stop_play()
            self._render_monitor()
            self.timeline.update()
            return
        if nf != self.playhead_frame:
            self.playhead_frame = nf
            self._render_monitor()
            self.timeline.update()

    def stop_play(self) -> None:
        was_playing = self._play_timer.isActive()
        self._play_timer.stop()
        self._audio_player.stop()
        self._play_wall_fallback = None
        self.play_btn.setText("▶ 播放")
        if was_playing:
            self._render_monitor()

    def seek_frame(self, frame: int) -> None:
        self._recent_batch = None
        was = self._play_timer.isActive()
        if was:
            self.stop_play()
        total = max(1, int(self.session.project.get("duration_frames", 1)))
        self.playhead_frame = max(0, min(total - 1, int(frame)))
        _, c = self.session.clip_at_frame(self.playhead_frame)
        if c is not None and c["id"] != self.selected_clip_id:
            self.selected_clip_id = c["id"]
            self._refresh_clip_inspector()
        self.timeline.update()
        self._render_monitor()
        if was:
            self.start_play()

    def select_clip(self, clip_id: str) -> None:
        self.selected_clip_id = clip_id
        self._refresh_clip_inspector()
        self.timeline.update()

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

    # ------------------------------------------------------------------ Editing Ops
    def undo(self) -> None:
        if self.session.undo():
            self.shot_library=ir.load_shot_library(self.session.project,self.session.path)
            self._refresh_all()

    def redo(self) -> None:
        if self.session.redo():
            self.shot_library=ir.load_shot_library(self.session.project,self.session.path)
            self._refresh_all()

    def _on_trim_requested(self, clip_id: str, edge: str, delta: int, ripple: bool) -> None:
        try:
            op = {"op": "trim_clip", "clip_id": clip_id, "ripple": ripple}
            op["delta_in" if edge == "in" else "delta_out"] = delta
            res = self.session.apply_op(op)
            self._refresh_all()
            self._toast("已修剪片段", res["summary"], tone="info")
        except Exception as exc:
            self._toast("修剪未生效", str(exc), tone="warn")

    def _on_marker_dblclick(self, marker_id: str | None, sec: float) -> None:
        if marker_id:
            mk = next((m for m in self.session.markers if m["id"] == marker_id), None)
            if not mk:
                return
            txt, ok = QtWidgets.QInputDialog.getText(self, "编辑标记", "标记内容（留空删除）：", text=mk["name"])
            if not ok:
                return
            if txt.strip():
                self.session.apply_op({"op": "update_marker", "marker_id": marker_id, "name": txt.strip()})
            else:
                self.session.apply_op({"op": "delete_marker", "marker_id": marker_id})
            self._refresh_all()
        else:
            self.playhead_frame = int(round(sec * self.session.fps))
            self.add_marker_at_playhead()

    def split_at_playhead(self) -> None:
        try:
            res = self.session.apply_op({"op": "split_clip", "at_frame": self.playhead_frame})
            self.selected_clip_id = res["right_id"]
            self._refresh_all()
            self._toast("已切割片段", res["summary"], tone="ok")
        except Exception as exc:
            self._toast("无法切割", str(exc), tone="warn")

    def delete_selected_clip(self) -> None:
        if not self.selected_clip_id:
            return
        try:
            res = self.session.apply_op({"op": "delete_clip", "clip_id": self.selected_clip_id, "extend_neighbor": True})
            self.selected_clip_id = self.session.video_clips[0]["id"] if self.session.video_clips else None
            self._refresh_all()
            self._toast("已删除片段", res["summary"] + "（已延展相邻镜头）", tone="info")
        except Exception as exc:
            self._toast("无法删除", str(exc), tone="warn")

    def add_marker_at_playhead(self) -> None:
        t = round(self.playhead_frame / self.session.fps, 3)
        txt, ok = QtWidgets.QInputDialog.getText(self, "添加标记", f"在 {t:.2f}s 添加标记名称：")
        if ok and txt.strip():
            res = self.session.apply_op({"op": "add_marker", "time": t, "name": txt.strip(), "kind": "cue"})
            self._refresh_all()
            self._toast("已添加标记", res["summary"], tone="ok")

    def apply_source_scale(self) -> None:
        if not self.selected_clip_id:
            return
        clip_id = self.selected_clip_id
        count = len(self.session.source_scale_targets(clip_id))
        if not count:
            self._toast("缩放未生效", "没有可调整的未锁定片段", tone="warn")
            return
        scale = self.c_scale.value()
        answer = QtWidgets.QMessageBox.question(
            self, "缩放同源片段",
            f"将同一素材的 {count} 个未锁定片段统一设为 {scale:g}%？\n"
            "放大会裁掉边缘，可能降低清晰度。100% 恢复原构图。\n"
            "只应用缩放，其他未应用的编辑将重置。可一次撤销。")
        if answer == QtWidgets.QMessageBox.StandardButton.Yes:
            result = self.session.apply_op({"op": "set_source_scale", "clip_id": clip_id, "scale": scale})
            self._refresh_all()
            self._toast("缩放已更新", result["summary"], tone="ok")

    def apply_clip_inspector(self) -> None:
        if not self.selected_clip_id:
            return
        res = self.session.apply_op({
            "op": "set_clip_props",
            "clip_id": self.selected_clip_id,
            "effect": self.c_effect.currentText(),
            "scale": self.c_scale.value(),
            "transition_in": self.c_trans.value(),
            "lyric": self.c_lyric.text(),
            "note": self.c_note.text(),
        })
        self._refresh_all()
        self._toast("片段已更新", res["summary"], tone="ok")

    def slip_selected(self, delta: int) -> None:
        if not self.selected_clip_id:
            return
        res = self.session.apply_op({"op": "slip_clip", "clip_id": self.selected_clip_id, "delta_frame": delta})
        self._refresh_all()
        self._toast("已滑移源帧", res["summary"], tone="info")

    def move_selected(self, step: int) -> None:
        if not self.selected_clip_id:
            return
        idx, _ = self.session.find_clip(self.selected_clip_id)
        target = max(0, min(len(self.session.video_clips) - 1, idx + step))
        if target == idx:
            return
        res = self.session.apply_op({"op": "move_clip", "clip_id": self.selected_clip_id, "target_index": target})
        self._refresh_all()
        self._toast("已调整顺序", res["summary"], tone="info")

    # ------------------------------------------------------------------ Shot Bin & Audio Ops
    def _selected_shot_key(self) -> str | None:
        it = self.shot_tree.currentItem()
        return it.data(0, QtCore.Qt.ItemDataRole.UserRole) if it else None

    def _on_shot_pick(self) -> None:
        key = self._selected_shot_key()
        if not key or key not in self.shot_library:
            return
        s = self.shot_library[key]
        vids = self.session.project["media"]["videos"]
        vpath = vids[s["source"]]["path"] if 0 <= int(s.get("source", 0)) < len(vids) else ""
        pm = self._decoder.get_storyboard_pixmap(vpath, key)
        if pm is not None:
            self.shot_preview_lbl.setPixmap(pm.scaled(self.shot_preview_lbl.size(), QtCore.Qt.AspectRatioMode.KeepAspectRatio, QtCore.Qt.TransformationMode.SmoothTransformation))
        else:
            self.shot_preview_lbl.setText(f"镜头 {key} (F{s['start']}–F{s['end']})")

    def replace_with_selected_shot(self) -> None:
        key = self._selected_shot_key()
        if not key or not self.selected_clip_id:
            self._toast("请先选择片段和目标镜头", "在时间轴选中片段，再在镜头库中点选镜头。", tone="warn")
            return
        res = self.session.apply_op({"op": "replace_shot", "clip_id": self.selected_clip_id, "shot": key})
        self._refresh_all()
        self._toast("已替换镜头", res["summary"], tone="ok")

    def append_selected_shot(self) -> None:
        key = self._selected_shot_key()
        if not key:
            return
        s = self.shot_library[key]
        span = max(24, min(60, int(s["end"]) - int(s["start"])))
        res = self.session.apply_op({"op": "insert_clip", "shot": key, "source": int(s["source"]), "frame": int(s["start"]), "length": span})
        self.selected_clip_id = res["clip_id"]
        self._refresh_all()
        self._toast("已追加镜头", res["summary"], tone="ok")

    def _selected_audio_id(self) -> str | None:
        it = self.audio_tree.currentItem()
        if it:
            return it.data(0, QtCore.Qt.ItemDataRole.UserRole)
        return self.session.audio_tracks[-1]["id"] if self.session.audio_tracks else None

    def add_audio_track_dialog(self) -> None:
        init = str(self.ctx.working_dir()) if self.ctx else str(MAD_DIR)
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "添加音频轨道", init, "音频 (*.wav *.flac *.mp3 *.m4a *.aac *.ogg);;所有文件 (*.*)")
        if path:
            res = self.session.apply_op({"op": "add_audio_track", "path": path})
            self._load_waveforms_async()
            self._refresh_all()
            self._toast("已添加音轨", res["summary"], tone="ok")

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
            self._toast("需要至少 2 条音轨", "请先添加伴奏/人声等音轨再与 A1 波形对齐。", tone="warn")
            return
        ref_id = self.session.audio_tracks[0]["id"]
        if aid == ref_id:
            aid = self.session.audio_tracks[1]["id"]
        self._toast("正在计算波形偏移…", f"互相关对齐 {aid} 相对 {ref_id}", tone="info")

        def _work():
            try:
                res = self.session.apply_op({"op": "align_audio", "ref_track_id": ref_id, "target_track_id": aid})
                self._bg_signal.emit("op_ok", res["summary"])
            except Exception as exc:
                self._bg_signal.emit("op_err", str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def match_selected_audio_lufs(self) -> None:
        aid = self._selected_audio_id()
        if not aid:
            return
        ref_id = self.session.audio_tracks[0]["id"] if len(self.session.audio_tracks) >= 2 and aid != self.session.audio_tracks[0]["id"] else None
        self._toast("正在测量 EBU R128 响度…", f"计算 {aid} 防削波安全增益", tone="info")

        def _work():
            try:
                res = self.session.apply_op({"op": "match_loudness", "ref_track_id": ref_id, "target_track_id": aid, "target_lufs": None if ref_id else -14.0})
                self._bg_signal.emit("op_ok", res["summary"])
            except Exception as exc:
                self._bg_signal.emit("op_err", str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def export_au_quick(self) -> None:
        out_dir = self.session.path.parent if self.session.path else (self.ctx.working_dir() if self.ctx else MAD_DIR)
        target, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出 Adobe Audition 多轨工程", str(out_dir / "MAD_audition.sesx"), "Audition 工程 (*.sesx)")
        if not target:
            return
        saved = interchange.export_audition_sesx(self.session.project, target)
        if self.ctx is not None:
            ex = dict(self.ctx.exports)
            ex["au_sesx"] = str(saved)
            self.ctx.update(exports=ex)
        self._toast("已导出 Audition 工程", saved.name, tone="ok")

    def import_au_sync(self) -> None:
        init = str(self.session.path.parent) if self.session.path else str(MAD_DIR)
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "从 Audition (.sesx) 同步", init, "Audition 工程 (*.sesx)")
        if not path:
            return
        merged = interchange.import_audition_sesx(path, base_project=self.session.project)
        self.session._snapshot()
        self.session.project = merged
        self.session._dirty = True
        self._load_waveforms_async()
        self._refresh_all()
        self._toast("已从 Audition 同步", Path(path).name, tone="ok")

    def _export_merged_nle(self, mode: str, *, render_alpha: bool = False) -> None:
        import nle_merge
        import n3_model

        lrc = (self.ctx.timed_lrc or self.ctx.active_lyrics()) if self.ctx is not None else ""
        if not lrc or not Path(lrc).is_file():
            lrc, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, "选择逐字打轴 LRC", str(self.ctx.working_dir() if self.ctx else MAD_DIR), "LRC 歌词 (*.lrc *.txt)"
            )
            if not lrc:
                return
        out_dir = self.session.path.parent if self.session.path else (self.ctx.working_dir() if self.ctx else MAD_DIR)
        chosen = QtWidgets.QFileDialog.getExistingDirectory(self, "选择合并工程导出目录", str(out_dir))
        if not chosen:
            return

        sk = nle_merge.style_kwargs_from_context(self.ctx)
        saved_nico = self.ctx.get_extra("nicokara_studio") if self.ctx is not None else None
        nico_cfg = n3_model.NicoKaraConfig.from_dict(saved_nico) if isinstance(saved_nico, dict) else n3_model.default_config()
        if self.ctx is not None and self.ctx.cue_font_file:
            nico_cfg.cue_font_file = self.ctx.cue_font_file
        proj_copy = deepcopy(self.session.project)

        if mode == "ae":
            try:
                out_jsx = Path(chosen) / "MAD_with_Subtitles_AE.jsx"
                res = nle_merge.export_merged_ae_jsx(
                    lrc,
                    out_jsx,
                    mad_project=proj_copy,
                    style_kwargs=sk,
                    overwrite=False,
                )
                if self.ctx is not None:
                    ex = dict(self.ctx.exports)
                    ex["ae_merged_jsx"] = res["output"]
                    self.ctx.update(exports=ex)
                self._toast("AE 合并工程已导出", f"{Path(res['output']).name}（共 {res['line_count']} 句字幕）", tone="ok")
                os.startfile(chosen)
            except Exception as exc:
                self._toast("AE 合并导出失败", str(exc), tone="error")
            return

        if not render_alpha:
            try:
                res = nle_merge.export_merged_pr_bundle(
                    lrc,
                    chosen,
                    mad_project=proj_copy,
                    nico_config=nico_cfg,
                    style_kwargs=sk,
                    render_alpha_mov=False,
                )
                if self.ctx is not None:
                    ex = dict(self.ctx.exports)
                    ex["pr_merged_xml"] = res["pr_xml"]
                    ex["pr_subtitles_srt"] = res["srt"]
                    ex["ae_merged_jsx"] = res["ae_jsx"]
                    self.ctx.update(exports=ex)
                self._toast(
                    "PR / AE 合并工程已导出",
                    " ".join(res["warnings"]) or f"已写出合并 XML（含 {res['lyric_markers_added']} 条歌词标记）、SRT 与 AE 合并脚本",
                    tone="ok",
                )
                os.startfile(chosen)
            except Exception as exc:
                self._toast("PR 合并导出失败", str(exc), tone="error")
            return

        # Background render for transparent Alpha .mov + PR V2 XML
        self._toast("正在渲染透明字幕轨并合并 PR 工程…", "完成后自动打开导出目录。", tone="info")

        def _work():
            try:
                res = nle_merge.export_merged_pr_bundle(
                    lrc,
                    chosen,
                    mad_project=proj_copy,
                    nico_config=nico_cfg,
                    style_kwargs=sk,
                    render_alpha_mov=True,
                )
                QtCore.QTimer.singleShot(0, self, lambda r=res: self._on_merged_pr_done(r, "", chosen))
            except Exception as exc:
                msg = str(exc)
                QtCore.QTimer.singleShot(0, self, lambda e=msg: self._on_merged_pr_done(None, e, chosen))

        threading.Thread(target=_work, daemon=True).start()

    def _on_merged_pr_done(self, res: dict[str, Any] | None, err: str, chosen: str) -> None:
        if err or not res:
            self._toast("PR 合并渲染失败", err or "未知错误", tone="error")
            return
        if self.ctx is not None:
            ex = dict(self.ctx.exports)
            ex["pr_merged_xml"] = res["pr_xml"]
            ex["pr_subtitles_srt"] = res["srt"]
            ex["ae_merged_jsx"] = res["ae_jsx"]
            if res.get("alpha_mov"):
                ex["pr_subtitle_alpha_mov"] = res["alpha_mov"]
            self.ctx.update(exports=ex)
        self._toast("PR 含透明字幕轨合并完成", " ".join(res["warnings"]) or f"{Path(res['pr_xml']).name}（已写入 V2 透明字幕轨）", tone="ok")
        try:
            os.startfile(chosen)
        except OSError:
            pass

    def _quick_export(self, targets: list[str]) -> None:
        out_dir = self.session.path.parent if self.session.path else (self.ctx.working_dir() if self.ctx else MAD_DIR)
        chosen = QtWidgets.QFileDialog.getExistingDirectory(self, "选择导出目录", str(out_dir))
        if not chosen:
            return
        try:
            res = interchange.export_targets(self.session.project, chosen, targets)
            if self.ctx is not None:
                ex = dict(self.ctx.exports)
                ex.update(res)
                self.ctx.update(exports=ex)
            chosen = str(Path(next(iter(res.values()))).parent)
            warnings = interchange.export_warnings(self.session.project, res)
            self._toast("导出成功", " ".join(warnings) or f"已写出 {len(res)} 份工程文件到 {Path(chosen).name}",
                        tone="warn" if warnings else "ok")
            os.startfile(chosen)
        except Exception as exc:
            self._toast("导出失败", str(exc), tone="error")

    def launch_local_nle(self, tool_key: str) -> None:
        out_dir = self.session.path.parent if self.session.path else (self.ctx.working_dir() if self.ctx else MAD_DIR)
        export_dir = out_dir / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        try:
            if tool_key == "premiere":
                res_map = interchange.export_targets(self.session.project, export_dir, ["pr_xml"])
                file_path = next(iter(res_map.values()))
            elif tool_key == "after_effects":
                file_path = interchange.export_targets(self.session.project, export_dir, ["ae_jsx"])["ae_jsx"]
                res_map = {"ae_jsx": file_path}
            elif tool_key == "audition":
                file_path = interchange.export_targets(self.session.project, export_dir, ["au_sesx"])["au_sesx"]
                res_map = {"audition_sesx": file_path}
            elif tool_key == "davinci":
                res_map = interchange.export_targets(self.session.project, export_dir, ["fcpxml"])
                file_path = next(iter(res_map.values()))
            else:
                self._toast("不支持的软件类型", tool_key, tone="warn")
                return
            if self.ctx is not None:
                ex = dict(self.ctx.exports)
                ex.update(res_map)
                self.ctx.update(exports=ex)
        except Exception as exc:
            self._toast("导出工程失败", str(exc), tone="error")
            return

        res = nle_launcher.launch_tool(tool_key, file_path)
        if res.get("ok"):
            self._toast("已调用本地软件", res.get("message", ""), tone="ok")
            return
        if res.get("needs_setup"):
            chosen, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, f"选择 {res.get('label', tool_key)} 可执行文件", "", "可执行文件 (*.exe);;所有文件 (*.*)"
            )
            if not chosen:
                return
            if self.ctx is not None:
                self.ctx.set_tool_path(tool_key, chosen)
            res2 = nle_launcher.launch_tool(tool_key, file_path, executable=chosen)
            if res2.get("ok"):
                self._toast("已调用本地软件", res2.get("message", ""), tone="ok")
            else:
                self._toast("启动失败", res2.get("error", ""), tone="error")
        else:
            self._toast("无法启动软件", res.get("error", ""), tone="warn")

    def launch_adobe(self, target: str) -> None:
        if target == "AE":
            self.launch_local_nle("after_effects")
            return
        out_dir = self.session.path.parent if self.session.path else (self.ctx.working_dir() if self.ctx else MAD_DIR)
        script = interchange.export_pr_jsx(self.session.project, out_dir / "PR.jsx")[1]
        res = nle_launcher.launch_tool("after_effects", script)
        if res.get("ok"):
            self._toast("已发送至 Adobe", res.get("message", f"已执行脚本 {script.name}"), tone="ok")
            return
        if res.get("needs_setup"):
            chosen, _ = QtWidgets.QFileDialog.getOpenFileName(self, "选择 AfterFX.exe", "", "AfterFX.exe (AfterFX.exe)")
            if not chosen:
                return
            if self.ctx:
                self.ctx.set_tool_path("after_effects", chosen)
            res2 = nle_launcher.launch_tool("after_effects", script, executable=chosen)
            if res2.get("ok"):
                self._toast("已发送至 Adobe", res2.get("message", ""), tone="ok")
                return
            self._toast("启动失败", res2.get("error", ""), tone="error")
        else:
            self._toast("无法启动 After Effects", res.get("error", ""), tone="warn")

    # ------------------------------------------------------------------ Auto-Cut Wizard Dialog
    def open_director(self) -> None:
        from qt_ui.mad_director import DirectorDialog
        self.stop_play()
        if not self.session.video_clips or not self.shot_library:
            if self.session.dirty or self.session.video_clips:
                self._toast("需要初剪镜头库", "请先保存当前修改，再打开带镜头库的初剪工程。", tone="warn")
                return
            if not self.open_auto_wizard():
                return
        try:
            dialog = DirectorDialog(self)
            if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
                self._refresh_all()
                self._toast("已应用导演方案", "可一次撤销，保存工程后写入磁盘。", tone="ok")
            dialog.deleteLater()
        except (ValueError, KeyError, IndexError, OSError) as exc:
            self._toast("无法开始导演剪辑", str(exc), tone="warn")

    def open_auto_wizard(self) -> bool:
        dlg = _AutoCutDialog(self.ctx, self)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted and dlg.result_project:
            self.open_project_file(dlg.result_project)
            return True
        return False

    def cleanup(self) -> None:
        self.stop_play()
        if hasattr(self, "_cancel_render"):
            self._cancel_render.set()
        self._watch_timer.stop()
        self._audio_player.cleanup()
        self._decoder.stop()


class _AutoCutDialog(QtWidgets.QDialog):
    _progress = QtCore.Signal(str)
    _estimated = QtCore.Signal(object, str)
    _finished = QtCore.Signal(str, str)  # project_path, error

    def __init__(self, ctx: Any, parent: QtWidgets.QWidget) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.result_project: str = ""
        self.setWindowTitle("自动初剪")
        self.setObjectName("AutoCut")
        self.setStyleSheet(f"QDialog#AutoCut {{ background-color: {THEME.tokens.bg_canvas_top}; }}")
        self.resize(760, 600)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)

        card = GlassCard("自动初剪", hint="分析音视频并生成可编辑的 MAD 时间轴，同时导出 PR / 达芬奇 / AU 工程", parent=self)
        lay.addWidget(card, 1)

        self.f_audio = PathField("歌曲音频", "请选择原唱/歌曲文件", "open_file", "音频 (*.flac *.wav *.mp3 *.m4a *.aac *.ogg *.mp4)", card)
        self.f_lrc = PathField("歌词 LRC（可选）", "用于节拍与歌词锚点对齐", "open_file", "歌词 (*.lrc *.txt)", card)
        self.f_out = PathField("MAD 工作目录", "用于存放转码缓存与工程产物", "open_dir", "", card)
        if ctx:
            if ctx.primary_audio():
                self.f_audio.set_path(ctx.primary_audio(), emit=False)
            if ctx.active_lyrics():
                self.f_lrc.set_path(ctx.active_lyrics(), emit=False)
            if ctx.mad_work_dir:
                self.f_out.set_path(ctx.mad_work_dir, emit=False)
            self.f_audio.changed.connect(lambda p: ctx.bind_audio(p) if p and hasattr(ctx, "bind_audio") else None)
            self.f_lrc.changed.connect(lambda p: ctx.bind_lyrics(p) if p and hasattr(ctx, "bind_lyrics") else None)

        self.videos: list[str] = list(ctx.mad_videos) if (ctx and ctx.mad_videos) else []
        v_row = QtWidgets.QHBoxLayout()
        self.plan = dict(assets=[dict(assets.suggest(path),role="auto") for path in self.videos])
        if ctx and ctx.mad_project_file:
            previous = Path(ctx.mad_project_file).parent / "job.json"
            if previous.is_file():
                try:
                    job = json.loads(previous.read_text(encoding="utf-8-sig"))
                    if job.get("assets") and job.get("videos")==self.videos:
                        self.plan = {"assets":job["assets"],"instructions":job.get("instructions",""),
                                     "vision":job.get("vision",{}),
                                     "section_pacing":job.get("section_pacing", False),
                                     "motion_continuity":mad_workflow.motion_pacing(job)}
                except (ValueError,OSError,AttributeError):
                    pass
        self.v_lbl = QtWidgets.QLabel(f"已选 {len(self.videos)} 份素材",card)
        v_row.addWidget(self.v_lbl, 1)
        for title,callback in [("选文件夹",self._folder),("选文件",self._pick_videos),
                               ("导入方案",self._import_plan),("调整用途",self._review)]:
            button=PillButton(title, variant="soft", parent=card)
            button.clicked.connect(callback)
            v_row.addWidget(button)

        for w in (self.f_audio, self.f_lrc):
            card.body.addWidget(w)
        card.body.addLayout(v_row)
        card.body.addWidget(self.f_out)

        opts = QtWidgets.QFormLayout()
        self.e_skip = QtWidgets.QLineEdit("0 0", card)
        self.e_excl = QtWidgets.QLineEdit("", card)
        self.e_excl.setPlaceholderText("例如 1-15 2-20")
        self.e_lock = QtWidgets.QLineEdit("", card)
        self.e_lock.setPlaceholderText("例如 3=1-15 8=2-30")
        opts.addRow("跳过片头/片尾（秒）", self.e_skip)
        opts.addRow("排除镜头", self.e_excl)
        opts.addRow("锁定段落镜头", self.e_lock)
        card.body.addLayout(opts)

        self.sw_fx = ToggleSwitch(True, "重点段落加推拉动效", "按节奏为图片和重点段落添加 push 动效", card)
        self.sw_pacing = ToggleSwitch(
            mad_workflow.section_pacing(self.plan), "按乐段调节切镜",
            "舒缓段留长镜，密集段加快切换。改变此项后请重新核对按序号锁定的镜头。", card)
        switches = QtWidgets.QHBoxLayout()
        switches.addWidget(self.sw_pacing)
        switches.addWidget(self.sw_fx)
        card.body.addLayout(switches)
        self.sw_motion=ToggleSwitch(mad_workflow.motion_pacing(self.plan), "优先同向运动衔接",
            "多帧估计画面整体横移，不需模型。弱证据不加分；切镜、锁镜和歌词意象优先。",card)
        card.body.addWidget(self.sw_motion)

        self.prog_lbl = QtWidgets.QLabel("准备就绪。", card)
        self.prog_lbl.setProperty("role", "subtitle")
        self.prog_lbl.setWordWrap(True)
        card.body.addWidget(self.prog_lbl)

        foot = QtWidgets.QHBoxLayout()
        self._estimate_request = None
        self.btn_estimate = PillButton("预估耗时与空间", variant="ghost", parent=self)
        self.btn_estimate.setToolTip("只读取素材时长和缓存信息。按本机经验估算，不含导出和成片渲染。")
        self.btn_estimate.clicked.connect(self._estimate)
        self._estimated.connect(self._show_estimate)
        self.f_audio.changed.connect(self._discard_estimate)
        self.f_out.changed.connect(self._discard_estimate)
        self.sw_motion.toggled.connect(self._discard_estimate)
        foot.addWidget(self.btn_estimate)
        foot.addStretch(1)
        self.btn_cancel = PillButton("取消", variant="ghost", parent=self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_go = PillButton("开始生成初剪", variant="primary", parent=self)
        self.btn_go.clicked.connect(self._start)
        foot.addWidget(self.btn_cancel)
        foot.addWidget(self.btn_go)
        lay.addLayout(foot)

        self._progress.connect(self._show_cut_progress)
        self._finished.connect(self._on_done)

    def _discard_estimate(self):
        if self._estimate_request is not None:
            self._estimate_request.set()
            self._estimate_request = None
            self.btn_estimate.setEnabled(True)
            self.prog_lbl.setText("设置已变化，可重新预估。")

    def _show_estimate(self, request, message):
        if request is self._estimate_request:
            self.btn_estimate.setEnabled(True)
            self.prog_lbl.setText(message)

    def _estimate(self):
        if not (self.f_audio.path() and self.videos and self.f_out.path()):
            self.prog_lbl.setText("请先选择歌曲音频、素材与 MAD 工作目录。")
            return
        self._discard_estimate()
        request = self._estimate_request = threading.Event()
        job = dict(self.plan, audio=self.f_audio.path(), videos=self.videos,
                   output=self.f_out.path(), motion_continuity=self.sw_motion.isChecked())
        self.btn_estimate.setEnabled(False)
        self.prog_lbl.setText("正在读取素材时长与缓存信息…")

        def work():
            try:
                cost = mad_workflow.estimate_job(job, request.is_set)
                message = mad_workflow.estimate_message(cost)
            except Exception as exc:
                message = f"无法预估：{exc}"
            if not request.is_set():
                self._estimated.emit(request, message)

        threading.Thread(target=work, daemon=True).start()

    def _show_cut_progress(self, message: str) -> None:
        if message == mad_workflow.WRITING_PROJECT:
            self.btn_cancel.setEnabled(False)
        if not self._stop_cut.is_set():
            self.prog_lbl.setText(message)

    def _folder(self):
        folder = QtWidgets.QFileDialog.getExistingDirectory(self,"选择素材文件夹（含子目录）")
        if folder:
            try:
                self._review(assets.discover(folder))
            except OSError as exc:
                self.prog_lbl.setText(str(exc))

    def _pick_videos(self):
        patterns = " ".join("*"+ext for ext in sorted(assets.IMAGES | assets.VIDEOS))
        files, _ = QtWidgets.QFileDialog.getOpenFileNames(self,"选择视频或图片","",f"素材 ({patterns})")
        if files:
            self._review(dict(assets=[assets.suggest(path) for path in files]))

    def _import_plan(self):
        path,_ = QtWidgets.QFileDialog.getOpenFileName(self,"导入 Agent 素材方案","","JSON (*.json)")
        if path:
            try:
                plan = json.loads(Path(path).read_text(encoding="utf-8-sig"))
                assets.validate(plan)
                self._review(plan)
            except (ValueError,TypeError,KeyError,OSError) as exc:
                self.prog_lbl.setText("方案读取失败："+str(exc))

    def _review(self, plan=None):
        if plan is None:
            plan = dict(self.plan, section_pacing=self.sw_pacing.isChecked(),
                        motion_continuity=self.sw_motion.isChecked())
        if not plan["assets"]:
            self.prog_lbl.setText("请先选择包含图片或视频的文件夹。")
            return
        dialog = MaterialDialog(plan,self)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self._discard_estimate()
            self.plan = dialog.plan
            self.sw_pacing.setChecked(mad_workflow.section_pacing(self.plan))
            self.sw_motion.setChecked(mad_workflow.motion_pacing(self.plan))
            if 'skip' in self.plan:
                self.e_skip.setText(" ".join(map(str,self.plan['skip'])))
            if 'shots' in self.plan:
                self.e_lock.setText(" ".join(f"{k}={v}" for k,v in self.plan['shots'].items()))
            if 'exclude' in self.plan:
                self.e_excl.setText(" ".join(self.plan['exclude']))
            if 'effects' in self.plan:
                self.sw_fx.setChecked(bool(self.plan['effects']))
            self.videos = [row["path"] for row in assets.selected(self.plan)]
            self.v_lbl.setText(f"已选 {len(self.videos)} 份素材")
            self.prog_lbl.setText("用途已确认。镜头编号按启用的素材从 1 开始。")

    def _start(self) -> None:
        self._discard_estimate()
        if not (self.f_audio.path() and self.videos and self.f_out.path()):
            self.prog_lbl.setText("请先选择歌曲音频、至少 1 份视频或图片与 MAD 工作目录。")
            return
        try:
            skip = [float(v) for v in self.e_skip.text().split()]
            if len(skip) != 2 or min(skip) < 0:
                raise ValueError
            locks = dict(pair.split("=") for pair in self.e_lock.text().split())
        except ValueError:
            self.prog_lbl.setText("格式错误：片头/片尾填两个非负秒数，锁定镜头格式如 3=1-15。")
            return

        job = {
            **self.plan,
            "audio": self.f_audio.path(),
            "lyrics": self.f_lrc.path(),
            "videos": self.videos,
            "output": self.f_out.path(),
            "skip": skip,
            "shots": locks,
            "effects": self.sw_fx.isChecked(),
            "section_pacing": self.sw_pacing.isChecked(),
            "motion_continuity": self.sw_motion.isChecked(),
            "exclude": self.e_excl.text().split(),
        }
        self.btn_estimate.setEnabled(False)
        self.btn_go.setEnabled(False)
        self._stop_cut = threading.Event()
        self.btn_cancel.setText("停止初剪")
        self.findChild(GlassCard).setEnabled(False)
        self.prog_lbl.setText("正在转码与扫描镜头，首次分析长视频可能需要几分钟…")

        def _work():
            try:
                out = mad_workflow.build(job, lambda m: self._progress.emit(str(m)), self._stop_cut.is_set)
                pf = out / "mad_project.json"
                if not pf.is_file():
                    pf = out / "timeline.json"
                self._finished.emit(str(pf), "")
            except Exception as exc:
                self._finished.emit("", str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def reject(self):
        if self.btn_go.isEnabled():
            self._discard_estimate()
            super().reject()
        elif self.btn_cancel.isEnabled():
            self._stop_cut.set()
            self.btn_cancel.setEnabled(False)
            self.prog_lbl.setText("正在停止，保留已完成的素材缓存…")

    def _on_done(self, proj_path: str, err: str) -> None:
        self.btn_estimate.setEnabled(True)
        self.btn_go.setEnabled(True)
        self.btn_cancel.setEnabled(True)
        self.btn_cancel.setText("取消")
        self.findChild(GlassCard).setEnabled(True)
        if err:
            if self._stop_cut.is_set():
                self.prog_lbl.setText("已停止。再次开始时会复用同一工作目录下已完成的素材缓存。")
            else:
                self.prog_lbl.setText("初剪失败：" + err)
            return
        if self.ctx is not None:
            self.ctx.update(mad_videos=self.videos, mad_work_dir=self.f_out.path(), mad_project_file=proj_path)
        self.result_project = proj_path
        self.accept()
