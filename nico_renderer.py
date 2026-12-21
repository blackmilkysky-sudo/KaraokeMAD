"""High-quality native Qt vector karaoke renderer (NicoKara-grade) & FFmpeg RGBA overlay pipe.

Renders multi-stop linear gradients, dual rounded outlines (Edge 1 + Edge 2),
soft drop shadows, positioned kanji furigana, optional romaji, singer role colors,
inline bracket harmony colors, fade-in/fade-out, and automatic interlude countdown
cue dots (with custom cue .ttf font support).

Pre-renders static Unsung/Sung RGBA plates per lyric line so:
- Step 5 interactive preview composites at <1 ms/frame (60 fps smooth scrubbing).
- Step 7 delivery pipes exact RGBA frames directly into FFmpeg overlay without
  libass limitations (supporting full multi-stop gradients and dual outlines).
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "vendor"), str(ROOT / "audio_vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from imageio_ffmpeg import get_ffmpeg_exe
from PySide6 import QtCore, QtGui

import ass_ruby
import dual_ruby
import hentaigana_font
import karaoke
import lyrics
import n3_model

_CUE_CHARS = frozenset("●○⚪◎◆◇★☆♪♫")
_LOADED_FONT_CACHE: dict[str, str] = {}
_RESOLVED_FAMILY_CACHE: dict[tuple[str, str], str] = {}
_LOADED_APP_FONT_FILES: dict[str, list[str]] = {}
_FONT_CMAP_CACHE: dict[tuple[str, str], frozenset[int] | None] = {}
_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

H264_HW_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("h264_nvenc", "NVIDIA NVENC"),
    ("h264_qsv", "Intel QSV"),
    ("h264_amf", "AMD AMF"),
)
SUPPORTED_H264_ENCODERS: frozenset[str] = frozenset({"auto", "libx264", *(k for k, _ in H264_HW_CANDIDATES)})
_HW_H264_CACHE: list[str] | None = None
_HW_H264_LOCK = threading.Lock()


def detect_hw_h264_encoders(*, force: bool = False) -> list[str]:
    """Probe genuinely usable local GPU H.264 encoders (NVENC / QSV / AMF) via FFmpeg."""
    global _HW_H264_CACHE
    with _HW_H264_LOCK:
        if _HW_H264_CACHE is not None and not force:
            return list(_HW_H264_CACHE)
    ff = get_ffmpeg_exe()
    try:
        listed = subprocess.run(
            [ff, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            creationflags=_FLAGS,
        ).stdout
    except Exception:
        listed = ""
    found: list[str] = []
    for enc, _label in H264_HW_CANDIDATES:
        if enc not in listed:
            continue
        try:
            probe = subprocess.run(
                [
                    ff, "-hide_banner", "-nostdin", "-v", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=64x64:r=25:d=0.08",
                    "-frames:v", "2", "-pix_fmt", "yuv420p",
                    "-c:v", enc, "-f", "null", "-",
                ],
                capture_output=True,
                timeout=4,
                creationflags=_FLAGS,
            )
            if probe.returncode == 0:
                found.append(enc)
        except Exception:
            continue
    with _HW_H264_LOCK:
        _HW_H264_CACHE = list(found)
    return found


def resolve_h264_encoder(requested: str = "libx264") -> str:
    """Resolve requested H.264 encoder name ('libx264', 'auto', or specific GPU encoder)."""
    req = (requested or "libx264").strip().lower()
    if req not in SUPPORTED_H264_ENCODERS:
        raise ValueError(f"不支持的视频编码器：{requested!r}（可选 libx264 / auto / h264_nvenc / h264_qsv / h264_amf）")
    if req == "auto":
        hw = detect_hw_h264_encoders()
        return hw[0] if hw else "libx264"
    return req


def h264_encode_args(encoder: str = "libx264", *, crf: int = 16, preset: str = "veryfast") -> tuple[str, list[str]]:
    """Build FFmpeg H.264 video encoder CLI arguments for CPU or GPU hardware encoders."""
    chosen = resolve_h264_encoder(encoder)
    q = max(14, min(32, int(crf) + 2))
    if chosen == "h264_nvenc":
        return chosen, ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", str(q), "-b:v", "0", "-pix_fmt", "yuv420p"]
    if chosen == "h264_qsv":
        return chosen, ["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", str(q), "-pix_fmt", "yuv420p"]
    if chosen == "h264_amf":
        return chosen, ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", str(q), "-qp_p", str(q), "-pix_fmt", "yuv420p"]
    return "libx264", ["-c:v", "libx264", "-preset", str(preset), "-crf", str(int(crf)), "-pix_fmt", "yuv420p"]


def ensure_qt_app() -> QtGui.QGuiApplication:
    """Ensure a QGuiApplication exists (safe for headless CLI subprocesses)."""
    app = QtGui.QGuiApplication.instance()
    if app is None:
        if not os.environ.get("QT_QPA_PLATFORM"):
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
        app = QtGui.QGuiApplication(["nico_renderer"])
    return app


def load_custom_font_family(font_path: str | Path) -> str:
    """Register a custom .ttf/.otf file with Qt and return its primary family name."""
    if not font_path:
        return ""
    p = Path(font_path)
    if not p.is_file():
        return ""
    key = str(p.resolve())
    if key in _LOADED_FONT_CACHE:
        return _LOADED_FONT_CACHE[key]
    ensure_qt_app()
    fid = QtGui.QFontDatabase.addApplicationFont(key)
    if fid < 0:
        return ""
    families = QtGui.QFontDatabase.applicationFontFamilies(fid)
    family = families[0] if families else ""
    if family:
        _LOADED_FONT_CACHE[key] = family
    return family


def _register_font_file(path: str | Path) -> list[str]:
    key = str(Path(path).resolve())
    if key in _LOADED_APP_FONT_FILES:
        return _LOADED_APP_FONT_FILES[key]
    ensure_qt_app()
    fid = QtGui.QFontDatabase.addApplicationFont(key)
    fams = list(QtGui.QFontDatabase.applicationFontFamilies(fid)) if fid >= 0 else []
    _LOADED_APP_FONT_FILES[key] = fams
    return fams


def _resolve_qt_font_family(family: str, face_name: str = "Regular") -> str:
    """Ensure CJK & localized Windows fonts are loaded into QFontDatabase (critical in offscreen QPA!)."""
    ensure_qt_app()
    req = (family or "Meiryo UI").strip()
    face = "Bold" if "bold" in (face_name or "").lower() else "Regular"
    cache_key = (req.casefold(), face)
    if cache_key in _RESOLVED_FAMILY_CACHE:
        return _RESOLVED_FAMILY_CACHE[cache_key]

    import layout as n3_layout

    # Check if already available in QFontDatabase AND actually supports CJK (not missing in offscreen)
    existing = set(QtGui.QFontDatabase.families())
    is_offscreen = (QtGui.QGuiApplication.platformName() or "").lower() == "offscreen"
    if req in existing and not is_offscreen:
        _RESOLVED_FAMILY_CACHE[cache_key] = req
        return req

    # Resolve real .ttc/.ttf path via layout._find_font (handles localized JP names like 'UD デジタル 教科書体 NP')
    candidates = [(req, face), (req, "Regular"), ("Meiryo UI", face), ("Meiryo", face), ("Yu Gothic", face), ("MS Gothic", "Regular")]
    for cand_name, cand_face in candidates:
        pil_font = n3_layout._find_font(cand_name, cand_face, 64)
        if pil_font is None or not getattr(pil_font, "path", None):
            continue
        fams = _register_font_file(pil_font.path)
        if not fams:
            continue
        # Match the exact face family name reported by FreeType inside .ttc collections
        pil_fam = ""
        try:
            pil_fam = pil_font.getname()[0] or ""
        except Exception:
            pil_fam = ""
        chosen = ""
        if pil_fam:
            for f in fams:
                if f.casefold() == pil_fam.casefold():
                    chosen = f
                    break
        if not chosen:
            for f in fams:
                if f.casefold() == cand_name.casefold():
                    chosen = f
                    break
        if not chosen:
            chosen = fams[0]
        _RESOLVED_FAMILY_CACHE[cache_key] = chosen
        return chosen

    _RESOLVED_FAMILY_CACHE[cache_key] = req
    return req


def _font_cmap(family: str, face_name: str = "Regular") -> frozenset[int] | None:
    """Return actual TrueType Unicode codepoint cmap for (family, face_name), cached."""
    req = (family or "Meiryo UI").strip()
    face = "Bold" if "bold" in (face_name or "").lower() else "Regular"
    key = (req.casefold(), face)
    if key in _FONT_CMAP_CACHE:
        return _FONT_CMAP_CACHE[key]
    import layout as n3_layout

    pf = n3_layout._find_font(req, face, 64) or n3_layout._find_font(req, "Regular", 64)
    if pf is None or not getattr(pf, "path", None):
        _FONT_CMAP_CACHE[key] = None
        return None
    try:
        from fontTools.ttLib import TTFont

        with TTFont(pf.path, fontNumber=getattr(pf, "index", 0), lazy=True) as tt:
            cmap = tt.getBestCmap() or {}
            res = frozenset(cmap.keys())
            _FONT_CMAP_CACHE[key] = res
            return res
    except Exception:
        _FONT_CMAP_CACHE[key] = None
        return None


def _resolve_script_font_family(script: str, face_name: str = "Regular") -> str:
    """Resolve and register a Windows font covering Hangul ('ko') or Simplified Chinese ('zh') for offscreen Qt."""
    ensure_qt_app()
    face = "Bold" if "bold" in (face_name or "").lower() else "Regular"
    cache_key = (f"__script_{script}__", face)
    if cache_key in _RESOLVED_FAMILY_CACHE:
        return _RESOLVED_FAMILY_CACHE[cache_key]
    import layout as n3_layout

    if script == "ko":
        cands = (("Malgun Gothic", face), ("Malgun Gothic", "Regular"), ("Gulim", "Regular"))
        default_fam = "Malgun Gothic"
    else:
        cands = (("Microsoft YaHei UI", face), ("Microsoft YaHei", face), ("Microsoft YaHei UI", "Regular"), ("SimHei", "Regular"))
        default_fam = "Microsoft YaHei UI"

    for cand_name, cand_face in cands:
        pf = n3_layout._find_font(cand_name, cand_face, 64)
        if pf is not None and getattr(pf, "path", None):
            fams = _register_font_file(pf.path)
            if fams:
                chosen = next((f for f in fams if f.casefold() == cand_name.casefold()), fams[0])
                _RESOLVED_FAMILY_CACHE[cache_key] = chosen
                return chosen
    _RESOLVED_FAMILY_CACHE[cache_key] = default_fam
    return default_fam


def _resolve_hangul_font_family(face_name: str = "Regular") -> str:
    return _resolve_script_font_family("ko", face_name)


def _make_qfont(family: str, face_name: str, pixel_size: int, x_scale: int = 100) -> QtGui.QFont:
    resolved = _resolve_qt_font_family(family or "Meiryo UI", face_name)
    font = QtGui.QFont(resolved)
    font.setPixelSize(max(8, int(round(pixel_size))))
    font.setWeight(
        QtGui.QFont.Weight.Bold
        if "bold" in (face_name or "").lower()
        else QtGui.QFont.Weight.Normal
    )
    if x_scale and x_scale != 100:
        font.setStretch(max(50, min(150, int(x_scale))))
    font.setHintingPreference(QtGui.QFont.HintingPreference.PreferNoHinting)
    return font


def _make_brush(spec: n3_model.BrushSpec, rect: QtCore.QRectF, alpha: int = 255) -> QtGui.QBrush:
    a = max(0, min(255, int(alpha)))
    if spec.mode != "gradient" or len(spec.stops) < 2:
        c = QtGui.QColor(spec.solid_color)
        c.setAlpha(a)
        return QtGui.QBrush(c)

    # Angle: 90 deg = top-to-bottom (NicoKara Maker 3 native vertical gradient)
    rad = math.radians(spec.angle)
    dx = math.cos(rad)
    dy = math.sin(rad)
    cx = rect.center().x()
    cy = rect.center().y()
    half_len = abs(rect.width() * 0.5 * dx) + abs(rect.height() * 0.5 * dy)
    if half_len < 1.0:
        half_len = 1.0
    p0 = QtCore.QPointF(cx - dx * half_len, cy - dy * half_len)
    p1 = QtCore.QPointF(cx + dx * half_len, cy + dy * half_len)
    grad = QtGui.QLinearGradient(p0, p1)
    for stop in spec.stops:
        c = QtGui.QColor(stop.color)
        c.setAlpha(a)
        grad.setColorAt(stop.position, c)
    return QtGui.QBrush(grad)


def _paint_layered_path(
    painter: QtGui.QPainter,
    path: QtGui.QPainterPath,
    grad_rect: QtCore.QRectF,
    fill_spec: n3_model.BrushSpec,
    edge1_spec: n3_model.BrushSpec,
    edge2_spec: n3_model.BrushSpec,
    decor_spec: n3_model.BrushSpec,
    edge1_px: float,
    use_edge2: bool,
    edge2_px: float,
    decor_kind: int,
    decor_px: float,
) -> None:
    """Paint shadow -> outer Edge2 -> inner Edge1 -> Fill with smooth RoundJoin."""
    if path.isEmpty():
        return

    # 1. Soft drop shadow / decor
    if decor_kind != 0 and decor_px > 0.2:
        total_edge = edge1_px + (edge2_px if use_edge2 else 0.0)
        base_path = path
        if total_edge > 0.2:
            st = QtGui.QPainterPathStroker()
            st.setWidth(2.0 * total_edge)
            st.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
            st.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            base_path = st.createStroke(path).united(path)
        off = max(1.0, decor_px * 0.55)
        painter.save()
        painter.translate(off, off)
        # Outer soft shadow halo + crisp inner shadow
        if decor_px >= 2.0:
            halo_st = QtGui.QPainterPathStroker()
            halo_st.setWidth(max(1.5, decor_px * 0.7))
            halo_st.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
            halo_st.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
            halo_path = halo_st.createStroke(base_path)
            painter.fillPath(halo_path, _make_brush(decor_spec, grad_rect, alpha=58))
        painter.fillPath(base_path, _make_brush(decor_spec, grad_rect, alpha=132))
        painter.restore()

    # 2. Outer second outline (Edge 2)
    if use_edge2 and edge2_px > 0.2:
        st2 = QtGui.QPainterPathStroker()
        st2.setWidth(2.0 * (edge1_px + edge2_px))
        st2.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
        st2.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        painter.fillPath(st2.createStroke(path), _make_brush(edge2_spec, grad_rect, alpha=255))

    # 3. Inner first outline (Edge 1)
    if edge1_px > 0.2:
        st1 = QtGui.QPainterPathStroker()
        st1.setWidth(2.0 * edge1_px)
        st1.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
        st1.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        painter.fillPath(st1.createStroke(path), _make_brush(edge1_spec, grad_rect, alpha=255))

    # 4. Glyph Fill
    painter.fillPath(path, _make_brush(fill_spec, grad_rect, alpha=255))


@dataclass
class RunSegment:
    start_sec: float
    end_sec: float
    x0: float
    x1: float


@dataclass
class CueDotsSpec:
    dot_count: int
    lead_start_sec: float
    line_start_sec: float
    x_right: float  # right anchor near line's left edge
    baseline_y: float
    dot_size_px: float
    before_plate: QtGui.QImage
    after_plate: QtGui.QImage
    dot_x_centers: tuple[float, ...]
    plate_x: int
    plate_y: int


@dataclass
class LinePlate:
    line_index: int
    line_number: int
    text: str
    slot: int  # 0 = top/single, 1 = bottom
    begin_sec: float
    end_sec: float
    sing_start_sec: float
    sing_end_sec: float
    canvas_x: int
    canvas_y: int
    before_plate: QtGui.QImage
    after_plate: QtGui.QImage
    runs: list[RunSegment]
    fade_in_sec: float
    fade_out_sec: float
    cue_dots: CueDotsSpec | None = None

    def opacity(self, t_sec: float) -> float:
        if t_sec < self.begin_sec or t_sec > self.end_sec:
            return 0.0
        alpha = 1.0
        if self.fade_in_sec > 0.001 and t_sec < self.begin_sec + self.fade_in_sec:
            alpha = min(alpha, (t_sec - self.begin_sec) / self.fade_in_sec)
        if self.fade_out_sec > 0.001 and t_sec > self.end_sec - self.fade_out_sec:
            alpha = min(alpha, (self.end_sec - t_sec) / self.fade_out_sec)
        return max(0.0, min(1.0, alpha))

    def wipe_x(self, t_sec: float) -> float:
        if t_sec <= self.sing_start_sec or not self.runs:
            return 0.0
        if t_sec >= self.sing_end_sec:
            return float(self.before_plate.width())
        last_x = 0.0
        for seg in self.runs:
            if t_sec < seg.start_sec:
                return last_x
            if t_sec <= seg.end_sec:
                dur = seg.end_sec - seg.start_sec
                if dur <= 1e-6:
                    return seg.x1
                frac = (t_sec - seg.start_sec) / dur
                return seg.x0 + (seg.x1 - seg.x0) * frac
            last_x = seg.x1
        return last_x


def _parse_role_colors(singer_roles: dict | None, lines: list[karaoke.Line], notes: list[str]):
    """Extract per-line (before_hex, after_hex) and inline harmony (before_hex, after_hex)."""
    if not isinstance(singer_roles, dict):
        return {}, None
    roles_raw = singer_roles.get("roles") or []
    assignments = singer_roles.get("assignments") or {}
    role_map: dict[str, tuple[str, str]] = {}
    for role in roles_raw:
        if not isinstance(role, dict):
            continue
        rid = role.get("id")
        if isinstance(rid, str) and rid.strip():
            role_map[rid] = (
                n3_model.normalize_hex(role.get("before", "#FFFFFF")),
                n3_model.normalize_hex(role.get("after", "#52CDFF")),
            )
    known = {str(line.number) for line in lines}
    line_roles: dict[int, tuple[str, str]] = {}
    for num_str, rid in assignments.items():
        if rid in role_map and str(num_str) in known:
            line_roles[int(num_str)] = role_map[rid]
    inline_id = singer_roles.get("inline_harmony_role")
    inline_colors = role_map.get(inline_id) if isinstance(inline_id, str) and inline_id else None
    return line_roles, inline_colors


def _tint_brush(base: n3_model.BrushSpec, hex_color: str) -> n3_model.BrushSpec:
    """Create a vibrant role brush preserving NicoKara gradient sheen if base was gradient."""
    c = QtGui.QColor(n3_model.normalize_hex(hex_color))
    if base.mode == "gradient":
        top = c.lighter(118).name().upper()
        bot = c.darker(112).name().upper()
        return n3_model.BrushSpec(
            mode="gradient",
            solid_color=c.name().upper(),
            stops=[
                n3_model.GradientStop(0.0, top),
                n3_model.GradientStop(0.55, c.name().upper()),
                n3_model.GradientStop(1.0, bot),
            ],
            angle=base.angle,
        )
    return n3_model.BrushSpec(mode="solid", solid_color=c.name().upper())


class NicoFrameCompositor:
    """Pre-renders all lyric lines into cached RGBA plates and composites any timestamp."""

    def __init__(
        self,
        lrc_text: str,
        config: n3_model.NicoKaraConfig,
        *,
        width: int = 1920,
        height: int = 1080,
        singer_roles: dict | None = None,
        glyph_check: Callable | None = None,
    ) -> None:
        ensure_qt_app()
        self.glyph_check = glyph_check
        self.lrc_text = lrc_text
        self.config = deepcopy(config)
        self.width = max(160, int(width))
        self.height = max(90, int(height))
        self.scale = self.height / 1080.0
        self.singer_roles = deepcopy(singer_roles) if singer_roles else None

        self.lines, self.notes = karaoke.parse_lrc(lrc_text)
        self.cue_font_family = load_custom_font_family(self.config.cue_font_file)
        self.guides: dict[int, Any] = {}
        if self.config.reading != "none":
            self.guides = {r.row: r for r in dual_ruby.build_dual_ruby(lrc_text)}

        self.line_roles, self.inline_harmony = _parse_role_colors(
            self.singer_roles, self.lines, self.notes
        )
        self._plate_cache: dict[int, LinePlate] = {}
        self._windows: list[tuple[float, float]] = []
        self._layout_ctx: dict[str, Any] = {}
        self._init_layout_context()

        # Reusable buffers & static-frame cache for fast full-song RGBA piping
        self._empty_rgba_bytes: bytes | None = None
        self._overlay_canvas: QtGui.QImage | None = None
        self._last_frame_key: tuple | None = None
        self._last_frame_bytes: bytes | None = None
        self._roi_canvas: QtGui.QImage | None = None
        self._roi_empty_bytes: tuple[int, bytes] | None = None
        self._last_roi_key: tuple | None = None
        self._last_roi_bytes: bytes | None = None

    @property
    def plates(self) -> list[LinePlate]:
        """Materialize all plates on demand (backwards-compatible; internal rendering stays lazy)."""
        return [self._get_plate(i) for i in range(len(self.lines))]

    def _active_indices(self, t_sec: float) -> list[int]:
        return [i for i, (b, e) in enumerate(self._windows) if b <= t_sec < e]

    def _get_plate(self, idx: int) -> LinePlate:
        plate = self._plate_cache.get(idx)
        if plate is None:
            plate = self._build_single_plate(idx)
            self._plate_cache[idx] = plate
        return plate

    def _compute_windows(self) -> list[tuple[float, float]]:
        page_size = 1 if self.config.layout.mode == "single_bottom" else 2
        preroll = self.config.layout.preroll_sec
        postroll = self.config.layout.postroll_sec
        wins: list[tuple[float, float]] = []
        for i, line in enumerate(self.lines):
            start_s = line.start / 100.0
            end_s = line.end / 100.0
            prev_end = (self.lines[i - page_size].end / 100.0) if i >= page_size else 0.0
            begin_s = max(0.0, start_s - preroll, prev_end)
            if begin_s > start_s:
                begin_s = start_s
            # Account for automatic interlude countdown cue dots extending visible window earlier
            stripped = line.text.lstrip()
            has_explicit_cue = bool(stripped) and stripped[0] in _CUE_CHARS
            if self.config.auto_cue_dots and not has_explicit_cue:
                prev_end_s = (self.lines[i - 1].end / 100.0) if i > 0 else 0.0
                gap_s = start_s - prev_end_s
                if (i == 0 and start_s >= 2.2) or (i > 0 and gap_s >= self.config.cue_gap_sec):
                    lead_dur = min(2.25, max(0.9, start_s - begin_s if start_s > begin_s else 1.5))
                    lead_start = max(0.0, start_s - lead_dur, min(prev_end, start_s))
                    if lead_start < begin_s:
                        begin_s = lead_start
            if i >= page_size:
                # End the old slot's postroll when the next preroll starts.
                # Never trim the sung interval, including genuine overlaps.
                b, e = wins[i - page_size]
                wins[i - page_size] = (b, min(e, max(prev_end, begin_s)))
            wins.append((begin_s, end_s + postroll))
        return wins

    def _layout_chars(
        self,
        text: str,
        main_font: QtGui.QFont,
        cue_font: QtGui.QFont | None,
        spacing: float,
    ) -> tuple[list[tuple[float, float, QtGui.QFont, str]], float]:
        """Measure each character's exact [x0, x1] horizontal bounds (with cmap-verified Hangul & Chinese fallback)."""
        fm_main = QtGui.QFontMetricsF(main_font)
        fm_cue = QtGui.QFontMetricsF(cue_font) if cue_font is not None else fm_main
        face_str = "Bold" if main_font.bold() else "Regular"
        main_cmap = _font_cmap(main_font.family(), face_str)
        ko_font: QtGui.QFont | None = None
        fm_ko: QtGui.QFontMetricsF | None = None
        zh_font: QtGui.QFont | None = None
        h_font: QtGui.QFont | None = None
        h_metrics: QtGui.QFontMetricsF | None = None
        fm_zh: QtGui.QFontMetricsF | None = None
        cursor = 0.0
        items: list[tuple[float, float, QtGui.QFont, str]] = []
        for idx, ch in enumerate(text):
            if ch == "⚪" and not text[:idx].strip(" ⚪") and not fm_main.inFontUcs4(ord(ch)):
                # Older cue tags use the emoji circle. Keep the original text
                # and timing, substituting the hollow CJK circle for drawing.
                ch = "○"
            use_cue = cue_font is not None and ch == self.config.cue_dot_char
            code = ord(ch)
            is_hangul = (0xAC00 <= code <= 0xD7A3) or (0x1100 <= code <= 0x11FF) or (0x3130 <= code <= 0x318F)
            missing_in_main = (main_cmap is not None and code not in main_cmap) or (main_cmap is None and not fm_main.inFontUcs4(code))
            if use_cue:
                f, fm = cue_font, fm_cue
            elif hentaigana_font.FIRST <= code <= hentaigana_font.LAST:
                if h_font is None:
                    if not hentaigana_font.qt_family() and "缺少变体假名字库" not in self.notes:
                        self.notes.append("缺少变体假名字库")
                    h_font = hentaigana_font.qt_variant(main_font)
                    h_metrics = QtGui.QFontMetricsF(h_font)
                f, fm = h_font, h_metrics
            elif is_hangul and missing_in_main:
                if ko_font is None:
                    ko_fam = _resolve_script_font_family("ko", face_str)
                    ko_font = QtGui.QFont(ko_fam)
                    ko_font.setPixelSize(main_font.pixelSize())
                    ko_font.setWeight(main_font.weight())
                    ko_font.setStretch(main_font.stretch())
                    fm_ko = QtGui.QFontMetricsF(ko_font)
                f, fm = ko_font, fm_ko
            elif (0x3400 <= code <= 0x9FFF) and missing_in_main:
                if zh_font is None:
                    zh_fam = _resolve_script_font_family("zh", face_str)
                    zh_font = QtGui.QFont(zh_fam)
                    zh_font.setPixelSize(main_font.pixelSize())
                    zh_font.setWeight(main_font.weight())
                    zh_font.setStretch(main_font.stretch())
                    fm_zh = QtGui.QFontMetricsF(zh_font)
                f, fm = zh_font, fm_zh
            else:
                f, fm = main_font, fm_main
            assert f is not None and fm is not None
            adv = max(0.0, fm.horizontalAdvance(ch))
            x0 = cursor
            x1 = cursor + adv
            items.append((x0, x1, f, ch))
            cursor = x1 + (spacing if idx + 1 < len(text) else 0.0)
        return items, cursor

    def _init_layout_context(self) -> None:
        preset = self.config.active_preset
        lay = self.config.layout
        s = self.scale

        h_margin = lay.horizontal_margin * s
        v_margin = lay.vertical_margin * s
        safe_width = max(120.0, self.width - 2.0 * h_margin)
        base_main_px = max(12.0, preset.main_font.size * s)
        base_ruby_px = max(9.0, preset.ruby_font.size * s)
        base_romaji_px = max(9.0, preset.romaji_font.size * s)
        base_edge1_px = preset.main_font.edge1 * s
        base_edge2_px = preset.main_font.edge2 * s
        ruby_edge1_px = preset.ruby_font.edge1 * s
        ruby_edge2_px = preset.ruby_font.edge2 * s
        romaji_edge1_px = preset.romaji_font.edge1 * s
        romaji_edge2_px = preset.romaji_font.edge2 * s
        decor_px = preset.decor_size * s
        lyrics_interval = lay.lyrics_interval * s
        ruby_gap = lay.lyrics_ruby_gap * s
        romaji_gap = lay.lyrics_romaji_gap * s
        line_space = lay.line_space * s

        has_kana = self.config.reading in ("kana", "both")
        has_romaji = self.config.reading in ("romaji", "both")

        # Calculate consistent vertical slot baselines so lines never bounce up/down
        main_ref_font = _make_qfont(
            preset.main_font.font_name, preset.main_font.face_name, round(base_main_px), preset.main_font.x_scale
        )
        main_fm_ref = QtGui.QFontMetricsF(main_ref_font)
        ruby_ref_font = _make_qfont(
            preset.ruby_font.font_name, preset.ruby_font.face_name, round(base_ruby_px), preset.ruby_font.x_scale
        )
        ruby_fm_ref = QtGui.QFontMetricsF(ruby_ref_font)
        romaji_ref_font = _make_qfont(
            preset.romaji_font.font_name, preset.romaji_font.face_name, round(base_romaji_px), preset.romaji_font.x_scale
        )
        romaji_fm_ref = QtGui.QFontMetricsF(romaji_ref_font)

        edge_pad = base_edge1_px + (base_edge2_px if preset.main_font.use_edge2 else 0.0)
        ruby_edge_pad = ruby_edge1_px + (ruby_edge2_px if preset.ruby_font.use_edge2 else 0.0)
        romaji_edge_pad = romaji_edge1_px + (romaji_edge2_px if preset.romaji_font.use_edge2 else 0.0)
        ruby_block_h = max(0.0, ruby_fm_ref.height() + ruby_gap + 2.0 * ruby_edge_pad) if has_kana else 0.0
        romaji_block_h = max(0.0, romaji_fm_ref.height() + romaji_gap + 2.0 * romaji_edge_pad) if has_romaji else 0.0
        row_total_h = ruby_block_h + main_fm_ref.height() + 2.0 * edge_pad + romaji_block_h

        is_dual = lay.mode in ("dual_stagger", "dual_center")
        block_h = (2.0 * row_total_h + line_space) if is_dual else row_total_h

        if lay.vertical_align == 0:
            block_top = v_margin
        elif lay.vertical_align == 1:
            block_top = (self.height - block_h) * 0.5
        else:
            block_top = self.height - v_margin - block_h

        if block_top < 0 or block_top + block_h > self.height:
            self.notes.append("字幕区域超出画面高度，请调小字号、双行行距或上下边距。")
        slot_tops = [block_top, block_top + row_total_h + line_space] if is_dual else [block_top]

        self._windows = self._compute_windows()
        self._layout_ctx = {
            "h_margin": h_margin,
            "v_margin": v_margin,
            "safe_width": safe_width,
            "base_main_px": base_main_px,
            "base_ruby_px": base_ruby_px,
            "base_romaji_px": base_romaji_px,
            "base_edge1_px": base_edge1_px,
            "base_edge2_px": base_edge2_px,
            "ruby_edge1_px": ruby_edge1_px,
            "ruby_edge2_px": ruby_edge2_px,
            "romaji_edge1_px": romaji_edge1_px,
            "romaji_edge2_px": romaji_edge2_px,
            "decor_px": decor_px,
            "lyrics_interval": lyrics_interval,
            "ruby_gap": ruby_gap,
            "romaji_gap": romaji_gap,
            "edge_pad": edge_pad,
            "ruby_edge_pad": ruby_edge_pad,
            "romaji_edge_pad": romaji_edge_pad,
            "ruby_block_h": ruby_block_h,
            "romaji_block_h": romaji_block_h,
            "row_total_h": row_total_h,
            "block_top": block_top,
            "block_h": block_h,
            "is_dual": is_dual,
            "slot_tops": slot_tops,
            "has_kana": has_kana,
            "has_romaji": has_romaji,
            "fade_in_sec": lay.fade_in_ms / 1000.0,
            "fade_out_sec": lay.fade_out_ms / 1000.0,
        }

    def _build_single_plate(self, idx: int) -> LinePlate:
        preset = self.config.active_preset
        lay = self.config.layout
        s = self.scale
        c = self._layout_ctx
        h_margin = c["h_margin"]
        safe_width = c["safe_width"]
        base_main_px = c["base_main_px"]
        base_ruby_px = c["base_ruby_px"]
        base_romaji_px = c["base_romaji_px"]
        base_edge1_px = c["base_edge1_px"]
        base_edge2_px = c["base_edge2_px"]
        ruby_edge1_px = c["ruby_edge1_px"]
        ruby_edge2_px = c["ruby_edge2_px"]
        romaji_edge1_px = c["romaji_edge1_px"]
        romaji_edge2_px = c["romaji_edge2_px"]
        decor_px = c["decor_px"]
        lyrics_interval = c["lyrics_interval"]
        ruby_gap = c["ruby_gap"]
        romaji_gap = c["romaji_gap"]
        edge_pad = c["edge_pad"]
        ruby_edge_pad = c["ruby_edge_pad"]
        romaji_edge_pad = c["romaji_edge_pad"]
        ruby_block_h = c["ruby_block_h"]
        romaji_block_h = c["romaji_block_h"]
        is_dual = c["is_dual"]
        slot_tops = c["slot_tops"]
        has_kana = c["has_kana"]
        has_romaji = c["has_romaji"]
        fade_in_sec = c["fade_in_sec"]
        fade_out_sec = c["fade_out_sec"]

        line = self.lines[idx]
        begin_s, end_s = self._windows[idx]
        for _single in (0,):
            slot = (idx % 2) if is_dual else 0
            text = line.text

            # Auto-fit sizing if line exceeds safe width
            fit_scale = 1.0
            cur_main_px = base_main_px
            cue_font = (
                _make_qfont(self.cue_font_family, "Regular", round(cur_main_px), 100)
                if self.cue_font_family
                else None
            )
            main_font = _make_qfont(
                preset.main_font.font_name, preset.main_font.face_name, round(cur_main_px), preset.main_font.x_scale
            )
            char_items, text_w = self._layout_chars(text, main_font, cue_font, lyrics_interval)
            max_content_w = max(80.0, safe_width - 2.0 * edge_pad - decor_px)
            if text_w > max_content_w:
                if lay.auto_fit:
                    fit_scale = max(0.38, max_content_w / max(1.0, text_w))
                    cur_main_px = max(14.0, base_main_px * fit_scale)
                    main_font = _make_qfont(
                        preset.main_font.font_name,
                        preset.main_font.face_name,
                        round(cur_main_px),
                        preset.main_font.x_scale,
                    )
                    cue_font = (
                        _make_qfont(self.cue_font_family, "Regular", round(cur_main_px), 100)
                        if self.cue_font_family
                        else None
                    )
                    char_items, text_w = self._layout_chars(
                        text, main_font, cue_font, lyrics_interval * fit_scale
                    )
                    self.notes.append(
                        f"第 {line.number} 行 {line.start/100:.2f}s · 已自动缩至 {round(preset.main_font.size * fit_scale)}"
                    )
                else:
                    self.notes.append(f"第 {line.number} 行 {line.start/100:.2f}s · 可能超宽，请拆行")

            e1_px = base_edge1_px * fit_scale
            e2_px = base_edge2_px * fit_scale
            cur_decor_px = decor_px * fit_scale
            cur_edge_pad = e1_px + (e2_px if preset.main_font.use_edge2 else 0.0)
            pad_x = math.ceil(cur_edge_pad + cur_decor_px + 12.0 * s)
            pad_top = math.ceil(ruby_block_h + cur_edge_pad + 8.0 * s)
            pad_bot = math.ceil(romaji_block_h + cur_edge_pad + cur_decor_px + 10.0 * s)

            fm_main = QtGui.QFontMetricsF(main_font)
            main_ascent = fm_main.ascent()
            main_descent = fm_main.descent()

            # Resolve furigana / Korean Hangul ruby anchors for this line
            ruby_anchors: list[tuple[float, float, str]] = []
            guide = self.guides.get(line.number)
            cur_ruby_px = max(9.0, base_ruby_px * fit_scale)
            ruby_font = _make_qfont(
                preset.ruby_font.font_name, preset.ruby_font.face_name, round(cur_ruby_px), preset.ruby_font.x_scale
            )
            fm_ruby = QtGui.QFontMetricsF(ruby_font)
            if has_kana and guide is not None:
                raw_anchors = list(ass_ruby._anchors(guide, text, self.notes))
                if any(any("\uAC00" <= c <= "\uD7A3" for c in ks) for _, _, ks in raw_anchors):
                    r_cmap = _font_cmap(ruby_font.family(), preset.ruby_font.face_name)
                    if r_cmap is not None and ord("한") not in r_cmap:
                        ko_r_fam = _resolve_script_font_family("ko", preset.ruby_font.face_name)
                        ruby_font = _make_qfont(ko_r_fam, preset.ruby_font.face_name, round(cur_ruby_px), preset.ruby_font.x_scale)
                        fm_ruby = QtGui.QFontMetricsF(ruby_font)
                for a_idx, b_idx, kana_str in raw_anchors:
                    if 0 <= a_idx < len(char_items) and 0 < b_idx <= len(char_items):
                        ax0 = char_items[a_idx][0]
                        ax1 = char_items[b_idx - 1][1]
                        ruby_anchors.append(((ax0 + ax1) * 0.5, max(1.0, ax1 - ax0), kana_str))

            # Optional romaji string with independent font, size, outline, gap, case & color settings
            romaji_text = ""
            romaji_font = None
            romaji_w = 0.0
            if has_romaji and guide is not None and guide.full_romaji.strip():
                romaji_text = guide.full_romaji.strip()
                if preset.romaji_case == "upper":
                    romaji_text = romaji_text.upper()
                elif preset.romaji_case == "title":
                    romaji_text = romaji_text.title()
                else:
                    romaji_text = romaji_text.lower()
                romaji_px = max(9.0, base_romaji_px * fit_scale)
                romaji_font = _make_qfont(
                    preset.romaji_font.font_name,
                    preset.romaji_font.face_name,
                    round(romaji_px),
                    preset.romaji_font.x_scale,
                )
                romaji_w = QtGui.QFontMetricsF(romaji_font).horizontalAdvance(romaji_text)
                if romaji_w > max_content_w:
                    r_scale = max(0.45, max_content_w / max(1.0, romaji_w))
                    romaji_font = _make_qfont(
                        preset.romaji_font.font_name,
                        preset.romaji_font.face_name,
                        round(romaji_px * r_scale),
                        preset.romaji_font.x_scale,
                    )
                    romaji_w = QtGui.QFontMetricsF(romaji_font).horizontalAdvance(romaji_text)

            # Check if romaji or overhanging edge rubies need slightly wider plate
            extra_left = 0.0
            extra_right = 0.0
            if ruby_anchors:
                first_cx, _, first_k = ruby_anchors[0]
                last_cx, _, last_k = ruby_anchors[-1]
                extra_left = max(extra_left, fm_ruby.horizontalAdvance(first_k) * 0.5 - first_cx)
                extra_right = max(extra_right, last_cx + fm_ruby.horizontalAdvance(last_k) * 0.5 - text_w)
            if romaji_w > text_w:
                over = (romaji_w - text_w) * 0.5
                extra_left = max(extra_left, over)
                extra_right = max(extra_right, over)

            left_origin = pad_x + math.ceil(extra_left)
            plate_w = max(8, int(math.ceil(left_origin + text_w + pad_x + extra_right)))
            main_baseline_y = pad_top + main_ascent
            plate_h = max(8, int(math.ceil(main_baseline_y + main_descent + pad_bot)))

            # Build per-state brushes (honoring singer roles & inline bracket harmony!)
            line_before_fill = preset.brush("before_fill")
            line_after_fill = preset.brush("after_fill")
            if line.number in self.line_roles:
                rb, ra = self.line_roles[line.number]
                line_before_fill = _tint_brush(line_before_fill, rb)
                line_after_fill = _tint_brush(line_after_fill, ra)

            harm_spans = (
                karaoke.bracket_harmony_spans(text)
                if self.inline_harmony is not None
                else []
            )
            harm_before_fill = (
                _tint_brush(preset.brush("before_fill"), self.inline_harmony[0])
                if self.inline_harmony
                else line_before_fill
            )
            harm_after_fill = (
                _tint_brush(preset.brush("after_fill"), self.inline_harmony[1])
                if self.inline_harmony
                else line_after_fill
            )

            # Build vector QPainterPaths for main text (split into normal + harmony if needed)
            main_path_normal = QtGui.QPainterPath()
            main_path_harm = QtGui.QPainterPath()
            for ci, (cx0, _cx1, cfont, ch) in enumerate(char_items):
                if ch.isspace():
                    continue
                in_h = any(s0 <= ci < s1 for s0, s1 in harm_spans)
                target_path = main_path_harm if in_h else main_path_normal
                if self.glyph_check:
                    self.glyph_check(line.number, cfont, ch)
                target_path.addText(left_origin + cx0, main_baseline_y, cfont, ch)

            # Build furigana vector path (with anti-overlap horizontal squeeze)
            ruby_path = QtGui.QPainterPath()
            ruby_baseline_y = main_baseline_y - main_ascent - ruby_gap - fm_ruby.descent() - (ruby_edge1_px + (ruby_edge2_px if preset.ruby_font.use_edge2 else 0.0)) * fit_scale
            for ri, (cx, cell_w, kana_str) in enumerate(ruby_anchors):
                kw = max(1.0, fm_ruby.horizontalAdvance(kana_str))
                left_lim = (cx - ruby_anchors[ri - 1][0]) if ri > 0 else 1e6
                right_lim = (ruby_anchors[ri + 1][0] - cx) if ri + 1 < len(ruby_anchors) else 1e6
                room = min(cell_w + cur_main_px * 1.15, left_lim - 4.0 * s, right_lim - 4.0 * s)
                sx = min(1.0, max(0.45, room / kw))
                sub_path = QtGui.QPainterPath()
                if self.glyph_check:
                    self.glyph_check(line.number, ruby_font, kana_str)
                sub_path.addText(0.0, 0.0, ruby_font, kana_str)
                tr = QtGui.QTransform()
                tr.translate(left_origin + cx - (kw * sx) * 0.5, ruby_baseline_y)
                if sx < 0.995:
                    tr.scale(sx, 1.0)
                ruby_path.addPath(tr.map(sub_path))

            # Build romaji vector path
            romaji_path = QtGui.QPainterPath()
            romaji_baseline_y = main_baseline_y + main_descent + cur_edge_pad + romaji_gap + romaji_edge_pad * fit_scale + (
                QtGui.QFontMetricsF(romaji_font).ascent() if romaji_font else 0.0
            )
            if romaji_text and romaji_font is not None:
                rx = left_origin + (text_w - romaji_w) * 0.5
                if self.glyph_check:
                    self.glyph_check(line.number, romaji_font, romaji_text)
                romaji_path.addText(rx, romaji_baseline_y, romaji_font, romaji_text)

            main_grad_rect = QtCore.QRectF(
                left_origin, main_baseline_y - main_ascent, max(1.0, text_w), max(1.0, main_ascent + main_descent)
            )
            ruby_grad_rect = QtCore.QRectF(
                left_origin, ruby_baseline_y - fm_ruby.ascent(), max(1.0, text_w), max(1.0, fm_ruby.height())
            )
            romaji_grad_rect = QtCore.QRectF(
                left_origin,
                romaji_baseline_y - (QtGui.QFontMetricsF(romaji_font).ascent() if romaji_font else 12.0),
                max(1.0, text_w),
                max(1.0, QtGui.QFontMetricsF(romaji_font).height() if romaji_font else 16.0),
            )

            def _render_plate(is_after: bool) -> QtGui.QImage:
                img = QtGui.QImage(plate_w, plate_h, QtGui.QImage.Format.Format_RGBA8888_Premultiplied)
                img.fill(QtCore.Qt.GlobalColor.transparent)
                p = QtGui.QPainter(img)
                p.setRenderHints(
                    QtGui.QPainter.RenderHint.Antialiasing
                    | QtGui.QPainter.RenderHint.TextAntialiasing
                    | QtGui.QPainter.RenderHint.SmoothPixmapTransform
                )
                prefix = "after_" if is_after else "before_"
                fill_b = line_after_fill if is_after else line_before_fill
                harm_b = harm_after_fill if is_after else harm_before_fill
                e1_b = preset.brush(prefix + "edge1")
                e2_b = preset.brush(prefix + "edge2")
                dec_b = preset.brush(prefix + "decor")

                # Main text (normal + harmony)
                _paint_layered_path(
                    p, main_path_normal, main_grad_rect,
                    fill_b, e1_b, e2_b, dec_b,
                    e1_px, preset.main_font.use_edge2, e2_px,
                    preset.decor_kind, cur_decor_px,
                )
                if not main_path_harm.isEmpty():
                    _paint_layered_path(
                        p, main_path_harm, main_grad_rect,
                        harm_b, e1_b, e2_b, dec_b,
                        e1_px, preset.main_font.use_edge2, e2_px,
                        preset.decor_kind, cur_decor_px,
                    )

                # Furigana (Ruby) — supports follow-main or independent custom colors + sweep on/off
                if not ruby_path.isEmpty():
                    r_after = is_after and preset.ruby_sweep
                    if preset.ruby_color_mode == "custom":
                        r_fill = n3_model.BrushSpec(
                            "solid", preset.ruby_after_color if r_after else preset.ruby_before_color
                        )
                        r_e1 = n3_model.BrushSpec("solid", preset.ruby_edge_color)
                        r_e2 = preset.brush(("after_" if r_after else "before_") + "edge2")
                        r_dec = preset.brush(("after_" if r_after else "before_") + "decor")
                    else:
                        r_pref = "after_" if r_after else "before_"
                        r_fill = line_after_fill if r_after else line_before_fill
                        r_e1 = preset.brush(r_pref + "edge1")
                        r_e2 = preset.brush(r_pref + "edge2")
                        r_dec = preset.brush(r_pref + "decor")
                    _paint_layered_path(
                        p, ruby_path, ruby_grad_rect,
                        r_fill, r_e1, r_e2, r_dec,
                        ruby_edge1_px * fit_scale, preset.ruby_font.use_edge2, ruby_edge2_px * fit_scale,
                        preset.decor_kind, cur_decor_px * 0.65,
                    )

                # Romaji — supports follow-main or independent custom colors + sweep on/off
                if not romaji_path.isEmpty():
                    m_after = is_after and preset.romaji_sweep
                    if preset.romaji_color_mode == "custom":
                        m_fill = n3_model.BrushSpec(
                            "solid", preset.romaji_after_color if m_after else preset.romaji_before_color
                        )
                        m_e1 = n3_model.BrushSpec("solid", preset.romaji_edge_color)
                        m_e2 = preset.brush(("after_" if m_after else "before_") + "edge2")
                        m_dec = preset.brush(("after_" if m_after else "before_") + "decor")
                    else:
                        m_pref = "after_" if m_after else "before_"
                        m_fill = line_after_fill if m_after else line_before_fill
                        m_e1 = preset.brush(m_pref + "edge1")
                        m_e2 = preset.brush(m_pref + "edge2")
                        m_dec = preset.brush(m_pref + "decor")
                    _paint_layered_path(
                        p, romaji_path, romaji_grad_rect,
                        m_fill, m_e1, m_e2, m_dec,
                        romaji_edge1_px * fit_scale,
                        preset.romaji_font.use_edge2,
                        romaji_edge2_px * fit_scale,
                        preset.decor_kind, cur_decor_px * 0.55,
                    )
                p.end()
                return img

            before_img = _render_plate(False)
            after_img = _render_plate(True)

            # Build per-run wipe segments mapped into plate pixel coordinates
            run_segs: list[RunSegment] = []
            char_cursor = 0
            for a_cs, b_cs, word in line.runs:
                wlen = len(word)
                if wlen == 0:
                    continue
                end_cursor = min(len(char_items), char_cursor + wlen)
                if char_cursor < end_cursor:
                    rx0 = left_origin + char_items[char_cursor][0]
                    rx1 = left_origin + char_items[end_cursor - 1][1]
                    # Expand first/last run out to include stroke edges cleanly
                    if char_cursor == 0:
                        rx0 = max(0.0, rx0 - cur_edge_pad - 2.0)
                    if end_cursor == len(char_items):
                        rx1 = min(float(plate_w), rx1 + cur_edge_pad + cur_decor_px + 2.0)
                    run_segs.append(RunSegment(a_cs / 100.0, b_cs / 100.0, rx0, rx1))
                char_cursor = end_cursor

            # Compute horizontal canvas position for this slot
            if lay.mode == "dual_stagger":
                if slot == 0:
                    target_text_x = h_margin + max(0.0, (safe_width - text_w) * 0.08)
                else:
                    target_text_x = self.width - h_margin - text_w - max(0.0, (safe_width - text_w) * 0.08)
                canvas_x = round(target_text_x - left_origin)
            else:
                target_text_x = (self.width - text_w) * 0.5
                canvas_x = round(target_text_x - left_origin)

            # Clamp softly so plate never drifts off screen
            canvas_x = max(round(h_margin * 0.3 - left_origin), min(self.width - plate_w + round(pad_x * 0.5), canvas_x))
            canvas_y = round(slot_tops[slot] + ruby_block_h + cur_edge_pad - pad_top)

            # Optional automatic countdown cue dots after long instrumental gaps
            cue_spec: CueDotsSpec | None = None
            stripped = text.lstrip()
            has_explicit_cue = bool(stripped) and stripped[0] in _CUE_CHARS
            if self.config.auto_cue_dots and not has_explicit_cue:
                sing_start = line.start / 100.0
                prev_end_s = (self.lines[idx - 1].end / 100.0) if idx > 0 else 0.0
                gap_s = sing_start - prev_end_s
                trigger = (idx == 0 and sing_start >= 2.2) or (idx > 0 and gap_s >= self.config.cue_gap_sec)
                if trigger:
                    lead_dur = min(2.25, max(0.9, sing_start - begin_s if sing_start > begin_s else 1.5))
                    lead_start = max(begin_s, sing_start - lead_dur)
                    cue_spec = self._build_cue_dots_spec(
                        line_number=line.number,
                        preset=preset,
                        dot_count=self.config.cue_dot_count,
                        lead_start_sec=lead_start,
                        line_start_sec=sing_start,
                        line_text_left_x=canvas_x + left_origin,
                        line_baseline_y=canvas_y + main_baseline_y,
                        main_px=cur_main_px,
                        e1_px=e1_px,
                        e2_px=e2_px,
                        decor_px=cur_decor_px,
                        h_margin=h_margin,
                        main_ascent=main_ascent,
                        ruby_block_h=ruby_block_h,
                    )

            sing_start_s = line.start / 100.0
            sing_end_s = line.end / 100.0
            lead_room = max(0.0, sing_start_s - begin_s)
            eff_fade_in = 0.0 if (begin_s <= 0.001 and sing_start_s < 0.35) else min(fade_in_sec, lead_room)
            eff_fade_out = min(fade_out_sec, max(0.0, end_s - sing_end_s))

            return LinePlate(
                line_index=idx,
                line_number=line.number,
                text=text,
                slot=slot,
                begin_sec=begin_s,
                end_sec=end_s,
                sing_start_sec=sing_start_s,
                sing_end_sec=sing_end_s,
                canvas_x=canvas_x,
                canvas_y=canvas_y,
                before_plate=before_img,
                after_plate=after_img,
                runs=run_segs,
                fade_in_sec=eff_fade_in,
                fade_out_sec=eff_fade_out,
                cue_dots=cue_spec,
            )

    def _build_cue_dots_spec(
        self,
        *,
        line_number: int,
        preset: n3_model.NicoStylePreset,
        dot_count: int,
        lead_start_sec: float,
        line_start_sec: float,
        line_text_left_x: float,
        line_baseline_y: float,
        main_px: float,
        e1_px: float,
        e2_px: float,
        decor_px: float,
        h_margin: float,
        main_ascent: float,
        ruby_block_h: float,
    ) -> CueDotsSpec:
        s = self.scale
        dot_px = max(14.0, main_px * 0.52)
        dot_family = self.cue_font_family or preset.main_font.font_name
        dot_font = _make_qfont(dot_family, "Regular", round(dot_px), 100)
        fm = QtGui.QFontMetricsF(dot_font)
        ch = self.config.cue_dot_char
        if self.glyph_check:
            self.glyph_check(line_number, dot_font, ch)
        ch_w = max(dot_px * 0.75, fm.horizontalAdvance(ch))
        gap = ch_w * 0.35
        total_w = dot_count * ch_w + max(0, dot_count - 1) * gap

        ce1 = max(1.2 * s, e1_px * 0.72)
        ce2 = max(1.0 * s, e2_px * 0.72)
        pad = math.ceil(ce1 + (ce2 if preset.main_font.use_edge2 else 0.0) + decor_px + 8.0 * s)
        pw = max(8, int(math.ceil(total_w + 2 * pad)))
        ph = max(8, int(math.ceil(fm.height() + 2 * pad)))
        baseline = pad + fm.ascent()

        path = QtGui.QPainterPath()
        centers: list[float] = []
        for i in range(dot_count):
            dx = pad + i * (ch_w + gap)
            path.addText(dx, baseline, dot_font, ch)
            centers.append(dx + ch_w * 0.5)

        grect = QtCore.QRectF(pad, baseline - fm.ascent(), max(1.0, total_w), max(1.0, fm.height()))

        def _make_dot_plate(is_after: bool) -> QtGui.QImage:
            img = QtGui.QImage(pw, ph, QtGui.QImage.Format.Format_RGBA8888_Premultiplied)
            img.fill(QtCore.Qt.GlobalColor.transparent)
            p = QtGui.QPainter(img)
            p.setRenderHints(
                QtGui.QPainter.RenderHint.Antialiasing | QtGui.QPainter.RenderHint.TextAntialiasing
            )
            prefix = "after_" if is_after else "before_"
            _paint_layered_path(
                p, path, grect,
                preset.brush(prefix + "fill"),
                preset.brush(prefix + "edge1"),
                preset.brush(prefix + "edge2"),
                preset.brush(prefix + "decor"),
                ce1, preset.main_font.use_edge2, ce2,
                preset.decor_kind, decor_px * 0.65,
            )
            p.end()
            return img

        # Place to the left of the line if room allows, otherwise neatly above left start
        if line_text_left_x - (total_w + 18.0 * s) >= h_margin * 0.45:
            plate_x = round(line_text_left_x - total_w - 16.0 * s - pad)
            plate_y = round(line_baseline_y - main_ascent * 0.5 - ph * 0.5)
        else:
            plate_x = round(max(h_margin * 0.5, line_text_left_x) - pad)
            plate_y = round(line_baseline_y - main_ascent - ruby_block_h - ph - 4.0 * s)

        return CueDotsSpec(
            dot_count=dot_count,
            lead_start_sec=lead_start_sec,
            line_start_sec=line_start_sec,
            x_right=line_text_left_x,
            baseline_y=line_baseline_y,
            dot_size_px=dot_px,
            before_plate=_make_dot_plate(False),
            after_plate=_make_dot_plate(True),
            dot_x_centers=tuple(centers),
            plate_x=plate_x,
            plate_y=plate_y,
        )

    def has_active_content(self, t_sec: float) -> bool:
        return any(b <= t_sec < e for b, e in self._windows)

    def paint_onto(self, painter: QtGui.QPainter, t_sec: float, *, y_offset: int = 0) -> None:
        """Composite all active lyric plates + cue dots onto an open QPainter (lazy-building visible plates)."""
        for idx in self._active_indices(t_sec):
            plate = self._get_plate(idx)
            alpha = plate.opacity(t_sec)
            if alpha <= 0.001:
                continue
            painter.save()
            if alpha < 0.999:
                painter.setOpacity(alpha)

            # Optional countdown cue dots before singing starts
            cue = plate.cue_dots
            if cue is not None and cue.lead_start_sec <= t_sec < cue.line_start_sec + 0.08:
                dur = max(0.05, cue.line_start_sec - cue.lead_start_sec)
                progress = max(0.0, min(1.0, (t_sec - cue.lead_start_sec) / dur))
                # Light up 1..N dots smoothly as countdown progresses
                lit_count = int(math.floor(progress * cue.dot_count))
                pw = cue.before_plate.width()
                ph = cue.before_plate.height()
                if lit_count <= 0:
                    split_x = 0.0
                elif lit_count >= cue.dot_count:
                    split_x = float(pw)
                else:
                    split_x = (cue.dot_x_centers[lit_count - 1] + cue.dot_x_centers[lit_count]) * 0.5
                if split_x > 0.5:
                    src_l = QtCore.QRectF(0.0, 0.0, split_x, float(ph))
                    dst_l = QtCore.QRectF(float(cue.plate_x), float(cue.plate_y - y_offset), split_x, float(ph))
                    painter.drawImage(dst_l, cue.after_plate, src_l)
                if split_x < pw - 0.5:
                    src_r = QtCore.QRectF(split_x, 0.0, float(pw) - split_x, float(ph))
                    dst_r = QtCore.QRectF(float(cue.plate_x) + split_x, float(cue.plate_y - y_offset), float(pw) - split_x, float(ph))
                    painter.drawImage(dst_r, cue.before_plate, src_r)

            # Composite main plate split cleanly at subpixel wipe_x
            pw = float(plate.before_plate.width())
            ph = float(plate.before_plate.height())
            wx = max(0.0, min(pw, plate.wipe_x(t_sec)))
            if wx > 0.25:
                src_left = QtCore.QRectF(0.0, 0.0, wx, ph)
                dst_left = QtCore.QRectF(float(plate.canvas_x), float(plate.canvas_y - y_offset), wx, ph)
                painter.drawImage(dst_left, plate.after_plate, src_left)
            if wx < pw - 0.25:
                src_right = QtCore.QRectF(wx, 0.0, pw - wx, ph)
                dst_right = QtCore.QRectF(float(plate.canvas_x) + wx, float(plate.canvas_y - y_offset), pw - wx, ph)
                painter.drawImage(dst_right, plate.before_plate, src_right)

            painter.restore()

    def _frame_state_key(self, t_sec: float) -> tuple:
        """Compact visual state key so identical consecutive frames skip redundant raster/copy."""
        items: list[tuple] = []
        for idx in self._active_indices(t_sec):
            plate = self._get_plate(idx)
            alpha = plate.opacity(t_sec)
            if alpha <= 0.001:
                continue
            wx = max(0.0, min(float(plate.before_plate.width()), plate.wipe_x(t_sec)))
            cue = plate.cue_dots
            lit = -1
            if cue is not None and cue.lead_start_sec <= t_sec < cue.line_start_sec + 0.08:
                dur = max(0.05, cue.line_start_sec - cue.lead_start_sec)
                prog = max(0.0, min(1.0, (t_sec - cue.lead_start_sec) / dur))
                lit = int(math.floor(prog * cue.dot_count))
            items.append((idx, round(alpha, 3), round(wx, 2), lit))
        return tuple(items)

    def render_overlay_image(self, t_sec: float) -> QtGui.QImage:
        """Render a transparent RGBA8888 overlay QImage for the given timestamp."""
        if self._overlay_canvas is None:
            self._overlay_canvas = QtGui.QImage(
                self.width, self.height, QtGui.QImage.Format.Format_RGBA8888_Premultiplied
            )
        img = self._overlay_canvas
        img.fill(QtCore.Qt.GlobalColor.transparent)
        if self.has_active_content(t_sec):
            p = QtGui.QPainter(img)
            p.setRenderHints(
                QtGui.QPainter.RenderHint.Antialiasing
                | QtGui.QPainter.RenderHint.SmoothPixmapTransform
            )
            self.paint_onto(p, t_sec)
            p.end()
        return img.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)

    def render_overlay_rgba_bytes(self, t_sec: float) -> bytes:
        """Return raw straight-alpha RGBA bytes (width*height*4) for FFmpeg rawvideo pipe."""
        key = self._frame_state_key(t_sec)
        if not key:
            if self._empty_rgba_bytes is None:
                self._empty_rgba_bytes = bytes(self.width * self.height * 4)
            return self._empty_rgba_bytes
        if key == self._last_frame_key and self._last_frame_bytes is not None:
            return self._last_frame_bytes
        img = self.render_overlay_image(t_sec)
        expected = self.width * self.height * 4
        raw = bytes(img.constBits())[:expected]
        self._last_frame_key = key
        self._last_frame_bytes = raw
        return raw

    def compute_roi_band(self) -> tuple[int, int]:
        """Compute exact even-aligned vertical strip (roi_y, roi_h) covering all plates and cue dots."""
        all_plates = self.plates
        if not all_plates:
            return 0, min(self.height, 4)
        min_y = self.height
        max_y = 0
        for plate in all_plates:
            min_y = min(min_y, plate.canvas_y)
            max_y = max(max_y, plate.canvas_y + plate.before_plate.height())
            if plate.cue_dots is not None:
                min_y = min(min_y, plate.cue_dots.plate_y)
                max_y = max(max_y, plate.cue_dots.plate_y + plate.cue_dots.before_plate.height())
        if max_y <= min_y:
            return 0, min(self.height, 4)
        roi_y = max(0, min(self.height - 2, min_y)) & ~1
        end_y = min(self.height, max(roi_y + 2, max_y))
        roi_h = min(self.height - roi_y, (end_y - roi_y + 1) & ~1)
        roi_h = max(2, roi_h)
        return roi_y, roi_h

    def render_overlay_roi_rgba_bytes(self, t_sec: float, roi_y: int, roi_h: int) -> bytes:
        """Render only the cropped subtitle ROI strip (width x roi_h) as straight-alpha RGBA bytes."""
        expected = self.width * roi_h * 4
        key = self._frame_state_key(t_sec)
        if not key:
            if self._roi_empty_bytes is None or self._roi_empty_bytes[0] != roi_h:
                self._roi_empty_bytes = (roi_h, bytes(expected))
            return self._roi_empty_bytes[1]
        full_key = (roi_y, roi_h, key)
        if full_key == self._last_roi_key and self._last_roi_bytes is not None:
            return self._last_roi_bytes
        if self._roi_canvas is None or self._roi_canvas.height() != roi_h:
            self._roi_canvas = QtGui.QImage(
                self.width, roi_h, QtGui.QImage.Format.Format_RGBA8888_Premultiplied
            )
        img = self._roi_canvas
        img.fill(QtCore.Qt.GlobalColor.transparent)
        p = QtGui.QPainter(img)
        p.setRenderHints(
            QtGui.QPainter.RenderHint.Antialiasing
            | QtGui.QPainter.RenderHint.SmoothPixmapTransform
        )
        self.paint_onto(p, t_sec, y_offset=roi_y)
        p.end()
        straight = img.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
        raw = bytes(straight.constBits())[:expected]
        self._last_roi_key = full_key
        self._last_roi_bytes = raw
        return raw

    def render_preview_image(
        self,
        t_sec: float,
        background: QtGui.QImage | None = None,
        *,
        display_size: tuple[int, int] | None = None,
    ) -> QtGui.QImage:
        """Composite subtitles onto an optional video frame or sleek dark preview stage."""
        w, h = display_size or (self.width, self.height)
        canvas = QtGui.QImage(w, h, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
        p = QtGui.QPainter(canvas)
        p.setRenderHints(
            QtGui.QPainter.RenderHint.Antialiasing
            | QtGui.QPainter.RenderHint.SmoothPixmapTransform
        )
        if background is not None and not background.isNull():
            scaled = background.scaled(
                w,
                h,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            p.fillRect(0, 0, w, h, QtGui.QColor("#09111E"))
            bx = (w - scaled.width()) // 2
            by = (h - scaled.height()) // 2
            p.drawImage(bx, by, scaled)
        else:
            bg_grad = QtGui.QLinearGradient(0, 0, 0, h)
            bg_grad.setColorAt(0.0, QtGui.QColor("#0F1E36"))
            bg_grad.setColorAt(0.55, QtGui.QColor("#162B4D"))
            bg_grad.setColorAt(1.0, QtGui.QColor("#0B1629"))
            p.fillRect(0, 0, w, h, bg_grad)
        p.scale(w / self.width, h / self.height)
        self.paint_onto(p, t_sec)
        p.end()
        return canvas


def extract_video_frame(
    video_path: str | Path,
    seconds: float,
    width: int = 960,
    height: int = 540,
) -> QtGui.QImage | None:
    """Fast-seek and decode a single background video frame as QImage for Step 5 preview."""
    if not video_path or not Path(video_path).is_file():
        return None
    ensure_qt_app()
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1"
    )
    cmd = [
        get_ffmpeg_exe(),
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-ss",
        f"{max(0.0, float(seconds)):.3f}",
        "-i",
        str(Path(video_path).resolve()),
        "-an",
        "-sn",
        "-vf",
        vf,
        "-frames:v",
        "1",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=15, creationflags=_FLAGS)
    expected = width * height * 3
    if proc.returncode != 0 or len(proc.stdout) < expected:
        return None
    raw = proc.stdout[:expected]
    img = QtGui.QImage(raw, width, height, width * 3, QtGui.QImage.Format.Format_RGB888)
    return img.copy()


class VideoPreviewStream:
    """Persistent lightweight FFmpeg rawvideo pipe for smooth Step 5 background playback."""

    def __init__(
        self,
        video_path: str | Path,
        width: int,
        height: int,
        *,
        start_sec: float = 0.0,
        fps: float = 15.0,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self.video_path = str(Path(video_path).resolve(strict=True))
        self.width = max(2, int(width) & ~1)
        self.height = max(2, int(height) & ~1)
        self.start_sec = max(0.0, float(start_sec))
        self.fps = max(4.0, min(30.0, float(fps)))
        self._clock_fn = clock_fn
        self._frame_size = self.width * self.height * 3
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest_bytes: bytes | None = None
        self._latest_pts: float = -1.0
        self._last_delivered_pts: float = -1.0
        self._eof = False

        vf = (
            f"fps={self.fps:g},"
            f"scale={self.width}:{self.height}:force_original_aspect_ratio=decrease:flags=fast_bilinear,"
            f"pad={self.width}:{self.height}:(ow-iw)/2:(oh-ih)/2"
        )
        cmd = [
            get_ffmpeg_exe(),
            "-hide_banner",
            "-nostdin",
            "-v", "error",
            "-ss", f"{self.start_sec:.3f}",
            "-i", self.video_path,
            "-an", "-sn", "-dn",
            "-vf", vf,
            "-pix_fmt", "rgb24",
            "-f", "rawvideo",
            "-",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=_FLAGS,
        )
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _read_exact(self, stream, n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n and not self._stop.is_set():
            chunk = stream.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf) if len(buf) == n else None

    def _reader(self) -> None:
        stream = self._proc.stdout
        if stream is None:
            self._eof = True
            return
        idx = 0
        try:
            while not self._stop.is_set():
                pts = self.start_sec + idx / self.fps
                if self._clock_fn is not None:
                    while not self._stop.is_set():
                        try:
                            ahead = pts - float(self._clock_fn())
                        except Exception:
                            break
                        if ahead <= 0.25:
                            break
                        self._stop.wait(0.015)
                    if self._stop.is_set():
                        break
                raw = self._read_exact(stream, self._frame_size)
                if raw is None:
                    break
                with self._lock:
                    self._latest_bytes = raw
                    self._latest_pts = pts
                idx += 1
        except Exception:
            pass
        finally:
            self._eof = True
            try:
                stream.close()
            except OSError:
                pass

    def latest_frame(self) -> QtGui.QImage | None:
        with self._lock:
            if self._latest_bytes is None or self._latest_pts == self._last_delivered_pts:
                return None
            raw = self._latest_bytes
            self._last_delivered_pts = self._latest_pts
        img = QtGui.QImage(raw, self.width, self.height, self.width * 3, QtGui.QImage.Format.Format_RGB888)
        return img.copy()

    @property
    def active(self) -> bool:
        return not self._stop.is_set() and (not self._eof or self._latest_bytes is not None)

    def close(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        proc = self._proc
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
        except Exception:
            pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        self._thread.join(timeout=0.5)


def _canonical_fps(fps: float) -> tuple[float, str]:
    """Snap rounded NTSC display rates (23.98 / 29.97 / 59.94) to exact rational rates."""
    ntsc = (
        (23.976, 24000 / 1001, "24000/1001"),
        (29.97, 30000 / 1001, "30000/1001"),
        (47.952, 48000 / 1001, "48000/1001"),
        (59.94, 60000 / 1001, "60000/1001"),
    )
    for approx, exact, rational in ntsc:
        if abs(fps - approx) <= 0.012:
            return exact, rational
    if abs(fps - round(fps)) <= 1e-4:
        iv = int(round(fps))
        return float(iv), str(iv)
    return fps, f"{fps:.6f}".rstrip("0").rstrip(".")


def probe_video_stream(video_path: str | Path) -> dict[str, Any]:
    """Probe video dimensions, exact fps, and duration using FFmpeg."""
    vp = Path(video_path).resolve(strict=True)
    proc = subprocess.run(
        [get_ffmpeg_exe(), "-hide_banner", "-nostdin", "-i", str(vp)],
        capture_output=True,
        timeout=20,
        creationflags=_FLAGS,
    )
    text = proc.stderr.decode("utf-8", errors="replace")
    width, height, fps = 0, 0, 60.0
    for line in text.splitlines():
        if "Video:" in line and "attached pic" not in line:
            m_dim = re.search(r",\s*(\d{2,5})x(\d{2,5})(?:[\s,\[])", line)
            if m_dim:
                width, height = int(m_dim.group(1)), int(m_dim.group(2))
            m_fps = re.search(r"(\d+(?:\.\d+)?)\s*(?:fps|tbr)\b", line)
            if m_fps:
                val = float(m_fps.group(1))
                if 5.0 <= val <= 240.0:
                    fps = val
            if width and height:
                break
    if not width or not height:
        raise ValueError("无法读取背景视频画面尺寸，请检查视频流。")
    fps, fps_str = _canonical_fps(fps)
    dur = 0.0
    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m_dur:
        dur = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
    if dur <= 0.0:
        import delivery
        dur = delivery.duration(vp, "Video")
    return {"width": width, "height": height, "fps": fps, "fps_str": fps_str, "duration": dur}


def render_video_overlay(
    video_path: str | Path,
    lrc_path: str | Path,
    output_mp4: str | Path,
    config: n3_model.NicoKaraConfig,
    *,
    singer_roles: dict | None = None,
    crf: int = 16,
    preset: str = "veryfast",
    encoder: str = "libx264",
    progress: Callable[[str], None] = lambda _msg: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> Path:
    """Burn native NicoKara gradient + dual-outline RGBA frames onto video_path via FFmpeg pipe."""
    ensure_qt_app()
    vp = Path(video_path).resolve(strict=True)
    lp = Path(lrc_path).resolve(strict=True)
    out = Path(output_mp4).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    req_encoder = (encoder or "libx264").strip().lower()
    enc_name, enc_args = h264_encode_args(req_encoder, crf=crf, preset=preset)

    progress("正在读取视频规格并预渲染 NicoKara 字幕层…")
    info = probe_video_stream(vp)
    width = info["width"]
    height = info["height"]
    fps = info["fps"]
    duration = info["duration"]
    total_frames = max(1, int(math.ceil(duration * fps)) + 1)

    lrc_text = lyrics.read_draft(lp)[0]
    compositor = NicoFrameCompositor(
        lrc_text, config, width=width, height=height, singer_roles=singer_roles
    )
    roi_y, roi_h = compositor.compute_roi_band()

    fps_str = info.get("fps_str") or _canonical_fps(fps)[1]
    cmd = [
        get_ffmpeg_exe(),
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-i",
        str(vp),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgba",
        "-s",
        f"{width}x{roi_h}",
        "-r",
        fps_str,
        "-i",
        "-",
        "-filter_complex",
        f"[0:v:0][1:v:0]overlay=0:{roi_y}:shortest=1:format=auto[v]",
        "-map",
        "[v]",
        "-an",
        *enc_args,
        str(out),
    ]

    with TemporaryDirectory(prefix="nico-render-") as tmpdir:
        log_path = Path(tmpdir) / "ffmpeg.log"
        with log_path.open("w+b") as log_file:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=log_file,
                creationflags=_FLAGS,
            )
            assert proc.stdin is not None
            try:
                last_pct = -1
                enc_tag = f"（{enc_name}）" if enc_name != "libx264" else ""
                for frame_idx in range(total_frames):
                    if cancelled():
                        proc.kill()
                        raise InterruptedError("已取消 NicoKara 字幕渲染")
                    t_sec = frame_idx / fps
                    frame_bytes = compositor.render_overlay_roi_rgba_bytes(t_sec, roi_y, roi_h)
                    try:
                        proc.stdin.write(frame_bytes)
                    except (BrokenPipeError, OSError):
                        # FFmpeg finished early via shortest=1 (normal at tail)
                        break
                    pct = min(99, int(100 * (frame_idx + 1) / total_frames))
                    if pct != last_pct:
                        last_pct = pct
                        progress(f"正在渲染 NicoKara 渐变双描边字幕{enc_tag} · {pct}%")
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                while True:
                    if cancelled():
                        proc.kill()
                        raise InterruptedError("已取消 NicoKara 字幕渲染")
                    try:
                        proc.wait(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                out.unlink(missing_ok=True)
                raise

            if proc.returncode != 0:
                log_file.seek(0)
                err_text = log_file.read().decode("utf-8", errors="replace")[-1200:]
                out.unlink(missing_ok=True)
                if req_encoder == "auto" and enc_name != "libx264" and not cancelled():
                    progress(f"硬件编码器 {enc_name} 失败，自动回退 CPU (libx264)…")
                    return render_video_overlay(
                        vp,
                        lp,
                        out,
                        config,
                        singer_roles=singer_roles,
                        crf=crf,
                        preset=preset,
                        encoder="libx264",
                        progress=progress,
                        cancelled=cancelled,
                    )
                raise RuntimeError(f"NicoKara 字幕合成失败：{err_text or 'FFmpeg 异常退出'}")

    progress("NicoKara 字幕画面渲染完成")
    return out


def render_video_subprocess(
    video_path: str | Path,
    lrc_path: str | Path,
    output_mp4: str | Path,
    config: n3_model.NicoKaraConfig,
    *,
    singer_roles: dict | None = None,
    crf: int = 16,
    preset: str = "veryfast",
    encoder: str = "libx264",
    progress: Callable[[str], None] = lambda _msg: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> Path:
    """Invoke nico_renderer.py render-video in a clean offscreen Qt subprocess (thread-safe)."""
    with TemporaryDirectory(prefix="nico-sub-") as tmpdir:
        tmp = Path(tmpdir)
        cfg_path = tmp / "nico_config.json"
        cfg_path.write_text(json.dumps(config.to_dict(), ensure_ascii=False), encoding="utf-8")
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "render-video",
            str(Path(video_path).resolve()),
            str(Path(lrc_path).resolve()),
            str(Path(output_mp4).resolve()),
            "--config",
            str(cfg_path),
            "--crf",
            str(int(crf)),
            "--preset",
            str(preset),
            "--encoder",
            str(encoder or "libx264"),
        ]
        if singer_roles:
            roles_path = tmp / "roles.json"
            roles_path.write_text(json.dumps(singer_roles, ensure_ascii=False), encoding="utf-8")
            cmd.extend(["--roles", str(roles_path)])

        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["PYTHONIOENCODING"] = "utf-8"

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=_FLAGS,
        )
        assert proc.stdout is not None and proc.stderr is not None
        stderr_chunks: list[str] = []

        import queue
        import threading

        progress_q: queue.Queue[str | None] = queue.Queue()

        def _drain_stdout():
            try:
                for line in proc.stdout:
                    progress_q.put(line)
            finally:
                progress_q.put(None)

        def _drain_stderr():
            for line in proc.stderr:
                stderr_chunks.append(line)

        t_out = threading.Thread(target=_drain_stdout, daemon=True)
        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_out.start()
        t_err.start()
        try:
            stdout_eof = False
            while True:
                if cancelled():
                    proc.kill()
                    raise InterruptedError("已取消 NicoKara 字幕渲染")
                try:
                    line = progress_q.get(timeout=0.15)
                except queue.Empty:
                    if stdout_eof and proc.poll() is not None:
                        break
                    continue
                if line is None:
                    stdout_eof = True
                    if proc.poll() is not None:
                        break
                else:
                    line_s = line.strip()
                    if line_s.startswith("PROGRESS:"):
                        progress(line_s[len("PROGRESS:"):].strip())
            proc.wait(timeout=5)
            t_out.join(timeout=2)
            t_err.join(timeout=2)
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            raise
        finally:
            for stream in (proc.stdout, proc.stderr):
                try:
                    stream.close()
                except OSError:
                    pass

        if proc.returncode != 0:
            err = "".join(stderr_chunks)[-1200:].strip()
            raise RuntimeError(err or f"NicoKara 渲染子进程退出码 {proc.returncode}")
        return Path(output_mp4).resolve()


def render_alpha_overlay_mov(
    lrc_path: str | Path,
    output_mov: str | Path,
    config: n3_model.NicoKaraConfig,
    *,
    width: int = 1920,
    height: int = 1080,
    fps: float = 60.0,
    duration_sec: float | None = None,
    singer_roles: dict | None = None,
    progress: Callable[[str], None] = lambda _msg: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> Path:
    """Render standalone lossless straight-alpha QuickTime (.mov, qtrle/argb) subtitle track for PR / AE / Resolve."""
    ensure_qt_app()
    lp = Path(lrc_path).resolve(strict=True)
    out = Path(output_mov).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    lrc_text = lyrics.read_draft(lp)[0]
    compositor = NicoFrameCompositor(
        lrc_text, config, width=int(width), height=int(height), singer_roles=singer_roles
    )
    fps_val, fps_str = _canonical_fps(fps)
    dur = float(duration_sec) if (duration_sec is not None and duration_sec > 0) else 0.0
    if dur <= 0.0:
        dur = max((e for _b, e in compositor._windows), default=1.0) + 0.5
    total_frames = max(1, int(math.ceil(dur * fps_val)))

    cmd = [
        get_ffmpeg_exe(),
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgba",
        "-s",
        f"{int(width)}x{int(height)}",
        "-r",
        fps_str,
        "-i",
        "-",
        "-an",
        "-c:v",
        "qtrle",
        "-pix_fmt",
        "argb",
        str(out),
    ]
    progress("正在渲染透明字幕轨 (.mov Alpha)…")
    with TemporaryDirectory(prefix="nico-alpha-") as tmpdir:
        log_path = Path(tmpdir) / "ffmpeg.log"
        with log_path.open("w+b") as log_file:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=log_file,
                creationflags=_FLAGS,
            )
            assert proc.stdin is not None
            try:
                last_pct = -1
                for frame_idx in range(total_frames):
                    if cancelled():
                        proc.kill()
                        raise InterruptedError("已取消透明字幕轨渲染")
                    t_sec = frame_idx / fps_val
                    frame_bytes = compositor.render_overlay_rgba_bytes(t_sec)
                    try:
                        proc.stdin.write(frame_bytes)
                    except (BrokenPipeError, OSError):
                        break
                    pct = min(99, int(100 * (frame_idx + 1) / total_frames))
                    if pct != last_pct:
                        last_pct = pct
                        progress(f"正在渲染透明字幕轨 · {pct}%")
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                while True:
                    if cancelled():
                        proc.kill()
                        raise InterruptedError("已取消透明字幕轨渲染")
                    try:
                        proc.wait(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                out.unlink(missing_ok=True)
                raise

            if proc.returncode != 0:
                log_file.seek(0)
                err_text = log_file.read().decode("utf-8", errors="replace")[-1200:]
                out.unlink(missing_ok=True)
                raise RuntimeError(f"透明字幕轨编码失败：{err_text or 'FFmpeg 异常退出'}")

    progress("透明字幕轨渲染完成")
    return out


def render_alpha_overlay_subprocess(
    lrc_path: str | Path,
    output_mov: str | Path,
    config: n3_model.NicoKaraConfig,
    *,
    width: int = 1920,
    height: int = 1080,
    fps: float = 60.0,
    duration_sec: float | None = None,
    singer_roles: dict | None = None,
    progress: Callable[[str], None] = lambda _msg: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> Path:
    """Render standalone transparent .mov subtitle track in an isolated offscreen Qt subprocess."""
    with TemporaryDirectory(prefix="nico-alpha-sub-") as tmpdir:
        tmp = Path(tmpdir)
        cfg_path = tmp / "nico_config.json"
        cfg_path.write_text(json.dumps(config.to_dict(), ensure_ascii=False), encoding="utf-8")
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "render-alpha",
            str(Path(lrc_path).resolve()),
            str(Path(output_mov).resolve()),
            "--config",
            str(cfg_path),
            "--width",
            str(int(width)),
            "--height",
            str(int(height)),
            "--fps",
            str(float(fps)),
        ]
        if duration_sec is not None and duration_sec > 0:
            cmd.extend(["--duration", str(float(duration_sec))])
        if singer_roles:
            roles_path = tmp / "roles.json"
            roles_path.write_text(json.dumps(singer_roles, ensure_ascii=False), encoding="utf-8")
            cmd.extend(["--roles", str(roles_path)])

        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["PYTHONIOENCODING"] = "utf-8"

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=_FLAGS,
        )
        assert proc.stdout is not None and proc.stderr is not None
        stderr_chunks: list[str] = []
        import queue
        import threading

        progress_q: queue.Queue[str | None] = queue.Queue()

        def _drain_stdout():
            try:
                for line in proc.stdout:
                    progress_q.put(line)
            finally:
                progress_q.put(None)

        def _drain_stderr():
            for line in proc.stderr:
                stderr_chunks.append(line)

        t_out = threading.Thread(target=_drain_stdout, daemon=True)
        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_out.start()
        t_err.start()
        try:
            stdout_eof = False
            while True:
                if cancelled():
                    proc.kill()
                    raise InterruptedError("已取消透明字幕轨渲染")
                try:
                    line = progress_q.get(timeout=0.15)
                except queue.Empty:
                    if stdout_eof and proc.poll() is not None:
                        break
                    continue
                if line is None:
                    stdout_eof = True
                    if proc.poll() is not None:
                        break
                else:
                    line_s = line.strip()
                    if line_s.startswith("PROGRESS:"):
                        progress(line_s[len("PROGRESS:"):].strip())
            proc.wait(timeout=5)
            t_out.join(timeout=2)
            t_err.join(timeout=2)
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            raise
        finally:
            for stream in (proc.stdout, proc.stderr):
                try:
                    stream.close()
                except OSError:
                    pass

        if proc.returncode != 0:
            err = "".join(stderr_chunks)[-1200:].strip()
            raise RuntimeError(err or f"透明字幕轨渲染退出码 {proc.returncode}")
        return Path(output_mov).resolve()


def inspect_pixels_subprocess(text, config, video="", roles=None, max_samples=16):
    """Use the same offscreen font environment as delivery, including from Qt workers."""
    payload = dict(text=text, config=config.to_dict(), video=str(video or ""),
                   roles=roles, max_samples=max_samples)
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), "inspect-pixels"],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"), capture_output=True,
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8"),
        creationflags=_FLAGS, timeout=300)
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace").strip()[-1000:]
                           or "Nico 像素检查进程异常退出")
    return json.loads(result.stdout)


def _load_config_arg(config_path: str | None) -> n3_model.NicoKaraConfig:
    if not config_path:
        return n3_model.default_config()
    p = Path(config_path)
    if p.suffix.lower() == ".n3proj":
        return n3_model.load_n3proj(p)
    return n3_model.NicoKaraConfig.from_dict(json.loads(p.read_text(encoding="utf-8-sig")))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NicoKara 原生渐变双描边字幕渲染与 .n3proj 工具")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("inspect-pixels", help="从标准输入读取 Nico 字幕检查参数 JSON")

    p_rv = sub.add_parser("render-video", help="将 NicoKara 渐变双描边字幕渲染叠加到背景视频")
    p_rv.add_argument("video")
    p_rv.add_argument("lrc")
    p_rv.add_argument("output")
    p_rv.add_argument("--config", help="NicoKaraConfig JSON 或 .n3proj 路径")
    p_rv.add_argument("--roles", help="声部分色 JSON 路径")
    p_rv.add_argument("--crf", type=int, default=16)
    p_rv.add_argument("--preset", default="veryfast")
    p_rv.add_argument("--encoder", default="libx264", choices=sorted(SUPPORTED_H264_ENCODERS))

    p_ra = sub.add_parser("render-alpha", help="导出带透明通道的 QuickTime (.mov) 字幕叠层轨供 PR / AE / 达芬奇使用")
    p_ra.add_argument("lrc")
    p_ra.add_argument("output")
    p_ra.add_argument("--config", help="NicoKaraConfig JSON 或 .n3proj 路径")
    p_ra.add_argument("--roles", help="声部分色 JSON 路径")
    p_ra.add_argument("--width", type=int, default=1920)
    p_ra.add_argument("--height", type=int, default=1080)
    p_ra.add_argument("--fps", type=float, default=60.0)
    p_ra.add_argument("--duration", type=float, default=0.0)

    p_pf = sub.add_parser("preview-frame", help="导出单帧 PNG 预览")
    p_pf.add_argument("lrc")
    p_pf.add_argument("output")
    p_pf.add_argument("--seconds", type=float, default=0.0)
    p_pf.add_argument("--config", help="NicoKaraConfig JSON 或 .n3proj 路径")
    p_pf.add_argument("--video", default="")
    p_pf.add_argument("--roles", help="声部分色 JSON 路径")
    p_pf.add_argument("--width", type=int, default=960)
    p_pf.add_argument("--height", type=int, default=540)

    p_in = sub.add_parser("import-n3", help="将 .n3proj 导入为 NicoKaraConfig JSON")
    p_in.add_argument("source")
    p_in.add_argument("output")

    p_ex = sub.add_parser("export-n3", help="将 LRC 与配置导出为兼容 .n3proj")
    p_ex.add_argument("lrc")
    p_ex.add_argument("output")
    p_ex.add_argument("--config", help="NicoKaraConfig JSON 或 .n3proj 路径")
    p_ex.add_argument("--template", default="")
    p_ex.add_argument("--video", default="")
    p_ex.add_argument("--audio", default="")
    p_ex.add_argument("--overwrite", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "inspect-pixels":
        import subtitle_pixels
        data = json.load(sys.stdin.buffer)
        data["config"] = n3_model.NicoKaraConfig.from_dict(data["config"])
        print(json.dumps(subtitle_pixels.inspect_nico(**data), ensure_ascii=False))
        return 0
    if args.cmd == "import-n3":
        cfg = n3_model.load_n3proj(args.source)
        Path(args.output).write_text(json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"ok": True, "output": str(Path(args.output).resolve()), "presets": len(cfg.presets)}, ensure_ascii=False))
        return 0

    if args.cmd == "export-n3":
        cfg = _load_config_arg(args.config)
        out_p, notes = n3_model.save_n3proj(
            cfg,
            args.lrc,
            args.output,
            template_path=args.template or None,
            video_path=args.video,
            audio_path=args.audio,
            overwrite=args.overwrite,
        )
        print(json.dumps({"ok": True, "output": str(out_p), "warnings": notes}, ensure_ascii=False))
        return 0

    roles = json.loads(Path(args.roles).read_text(encoding="utf-8-sig")) if args.roles else None
    cfg = _load_config_arg(args.config)

    if args.cmd == "preview-frame":
        ensure_qt_app()
        lrc_text = lyrics.read_draft(args.lrc)[0]
        comp = NicoFrameCompositor(lrc_text, cfg, width=args.width, height=args.height, singer_roles=roles)
        bg = extract_video_frame(args.video, args.seconds, args.width, args.height) if args.video else None
        img = comp.render_preview_image(args.seconds, bg)
        out = Path(args.output).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        img.save(str(out), "PNG")
        print(json.dumps({"ok": True, "output": str(out), "warnings": comp.notes}, ensure_ascii=False))
        return 0

    if args.cmd == "render-alpha":
        def _emit_a(msg: str) -> None:
            print(f"PROGRESS:{msg}", flush=True)

        out = render_alpha_overlay_mov(
            args.lrc,
            args.output,
            cfg,
            width=args.width,
            height=args.height,
            fps=args.fps,
            duration_sec=args.duration if args.duration > 0 else None,
            singer_roles=roles,
            progress=_emit_a,
        )
        print(json.dumps({"ok": True, "output": str(out)}, ensure_ascii=False), flush=True)
        return 0

    if args.cmd == "render-video":
        def _emit(msg: str) -> None:
            print(f"PROGRESS:{msg}", flush=True)

        out = render_video_overlay(
            args.video,
            args.lrc,
            args.output,
            cfg,
            singer_roles=roles,
            crf=args.crf,
            preset=args.preset,
            encoder=args.encoder,
            progress=_emit,
        )
        print(json.dumps({"ok": True, "output": str(out)}, ensure_ascii=False), flush=True)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
