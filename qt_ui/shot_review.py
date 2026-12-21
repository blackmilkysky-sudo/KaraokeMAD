"""Standalone PySide6 shot review dialog for Utatsumugi (歌紡ぎ) MAD projects.

Provides ``ShotReviewDialog(project, library, parent=None)`` with:
- Lazy page-based storyboard thumbnail loading (10x8 grid, 128x88 cell, top 128x72 frame).
- On-demand async HD frame decoding (~800px width, aspect-preserving) via local FFmpeg
  with first / mid / last frame switching (exclusive ``end``), bounded LRU cache,
  single-worker concurrency, stale-result discard, and clean shutdown.
- Search by shot ID, tags, character (and note) plus filters
  (all / on_timeline / matched / review / no_face / skipped / modified).
- Large preview, source info, timeline usage (first time & use count), time/frame span,
  reference similarity score (not probability), and notes.
- Non-destructive manual review actions (target / non-target / skip / restore auto) and tag editing.
- Read-only handling of ``project`` and ``library``; returns ``dialog.overrides`` and ``dialog.selected_shot``.
"""
from __future__ import annotations

from collections import OrderedDict
import math
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Any, Callable

from PySide6 import QtCore, QtGui, QtWidgets

from qt_ui.theme import THEME, apply_windows_backdrop, build_stylesheet, mono_font, qcolor, ui_font
from qt_ui.widgets import FrostedMenu, GlassCard, PillButton

DEFAULT_FPS = 24000.0 / 1001.0

SHEET_COLS = 10
SHEET_ROWS = 8
SHEET_PER_PAGE = SHEET_COLS * SHEET_ROWS  # 80 shots per storyboard page
CELL_WIDTH = 128
CELL_HEIGHT = 88
THUMB_WIDTH = 128
THUMB_HEIGHT = 72

HD_FRAME_TARGET_WIDTH = 800
HD_CACHE_MAX_ITEMS = 24
HD_DECODE_TIMEOUT_SEC = 10.0

FRAME_POSITIONS: tuple[tuple[str, str], ...] = (
    ("first", "首帧"),
    ("mid", "中间"),
    ("last", "末帧"),
)
_FRAME_POS_LABEL: dict[str, str] = dict(FRAME_POSITIONS)

_SHOT_KEY_RE = re.compile(r"^(\d+)-(\d+)$")
_TAG_SPLIT_RE = re.compile(r"[,，、;；\s]+")

PRESET_TAGS: tuple[str, ...] = (
    "特写",
    "有角色",
    "同框",
    "夜景",
    "星空",
    "夕阳",
    "海边",
    "天空",
    "微笑",
    "流泪",
    "背影",
    "片头文字",
)

FILTER_SPECS: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("on_timeline", "已上时间线"),
    ("matched", "已匹配"),
    ("review", "待复核"),
    ("no_face", "无人脸"),
    ("skipped", "已跳过"),
    ("modified", "已改动"),
)

_FFMPEG_CACHE: str | None = None
_FFMPEG_PROBED: bool = False


def _normalize_tags(raw: Any) -> list[str]:
    """Normalize tags from list/tuple/str into a deduplicated ordered list of non-empty strings."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = _TAG_SPLIT_RE.split(raw.strip())
    elif isinstance(raw, (list, tuple, set)):
        parts = []
        for item in raw:
            if item is None:
                continue
            text = str(item).strip()
            if text:
                parts.append(text)
    else:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for part in parts:
        cleaned = part.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _parse_faces(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (list, tuple)):
        return len(value)
    num = _parse_int(value)
    return max(0, num) if num is not None else None


def _shot_sort_key(shot_id: str) -> tuple[int, int, int, str]:
    m = _SHOT_KEY_RE.match(shot_id)
    if m:
        return (0, int(m.group(1)), int(m.group(2)), shot_id)
    return (1, 0, 0, shot_id)


def _format_sec(sec: float) -> str:
    sec = max(0.0, float(sec))
    mins = int(sec // 60)
    rem = sec - mins * 60
    return f"{mins:02d}:{rem:05.2f}"


def _extract_project_fps(project: dict[str, Any]) -> float:
    fps_raw = project.get("fps")
    if isinstance(fps_raw, dict):
        num = _parse_float(fps_raw.get("num"))
        den = _parse_float(fps_raw.get("den"))
        if num and den and num > 0 and den > 0:
            return num / den
    else:
        val = _parse_float(fps_raw)
        if val and val > 0:
            return val
    return DEFAULT_FPS


def _extract_videos(project: dict[str, Any], default_fps: float) -> list[dict[str, Any]]:
    raw_videos: Any = None
    media = project.get("media")
    if isinstance(media, dict) and isinstance(media.get("videos"), list):
        raw_videos = media.get("videos")
    elif isinstance(project.get("sources"), list):
        # Legacy timeline.json compatibility
        raw_videos = project.get("sources")
    if not isinstance(raw_videos, list):
        return []

    videos: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_videos):
        if isinstance(entry, dict):
            path_str = str(entry.get("path") or "").strip()
            orig_str = str(entry.get("original") or path_str).strip()
            vfps = _parse_float(entry.get("fps"))
            videos.append(
                {
                    "id": str(entry.get("id") or f"v{idx + 1}"),
                    "path": path_str,
                    "original": orig_str,
                    "fps": vfps if (vfps and vfps > 0) else default_fps,
                }
            )
        elif isinstance(entry, str):
            videos.append(
                {
                    "id": f"v{idx + 1}",
                    "path": entry.strip(),
                    "original": entry.strip(),
                    "fps": default_fps,
                }
            )
        else:
            videos.append({"id": f"v{idx + 1}", "path": "", "original": "", "fps": default_fps})
    return videos


def _extract_vision_meta(project: dict[str, Any]) -> tuple[str, float | None, dict[str, Any]]:
    vmeta: Any = None
    metadata = project.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("vision"), dict):
        vmeta = metadata.get("vision")
    elif isinstance(project.get("vision"), dict):
        vmeta = project.get("vision")
    if not isinstance(vmeta, dict):
        return "", None, {}

    character = str(vmeta.get("character") or "").strip()
    threshold = _parse_float(vmeta.get("threshold"))
    if threshold is not None and not (0.0 < threshold <= 1.0):
        threshold = None
    raw_shots = vmeta.get("shots")
    shots_map = raw_shots if isinstance(raw_shots, dict) else {}
    return character, threshold, shots_map


class _TimelineUsage:
    """Aggregated timeline placement info for a single shot key."""

    __slots__ = ("count", "first_frame", "first_sec")

    def __init__(self, count: int = 0, first_frame: int | None = None, first_sec: float | None = None) -> None:
        self.count = count
        self.first_frame = first_frame
        self.first_sec = first_sec


def _extract_timeline_usage(project: dict[str, Any], project_fps: float) -> dict[str, _TimelineUsage]:
    """Scan ``project['tracks']['video'][*]['clips']`` (or legacy ``cuts``) for shot usage."""
    clip_lists: list[list[Any]] = []
    tracks = project.get("tracks")
    if isinstance(tracks, dict) and isinstance(tracks.get("video"), list):
        for tr in tracks["video"]:
            if isinstance(tr, dict) and isinstance(tr.get("clips"), list):
                clip_lists.append(tr["clips"])
    elif isinstance(project.get("cuts"), list):
        # Legacy timeline.json compatibility
        clip_lists.append(project["cuts"])

    usage_map: dict[str, _TimelineUsage] = {}
    for clips in clip_lists:
        for clip in clips:
            if not isinstance(clip, dict):
                continue
            raw_shot = clip.get("shot")
            if not isinstance(raw_shot, str):
                continue
            shot_id = raw_shot.strip()
            if not shot_id:
                continue
            start_f = _parse_int(clip.get("start"))
            if start_f is not None and start_f < 0:
                start_f = 0
            entry = usage_map.get(shot_id)
            if entry is None:
                entry = _TimelineUsage(count=1, first_frame=start_f)
                usage_map[shot_id] = entry
            else:
                entry.count += 1
                if start_f is not None:
                    if entry.first_frame is None or start_f < entry.first_frame:
                        entry.first_frame = start_f

    rate = project_fps if project_fps > 0 else DEFAULT_FPS
    for entry in usage_map.values():
        if entry.first_frame is not None:
            entry.first_sec = entry.first_frame / rate
    return usage_map


def compute_shot_frame(start: int | None, end: int | None, position: str = "mid") -> int | None:
    """Compute a valid frame index inside half-open shot interval ``[start, end)``.

    ``end`` is exclusive, so valid frame indices satisfy ``start <= frame <= end - 1``.
    Returns ``None`` when ``start``/``end`` are missing or ``end <= start``.
    """
    if start is None or end is None:
        return None
    s = max(0, int(start))
    e = int(end)
    if e <= s:
        return None
    last_frame = e - 1
    if position == "first":
        return s
    if position == "last":
        return last_frame
    return (s + last_frame) // 2


def _resolve_ffmpeg_exe() -> str | None:
    global _FFMPEG_CACHE, _FFMPEG_PROBED
    if _FFMPEG_PROBED:
        return _FFMPEG_CACHE
    _FFMPEG_PROBED = True
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        exe = get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            _FFMPEG_CACHE = str(exe)
            return _FFMPEG_CACHE
    except Exception:
        pass
    found = shutil.which("ffmpeg")
    _FFMPEG_CACHE = str(found) if found else None
    return _FFMPEG_CACHE


def build_ffmpeg_frame_command(
    ffmpeg_exe: str,
    video_path: str | Path,
    frame_index: int,
    fps: float,
    target_width: int = HD_FRAME_TARGET_WIDTH,
) -> list[str]:
    """Build argument-separated FFmpeg command to decode one aspect-preserving ~800px PNG frame to stdout."""
    rate = float(fps) if (fps and math.isfinite(fps) and fps > 0) else DEFAULT_FPS
    sec = max(0.0, float(max(0, int(frame_index))) / rate)
    w = max(64, int(target_width))
    return [
        str(ffmpeg_exe),
        "-nostdin",
        "-v",
        "error",
        "-ss",
        f"{sec:.6f}",
        "-i",
        str(video_path),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
        "-frames:v",
        "1",
        "-vf",
        f"scale={w}:{w}:force_original_aspect_ratio=decrease:flags=lanczos",
        "-f",
        "image2pipe",
        "-vcodec",
        "png",
        "-",
    ]


def _terminate_process(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=1.5)
    except Exception:
        pass


class _AsyncFrameDecoder(QtCore.QObject):
    """Single-worker async HD frame decoder with bounded LRU cache, stale cancellation, and safe shutdown."""

    frame_ready = QtCore.Signal(int, str, str, int, object, str)
    # (req_id, shot_id, position, frame_index, qimage_or_None, error_msg)

    MAX_CACHE = HD_CACHE_MAX_ITEMS

    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._closed = False
        self._pending: tuple[int, str, str, int, str, float] | None = None
        self._active_proc: subprocess.Popen[bytes] | None = None
        self._active_cancel = threading.Event()
        self._cache: OrderedDict[tuple[str, int], QtGui.QImage] = OrderedDict()
        self._thread: threading.Thread | None = None
        self._decode_impl: Callable[
            [str, int, float, int, threading.Event], tuple[QtGui.QImage | None, str]
        ] = self._decode_via_ffmpeg

    def set_decode_impl(
        self,
        fn: Callable[[str, int, float, int, threading.Event], tuple[QtGui.QImage | None, str]],
    ) -> None:
        """Override frame decode implementation (intended for deterministic unit tests)."""
        with self._lock:
            self._decode_impl = fn

    @property
    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)

    def get_cached(self, video_path: str, frame_index: int) -> QtGui.QImage | None:
        key = (video_path, int(frame_index))
        with self._lock:
            img = self._cache.get(key)
            if img is not None:
                self._cache.move_to_end(key)
                return img
        return None

    def _put_cached(self, video_path: str, frame_index: int, img: QtGui.QImage) -> None:
        key = (video_path, int(frame_index))
        with self._lock:
            if self._closed:
                return
            self._cache[key] = img
            self._cache.move_to_end(key)
            while len(self._cache) > self.MAX_CACHE:
                self._cache.popitem(last=False)

    def cancel_inflight(self) -> None:
        """Discard queued request and terminate any active FFmpeg decode process."""
        with self._lock:
            self._pending = None
            self._active_cancel.set()
            proc = self._active_proc
        _terminate_process(proc)

    def request(
        self,
        req_id: int,
        shot_id: str,
        position: str,
        frame_index: int,
        video_path: str,
        fps: float,
    ) -> QtGui.QImage | None:
        """Return cached QImage immediately if present; otherwise queue async decode (latest-wins)."""
        cached = self.get_cached(video_path, frame_index)
        if cached is not None:
            return cached
        with self._lock:
            if self._closed:
                return None
            self._pending = (req_id, shot_id, position, int(frame_index), video_path, float(fps))
            self._active_cancel.set()
            proc = self._active_proc
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run,
                    name="utatsumugi-shot-hd-decoder",
                    daemon=True,
                )
                self._thread.start()
            self._wake.set()
        _terminate_process(proc)
        return None

    def _run(self) -> None:
        while True:
            self._wake.wait()
            self._wake.clear()
            while True:
                with self._lock:
                    if self._closed:
                        return
                    req = self._pending
                    if req is None:
                        break
                    self._pending = None
                    cancel_ev = threading.Event()
                    self._active_cancel = cancel_ev
                    decode_fn = self._decode_impl

                req_id, shot_id, position, frame_index, video_path, fps = req
                cached = self.get_cached(video_path, frame_index)
                if cached is not None:
                    qimg, err = cached, ""
                else:
                    try:
                        qimg, err = decode_fn(video_path, frame_index, fps, HD_FRAME_TARGET_WIDTH, cancel_ev)
                    except Exception as exc:
                        qimg, err = None, f"解码异常：{str(exc).strip()[:120]}"
                    if qimg is not None and not qimg.isNull():
                        self._put_cached(video_path, frame_index, qimg)

                with self._lock:
                    closed = self._closed
                if closed:
                    return
                try:
                    self.frame_ready.emit(req_id, shot_id, position, frame_index, qimg, err)
                except RuntimeError:
                    return

    def _decode_via_ffmpeg(
        self,
        video_path: str,
        frame_index: int,
        fps: float,
        target_width: int,
        cancel_ev: threading.Event,
    ) -> tuple[QtGui.QImage | None, str]:
        if not video_path or not Path(video_path).is_file():
            return None, "未找到源视频文件，已保留缩略图复核"
        ffmpeg = _resolve_ffmpeg_exe()
        if not ffmpeg:
            return None, "未找到本地 FFmpeg，已保留缩略图复核"
        if cancel_ev.is_set() or self._closed:
            return None, ""

        cmd = build_ffmpeg_frame_command(ffmpeg, video_path, frame_index, fps, target_width)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=flags,
            )
            with self._lock:
                if self._closed or cancel_ev.is_set():
                    kill_now = True
                else:
                    self._active_proc = proc
                    kill_now = False
            if kill_now:
                _terminate_process(proc)
                return None, ""

            try:
                stdout, stderr = proc.communicate(timeout=HD_DECODE_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                _terminate_process(proc)
                try:
                    proc.communicate(timeout=1.0)
                except Exception:
                    pass
                return None, "高清帧解码超时，请重试或保留缩略图复核"
        except OSError as exc:
            return None, f"无法启动本地 FFmpeg：{str(exc).strip()[:100]}"
        finally:
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None
            _terminate_process(proc)

        if self._closed or cancel_ev.is_set():
            return None, ""
        if proc.returncode != 0 or not stdout:
            err_txt = (stderr or b"").decode("utf-8", errors="replace").strip().splitlines()
            short = err_txt[-1][:110] if err_txt else ""
            msg = f"解码失败：{short}" if short else "无法解码该帧（可能超出视频末尾），已保留缩略图复核"
            return None, msg

        img = QtGui.QImage.fromData(stdout, "PNG")
        if img.isNull():
            return None, "高清帧图像无效，已保留缩略图复核"
        return img, ""

    def shutdown(self) -> None:
        """Stop worker thread cleanly and terminate any running FFmpeg process."""
        with self._lock:
            self._closed = True
            self._pending = None
            self._active_cancel.set()
            proc = self._active_proc
            thread = self._thread
        _terminate_process(proc)
        self._wake.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.5)
        with self._lock:
            self._cache.clear()


def resolve_thumbnail_spec(video_path: str, shot_key: str) -> tuple[Path, int, int, int] | None:
    """Resolve storyboard contact sheet path and crop origin (x, y) for ``shot_key``.

    Contact sheets sit alongside ``video_path`` as ``<stem>_<page>.jpg`` (1-based page),
    80 shots per page, 10 columns x 8 rows, cell size 128x88 with the top 128x72 holding the frame.
    """
    if not video_path or not shot_key or "-" not in shot_key:
        return None
    _, num_str = shot_key.split("-", 1)
    try:
        shot_num = int(num_str)
    except ValueError:
        return None
    if shot_num < 1:
        return None

    page_idx, slot = divmod(shot_num - 1, SHEET_PER_PAGE)
    page_num = page_idx + 1
    col = slot % SHEET_COLS
    row = slot // SHEET_COLS
    x = col * CELL_WIDTH
    y = row * CELL_HEIGHT
    vpath = Path(video_path)
    sheet_path = vpath.with_name(f"{vpath.stem}_{page_num}.jpg")
    return sheet_path, x, y, page_num


class _LazyThumbnailProvider:
    """On-demand storyboard thumbnail loader with bounded LRU caches and zero video decoding."""

    MAX_SHEETS = 8
    MAX_PIXMAPS = 320

    def __init__(self) -> None:
        self._sheets: OrderedDict[Path, QtGui.QImage] = OrderedDict()
        self._pixmaps: OrderedDict[tuple[str, str], QtGui.QPixmap | None] = OrderedDict()
        self._missing_sheets: set[Path] = set()
        self._loaded_sheet_paths: list[Path] = []
        self._loaded_set: set[Path] = set()

    @property
    def loaded_sheet_paths(self) -> tuple[Path, ...]:
        """Contact sheet files actually read from disk so far (useful for diagnostics/tests)."""
        return tuple(self._loaded_sheet_paths)

    def get_pixmap(self, video_path: str, shot_key: str) -> QtGui.QPixmap | None:
        cache_key = (video_path, shot_key)
        if cache_key in self._pixmaps:
            self._pixmaps.move_to_end(cache_key)
            return self._pixmaps[cache_key]

        spec = resolve_thumbnail_spec(video_path, shot_key)
        if spec is None:
            self._put_pixmap(cache_key, None)
            return None

        sheet_path, x, y, _page = spec
        if sheet_path in self._missing_sheets:
            self._put_pixmap(cache_key, None)
            return None

        sheet = self._sheets.get(sheet_path)
        if sheet is not None:
            self._sheets.move_to_end(sheet_path)
        else:
            if not sheet_path.is_file():
                self._missing_sheets.add(sheet_path)
                self._put_pixmap(cache_key, None)
                return None
            img = QtGui.QImage(str(sheet_path))
            if img.isNull():
                self._missing_sheets.add(sheet_path)
                self._put_pixmap(cache_key, None)
                return None
            sheet = img
            self._sheets[sheet_path] = sheet
            while len(self._sheets) > self.MAX_SHEETS:
                self._sheets.popitem(last=False)
            if sheet_path not in self._loaded_set:
                self._loaded_set.add(sheet_path)
                self._loaded_sheet_paths.append(sheet_path)

        if x < 0 or y < 0 or x + THUMB_WIDTH > sheet.width() or y + THUMB_HEIGHT > sheet.height():
            self._put_pixmap(cache_key, None)
            return None

        tile = sheet.copy(x, y, THUMB_WIDTH, THUMB_HEIGHT)
        if tile.isNull():
            self._put_pixmap(cache_key, None)
            return None
        pm = QtGui.QPixmap.fromImage(tile)
        if pm.isNull():
            self._put_pixmap(cache_key, None)
            return None
        self._put_pixmap(cache_key, pm)
        return pm

    def _put_pixmap(self, key: tuple[str, str], pm: QtGui.QPixmap | None) -> None:
        self._pixmaps[key] = pm
        self._pixmaps.move_to_end(key)
        while len(self._pixmaps) > self.MAX_PIXMAPS:
            self._pixmaps.popitem(last=False)


class _ShotRecord:
    """Internal working copy of one shot entry; never mutates caller's project/library dicts."""

    def __init__(
        self,
        shot_id: str,
        raw_shot: dict[str, Any],
        videos: list[dict[str, Any]],
        default_fps: float,
        default_character: str,
        threshold: float | None,
        project_overrides: dict[str, Any],
        timeline_usage: _TimelineUsage | None = None,
    ) -> None:
        self.shot_id = shot_id

        src_idx = _parse_int(raw_shot.get("source"))
        if src_idx is None:
            m = _SHOT_KEY_RE.match(shot_id)
            src_idx = (int(m.group(1)) - 1) if m else -1
        self.source: int = src_idx

        video = videos[src_idx] if 0 <= src_idx < len(videos) else None
        self.video_path: str = video["path"] if video else ""
        self.source_full_path: str = (video["original"] or video["path"]) if video else ""
        if self.source_full_path:
            p = Path(self.source_full_path)
            self.source_name = p.name or self.source_full_path
            self.source_dir = str(p.parent) if p.parent != p else ""
        elif self.source >= 0:
            self.source_name = f"素材 #{self.source + 1}"
            self.source_dir = ""
        else:
            self.source_name = "未知素材"
            self.source_dir = ""

        self.fps: float = video["fps"] if video else default_fps
        self.start: int | None = _parse_int(raw_shot.get("start"))
        self.end: int | None = _parse_int(raw_shot.get("end"))
        self.motion: float | None = _parse_float(raw_shot.get("motion"))

        self.timeline_count: int = timeline_usage.count if timeline_usage else 0
        self.timeline_first_frame: int | None = timeline_usage.first_frame if timeline_usage else None
        self.timeline_first_sec: float | None = timeline_usage.first_sec if timeline_usage else None

        raw_vision = raw_shot.get("vision")
        vision = raw_vision if isinstance(raw_vision, dict) else {}
        self.has_vision: bool = bool(vision)
        direction = {-1: "画面向左", 1: "画面向右"}.get(_parse_int(vision.get("motion_x")))
        self.motion_hints = [x for x in (vision.get("framing"), direction) if isinstance(x, str) and x]

        self.orig_tags: list[str] = _normalize_tags(vision.get("tags"))
        self.character: str = str(vision.get("character") or default_character).strip()
        self.similarity: float | None = _parse_float(vision.get("similarity"))
        self.other_similarity: float | None = _parse_float(vision.get("other_similarity"))
        self.threshold: float | None = threshold
        raw_target = vision.get("target")
        self.orig_target: bool | None = raw_target if isinstance(raw_target, bool) else None
        self.faces: int | None = _parse_faces(vision.get("faces"))
        self.orig_manual: bool = bool(vision.get("manual", False))
        self.orig_skip: bool = bool(vision.get("skip", False))
        self.orig_note: str = str(vision.get("note") or "")
        self.was_manual: bool = self.orig_manual or self.orig_skip or (shot_id in project_overrides)

        # Mutable session state
        self.mode: str = "original"  # "original" | "override" | "restore_auto"
        self.target: bool | None = self.orig_target
        self.skip: bool = self.orig_skip
        self.tags: list[str] = list(self.orig_tags)
        self.note: str = self.orig_note
        self._explicit_decision: bool = False

    # --- Derived properties ---
    @property
    def is_dirty(self) -> bool:
        return self.mode != "original"

    @property
    def effective_manual(self) -> bool:
        if self.mode == "restore_auto":
            return False
        if self.mode == "override":
            return True
        return self.was_manual

    @property
    def is_skipped(self) -> bool:
        return bool(self.skip) and self.mode != "restore_auto"

    @property
    def is_on_timeline(self) -> bool:
        return self.timeline_count > 0

    @property
    def is_matched(self) -> bool:
        if self.is_skipped:
            return False
        return self.target is True

    @property
    def is_no_face(self) -> bool:
        return self.faces == 0

    @property
    def is_review(self) -> bool:
        if self.is_skipped:
            return False
        if self.mode == "restore_auto":
            if self.target is True:
                return False
            return (self.faces != 0) or ("待确认" in self.tags)
        # Already manually confirmed as target or non-target
        if self.effective_manual and self.target is not None:
            return False
        if "待确认" in self.tags:
            return True
        if self.target is True:
            return False
        return self.faces != 0

    @property
    def can_restore_auto(self) -> bool:
        if self.mode == "restore_auto":
            return False
        return self.was_manual or self.is_dirty

    def status_summary(self) -> tuple[str, str]:
        """Return (display_label, semantic_tone) for badges."""
        if self.mode == "restore_auto":
            return "将恢复自动", "info"
        if self.is_skipped:
            return "已跳过", "err"
        if self.target is True:
            label = self.character or "主角"
            return (f"{label} · 人工" if self.effective_manual else label), "ok"
        if self.target is False and self.effective_manual:
            return "非主角 · 人工", "muted"
        if self.is_review:
            return ("待复核" if self.has_vision else "未识别 · 待复核"), "warn"
        if self.is_no_face:
            return "无人脸", "muted"
        return "待复核", "warn"

    def time_summary_short(self) -> str:
        if self.start is None or self.end is None:
            return "时间未知"
        span = max(0, self.end - self.start)
        s0 = self.start / self.fps
        s1 = self.end / self.fps
        dur = span / self.fps
        return f"{_format_sec(s0)}–{_format_sec(s1)} ({dur:.1f}s)"

    def time_summary_detail(self) -> str:
        if self.start is None or self.end is None:
            motion_txt = f" · 动感 {self.motion:.2f}" if self.motion is not None else ""
            return f"未记录帧范围{motion_txt}"
        span = max(0, self.end - self.start)
        s0 = self.start / self.fps
        s1 = self.end / self.fps
        dur = span / self.fps
        parts = [f"{_format_sec(s0)} – {_format_sec(s1)}", f"{dur:.2f}s", f"{span} 帧 (F{self.start}–F{self.end})"]
        if self.motion is not None:
            parts.append(f"动感 {self.motion:.2f}")
        parts.extend(self.motion_hints)
        return " · ".join(parts)

    def matches_search(self, tokens: list[str]) -> bool:
        if not tokens:
            return True
        hay_parts = [self.shot_id, *self.motion_hints]
        if self.character:
            hay_parts.append(self.character)
        if self.target is True and not self.is_skipped:
            hay_parts.append("主角")
        if self.tags:
            hay_parts.extend(self.tags)
        if self.note:
            hay_parts.append(self.note)
        haystack = " ".join(hay_parts).lower()
        return all(tok in haystack for tok in tokens)

    def timeline_summary_short(self) -> str:
        if self.timeline_count <= 0:
            return ""
        if self.timeline_first_sec is not None:
            base = f"已用 {_format_sec(self.timeline_first_sec)}"
            return f"{base} ×{self.timeline_count}" if self.timeline_count > 1 else base
        return f"已用 ×{self.timeline_count}"

    def timeline_summary_detail(self) -> str:
        if self.timeline_count <= 0:
            return "未使用"
        if self.timeline_first_sec is not None and self.timeline_first_frame is not None:
            return f"已使用 {self.timeline_count} 次 · 首次 {_format_sec(self.timeline_first_sec)} (F{self.timeline_first_frame})"
        return f"已使用 {self.timeline_count} 次"

    def frame_for_position(self, position: str = "mid") -> int | None:
        return compute_shot_frame(self.start, self.end, position)

    def matches_filter(self, filter_mode: str) -> bool:
        if filter_mode == "on_timeline":
            return self.is_on_timeline
        if filter_mode == "matched":
            return self.is_matched
        if filter_mode == "review":
            return self.is_review
        if filter_mode == "no_face":
            return self.is_no_face
        if filter_mode == "skipped":
            return self.is_skipped
        if filter_mode == "modified":
            return self.is_dirty
        return True

    # --- Mutations ---
    def _estimated_auto_target(self) -> bool | None:
        if self.similarity is not None:
            thr = self.threshold if self.threshold is not None else 0.88
            return bool(self.similarity >= thr)
        return None

    def _reconcile_mode(self) -> None:
        same_as_orig = (
            self.target == self.orig_target
            and self.skip == self.orig_skip
            and self.tags == self.orig_tags
            and self.note == self.orig_note
        )
        if same_as_orig and (self.was_manual or not self._explicit_decision):
            self.mode = "original"
            self._explicit_decision = False
        else:
            self.mode = "override"

    def mark_target(self, is_target: bool) -> None:
        self.target = bool(is_target)
        self.skip = False
        self._explicit_decision = True
        self._reconcile_mode()

    def mark_skip(self) -> None:
        self.skip = True
        self._explicit_decision = True
        self._reconcile_mode()

    def set_tags(self, tags: list[str] | str) -> None:
        cleaned = _normalize_tags(tags)
        if cleaned == self.tags:
            return
        self.tags = cleaned
        if self.mode == "restore_auto":
            self.mode = "override"
        self._reconcile_mode()

    def set_note(self, text: str) -> None:
        cleaned = str(text or "").strip()
        if cleaned == self.note:
            return
        self.note = cleaned
        if self.mode == "restore_auto":
            self.mode = "override"
        self._reconcile_mode()

    def restore_auto(self) -> None:
        self._explicit_decision = False
        if self.was_manual:
            self.mode = "restore_auto"
            self.skip = False
            self.target = self._estimated_auto_target()
            self.tags = list(self.orig_tags)
            self.note = self.orig_note
        else:
            self.mode = "original"
            self.target = self.orig_target
            self.skip = self.orig_skip
            self.tags = list(self.orig_tags)
            self.note = self.orig_note

    def build_override(self) -> dict[str, Any] | None:
        """Return JSON-serializable override dict, or None when restoring auto.

        Caller should only call this when ``self.is_dirty`` is True.
        """
        if self.mode == "restore_auto":
            return None
        payload: dict[str, Any] = {}
        if isinstance(self.target, bool):
            payload["target"] = self.target
        payload["tags"] = list(self.tags)
        payload["skip"] = bool(self.skip)
        if self.note != self.orig_note or self.note:
            payload["note"] = self.note
        return payload


class _FlowLayout(QtWidgets.QLayout):
    """Lightweight wrapping horizontal flow layout for removable tag chips."""

    def __init__(self, parent: QtWidgets.QWidget | None = None, spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list[QtWidgets.QLayoutItem] = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: QtWidgets.QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QtWidgets.QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QtWidgets.QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> QtCore.Qt.Orientation:
        return QtCore.Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QtCore.QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QtCore.QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QtCore.QSize:
        return self.minimumSize()

    def minimumSize(self) -> QtCore.QSize:
        size = QtCore.QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        return size + QtCore.QSize(m.left() + m.right(), m.top() + m.bottom())

    def _do_layout(self, rect: QtCore.QRect, test_only: bool) -> int:
        m = self.contentsMargins()
        eff = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x = eff.x()
        y = eff.y()
        line_height = 0
        for item in self._items:
            sz = item.sizeHint()
            next_x = x + sz.width() + self._spacing
            if next_x - self._spacing > eff.right() and line_height > 0:
                x = eff.x()
                y += line_height + self._spacing
                next_x = x + sz.width() + self._spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QtCore.QRect(QtCore.QPoint(x, y), sz))
            x = next_x
            line_height = max(line_height, sz.height())
        return y + line_height - rect.y() + m.bottom()


class _ShotListModel(QtCore.QAbstractListModel):
    """Virtual list model backing QListView for fast filtering and viewport-driven thumbnail loading."""

    RECORD_ROLE = int(QtCore.Qt.ItemDataRole.UserRole) + 1
    SHOT_ID_ROLE = int(QtCore.Qt.ItemDataRole.UserRole) + 2

    def __init__(self, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._visible: list[_ShotRecord] = []

    def set_records(self, records: list[_ShotRecord]) -> None:
        self.beginResetModel()
        self._visible = list(records)
        self.endResetModel()

    def rowCount(self, parent: QtCore.QModelIndex = QtCore.QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._visible)

    def data(self, index: QtCore.QModelIndex, role: int = int(QtCore.Qt.ItemDataRole.DisplayRole)) -> Any:
        if not index.isValid():
            return None
        row = index.row()
        if not (0 <= row < len(self._visible)):
            return None
        rec = self._visible[row]
        if role == self.RECORD_ROLE:
            return rec
        if role in (self.SHOT_ID_ROLE, int(QtCore.Qt.ItemDataRole.DisplayRole)):
            return rec.shot_id
        return None

    def record_at(self, row: int) -> _ShotRecord | None:
        if 0 <= row < len(self._visible):
            return self._visible[row]
        return None

    def row_of(self, shot_id: str) -> int:
        for idx, rec in enumerate(self._visible):
            if rec.shot_id == shot_id:
                return idx
        return -1

    def notify_row_changed(self, row: int) -> None:
        if 0 <= row < len(self._visible):
            idx = self.index(row, 0)
            self.dataChanged.emit(idx, idx, [self.RECORD_ROLE, int(QtCore.Qt.ItemDataRole.DisplayRole)])


class _ShotItemDelegate(QtWidgets.QStyledItemDelegate):
    """Antialiased custom delegate that lazily fetches thumbnails ONLY for visible rows."""

    ROW_HEIGHT = 86
    THUMB_DRAW_W = 112
    THUMB_DRAW_H = 63

    def __init__(self, thumbs: _LazyThumbnailProvider, parent: QtCore.QObject | None = None) -> None:
        super().__init__(parent)
        self._thumbs = thumbs

    def sizeHint(self, _option: QtWidgets.QStyleOptionViewItem, _index: QtCore.QModelIndex) -> QtCore.QSize:
        return QtCore.QSize(320, self.ROW_HEIGHT)

    def paint(
        self,
        painter: QtGui.QPainter,
        option: QtWidgets.QStyleOptionViewItem,
        index: QtCore.QModelIndex,
    ) -> None:
        rec: _ShotRecord | None = index.data(_ShotListModel.RECORD_ROLE)
        if rec is None:
            return

        t = THEME.tokens
        painter.save()
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)

        card_rect = QtCore.QRectF(option.rect).adjusted(4.0, 3.0, -4.0, -3.0)
        selected = bool(option.state & QtWidgets.QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QtWidgets.QStyle.StateFlag.State_MouseOver)

        if selected:
            bg = qcolor(t.surface_active)
            border_c = qcolor(t.accent)
            border_w = 1.5
        elif hovered:
            bg = qcolor(t.surface_hover)
            border_c = qcolor(t.border_glass)
            border_w = 1.0
        else:
            bg = qcolor(t.glass_card)
            border_c = qcolor(t.border_subtle)
            border_w = 1.0

        painter.setBrush(bg)
        painter.setPen(QtGui.QPen(border_c, border_w))
        painter.drawRoundedRect(card_rect, 11.0, 11.0)

        # Thumbnail (lazy fetch on viewport paint)
        tx = card_rect.left() + 9.0
        ty = card_rect.top() + (card_rect.height() - self.THUMB_DRAW_H) / 2.0
        thumb_rect = QtCore.QRectF(tx, ty, self.THUMB_DRAW_W, self.THUMB_DRAW_H)

        pm = self._thumbs.get_pixmap(rec.video_path, rec.shot_id)
        clip_path = QtGui.QPainterPath()
        clip_path.addRoundedRect(thumb_rect, 7.0, 7.0)
        painter.save()
        painter.setClipPath(clip_path)
        if pm is not None and not pm.isNull():
            painter.drawPixmap(thumb_rect.toRect(), pm)
            if rec.is_skipped:
                painter.fillRect(thumb_rect, QtGui.QColor(15, 23, 42, 115))
        else:
            painter.fillRect(thumb_rect, qcolor(t.monitor_bg))
            painter.setPen(qcolor(t.ink_muted))
            painter.setFont(ui_font(8))
            painter.drawText(thumb_rect, QtCore.Qt.AlignmentFlag.AlignCenter, "无缩略图")
        painter.restore()

        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.setPen(QtGui.QPen(qcolor(t.border_subtle), 1.0))
        painter.drawRoundedRect(thumb_rect, 7.0, 7.0)

        # Right content area
        cx = thumb_rect.right() + 11.0
        cw = max(80.0, card_rect.right() - cx - 10.0)
        top_y = card_rect.top() + 8.0

        # Row 1: shot ID + status pill + modified indicator + similarity (right aligned)
        id_font = mono_font(9)
        id_font.setWeight(QtGui.QFont.Weight.DemiBold)
        painter.setFont(id_font)
        fm_id = QtGui.QFontMetrics(id_font)
        id_w = fm_id.horizontalAdvance(rec.shot_id)
        painter.setPen(qcolor(t.ink_muted if rec.is_skipped else t.ink_primary))
        painter.drawText(
            QtCore.QRectF(cx, top_y, id_w + 4.0, 20.0),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            rec.shot_id,
        )

        # Similarity text on far right (never a percentage!)
        sim_w = 0.0
        if rec.similarity is not None:
            sim_text = f"相似度 {rec.similarity:.3f}"
            sim_font = mono_font(8)
            painter.setFont(sim_font)
            fm_sim = QtGui.QFontMetrics(sim_font)
            sim_w = fm_sim.horizontalAdvance(sim_text) + 6.0
            painter.setPen(qcolor(t.ink_secondary))
            painter.drawText(
                QtCore.QRectF(cx + cw - sim_w, top_y, sim_w, 20.0),
                QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignRight,
                sim_text,
            )

        # Status pill
        status_text, tone = rec.status_summary()
        tone_map = {
            "ok": (t.ok_bg, t.ok),
            "warn": (t.warn_bg, t.warn),
            "err": (t.err_bg, t.err),
            "info": (t.soft_bg, t.soft_fg),
            "muted": (t.surface_input, t.ink_muted),
        }
        p_bg, p_fg = tone_map.get(tone, (t.soft_bg, t.soft_fg))
        pill_font = ui_font(8, bold=True)
        painter.setFont(pill_font)
        fm_pill = QtGui.QFontMetrics(pill_font)
        pill_x = cx + id_w + 8.0
        pill_max_w = max(44.0, cw - id_w - 14.0 - sim_w - (48.0 if rec.is_dirty else 0.0))
        pill_txt = fm_pill.elidedText(status_text, QtCore.Qt.TextElideMode.ElideRight, int(pill_max_w - 12))
        pill_w = min(pill_max_w, fm_pill.horizontalAdvance(pill_txt) + 14.0)
        pill_rect = QtCore.QRectF(pill_x, top_y + 1.0, pill_w, 18.0)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(qcolor(p_bg))
        painter.drawRoundedRect(pill_rect, 9.0, 9.0)
        painter.setPen(qcolor(p_fg))
        painter.drawText(pill_rect, QtCore.Qt.AlignmentFlag.AlignCenter, pill_txt)

        if rec.is_dirty:
            dirty_font = ui_font(8, bold=True)
            fm_dirty = QtGui.QFontMetrics(dirty_font)
            dirty_text = "● 已改"
            dirty_w = fm_dirty.horizontalAdvance(dirty_text) + 4.0
            dot_x = pill_rect.right() + 6.0
            if dot_x + dirty_w <= cx + cw - sim_w:
                painter.setFont(dirty_font)
                painter.setPen(qcolor(t.accent))
                painter.drawText(
                    QtCore.QRectF(dot_x, top_y, dirty_w, 20.0),
                    QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
                    dirty_text,
                )

        # Row 2: Tags & faces summary
        row2_y = top_y + 24.0
        tag_font = ui_font(8)
        painter.setFont(tag_font)
        fm_tag = QtGui.QFontMetrics(tag_font)
        if rec.tags:
            tags_str = " · ".join(rec.tags)
            painter.setPen(qcolor(t.ink_secondary))
        else:
            tags_str = "无标签"
            painter.setPen(qcolor(t.ink_muted))
        if rec.faces is not None:
            face_suffix = " · 无人脸" if rec.faces == 0 else f" · {rec.faces} 人脸"
            tags_str = f"{tags_str}{face_suffix}"
        painter.drawText(
            QtCore.QRectF(cx, row2_y, cw, 19.0),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_tag.elidedText(tags_str, QtCore.Qt.TextElideMode.ElideRight, int(cw)),
        )

        # Row 3: Source name + time span + timeline usage + note snippet
        row3_y = row2_y + 21.0
        meta_font = ui_font(8)
        painter.setFont(meta_font)
        fm_meta = QtGui.QFontMetrics(meta_font)
        tl_short = rec.timeline_summary_short()
        tl_w = 0.0
        if tl_short:
            tl_font = ui_font(7, bold=True)
            fm_tl = QtGui.QFontMetrics(tl_font)
            tl_w = fm_tl.horizontalAdvance(tl_short) + 12.0
            if tl_w < cw * 0.55:
                tl_rect = QtCore.QRectF(cx + cw - tl_w, row3_y + 1.0, tl_w, 16.0)
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(qcolor(t.soft_bg))
                painter.drawRoundedRect(tl_rect, 8.0, 8.0)
                painter.setFont(tl_font)
                painter.setPen(qcolor(t.soft_fg))
                painter.drawText(tl_rect, QtCore.Qt.AlignmentFlag.AlignCenter, tl_short)
                tl_w += 6.0
            else:
                tl_w = 0.0

        meta_parts = [rec.source_name, rec.time_summary_short()]
        if rec.note:
            meta_parts.append(f"备注: {rec.note}")
        meta_str = " · ".join(meta_parts)
        painter.setFont(meta_font)
        painter.setPen(qcolor(t.ink_muted))
        avail_meta_w = max(40.0, cw - tl_w)
        painter.drawText(
            QtCore.QRectF(cx, row3_y, avail_meta_w, 18.0),
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft,
            fm_meta.elidedText(meta_str, QtCore.Qt.TextElideMode.ElideRight, int(avail_meta_w)),
        )

        painter.restore()


class _BadgePill(QtWidgets.QLabel):
    """Status pill matching qt_ui.widgets.StatusBadge, restyled by its owning dialog (no dangling lambdas)."""

    def __init__(self, text: str = "", tone: str = "info", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._tone = tone
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.set_tone(tone, text)

    def set_tone(self, tone: str, text: str | None = None) -> None:
        self._tone = tone
        if text is not None:
            self.setText(text)
        self.restyle()

    def restyle(self) -> None:
        t = THEME.tokens
        palette = {
            "ok": (t.ok_bg, t.ok),
            "warn": (t.warn_bg, t.warn),
            "err": (t.err_bg, t.err),
            "info": (t.soft_bg, t.soft_fg),
            "muted": (t.surface_input, t.ink_muted),
        }
        bg, fg = palette.get(self._tone, (t.soft_bg, t.soft_fg))
        self.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border-radius: 10px; "
            f"padding: 3px 10px; font-size: 8.5pt; font-weight: 600;"
        )


class _HintBadge(QtWidgets.QLabel):
    """18x18 circular '!' hover hint matching qt_ui.widgets.InfoHint, restyled by its owning dialog."""

    def __init__(self, tip: str, symbol: str = "!", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(symbol, parent)
        self._tip = tip
        self._hovered = False
        self.setFixedSize(18, 18)
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.setCursor(QtCore.Qt.CursorShape.WhatsThisCursor)
        self.setToolTip(tip)
        self.restyle()

    def restyle(self) -> None:
        t = THEME.tokens
        bg = t.surface_active if self._hovered else t.soft_bg
        fg = t.accent if self._hovered else t.ink_muted
        self.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: 1px solid {t.border_subtle}; "
            f"border-radius: 9px; font-size: 8pt; font-weight: 700; padding: 0px;"
        )

    def enterEvent(self, event: QtGui.QEnterEvent) -> None:
        self._hovered = True
        self.restyle()
        if self._tip:
            QtWidgets.QToolTip.showText(self.mapToGlobal(QtCore.QPoint(0, self.height() + 4)), self._tip, self)
        super().enterEvent(event)

    def leaveEvent(self, event: QtCore.QEvent) -> None:
        self._hovered = False
        self.restyle()
        super().leaveEvent(event)


class _PreviewCanvas(QtWidgets.QWidget):
    """HiDPI-aware aspect-preserving rounded preview canvas for thumbnails and ~800px HD frames."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._pixmap: QtGui.QPixmap | None = None
        self._placeholder: str = "选中镜头查看预览"
        self._subtext: str = ""
        self._dimmed: bool = False
        self.setMinimumSize(260, 180)
        self.setFixedHeight(224)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(398, 224)

    def set_preview(
        self,
        pixmap: QtGui.QPixmap | None,
        placeholder: str = "暂无缩略图",
        subtext: str = "",
        dimmed: bool = False,
    ) -> None:
        self._pixmap = pixmap
        self._placeholder = placeholder
        self._subtext = subtext
        self._dimmed = dimmed
        self.update()

    def has_pixmap(self) -> bool:
        return self._pixmap is not None and not self._pixmap.isNull()

    def pixmap_size(self) -> tuple[int, int] | None:
        if self._pixmap is None or self._pixmap.isNull():
            return None
        return (self._pixmap.width(), self._pixmap.height())

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        t = THEME.tokens
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)

        outer = QtCore.QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QtGui.QPainterPath()
        clip.addRoundedRect(outer, 12.0, 12.0)

        p.save()
        p.setClipPath(clip)
        p.fillRect(outer, qcolor(t.monitor_bg))

        if self._pixmap is not None and not self._pixmap.isNull():
            dpr = max(1.0, float(self.devicePixelRatioF()))
            target_w = max(1, int(round(outer.width() * dpr)))
            target_h = max(1, int(round(outer.height() * dpr)))
            scaled = self._pixmap.scaled(
                target_w,
                target_h,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            scaled.setDevicePixelRatio(dpr)
            logical_w = scaled.width() / dpr
            logical_h = scaled.height() / dpr
            dx = outer.left() + (outer.width() - logical_w) / 2.0
            dy = outer.top() + (outer.height() - logical_h) / 2.0
            p.drawPixmap(QtCore.QPointF(dx, dy), scaled)
            if self._dimmed:
                p.fillRect(outer, QtGui.QColor(15, 23, 42, 120))
        else:
            p.setPen(QtGui.QColor("#B7CBE4"))
            p.setFont(ui_font(10, bold=True))
            center_top = outer.adjusted(16, 0, -16, -18 if self._subtext else 0)
            p.drawText(center_top, QtCore.Qt.AlignmentFlag.AlignCenter, self._placeholder)
            if self._subtext:
                p.setPen(QtGui.QColor("#7B95B4"))
                p.setFont(ui_font(8))
                center_bot = outer.adjusted(16, 28, -16, 0)
                p.drawText(center_bot, QtCore.Qt.AlignmentFlag.AlignCenter, self._subtext)

        p.restore()
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        p.setPen(QtGui.QPen(qcolor(t.border_glass), 1.0))
        p.drawRoundedRect(outer, 12.0, 12.0)
        p.end()


class ShotReviewDialog(QtWidgets.QDialog):
    """Independent PySide6 shot review dialog following Utatsumugi white-blue glass theme.

    Parameters
    ----------
    project:
        Parsed ``mad_project.json`` dict (or legacy ``timeline.json`` / empty dict). Strictly read-only.
    library:
        The ``shots`` dict from ``library.json`` keyed by shot IDs such as ``"1-152"``. Strictly read-only.
    parent:
        Optional parent QWidget.

    Outputs after ``exec() == Accepted``
    ------------------------------------
    dialog.overrides:
        Dict containing only shots modified by the user, e.g.
        ``{"1-152": {"target": True, "tags": ["夜景"], "skip": False}, "1-200": None}``.
        ``None`` marks shots explicitly restored to automatic recognition.
        Empty dict when cancelled; never writes files to disk.
    dialog.selected_shot:
        Currently selected shot ID string (e.g. ``"1-152"``) for host timeline/library navigation, or ``""``.
    """

    shot_selected = QtCore.Signal(str)

    def __init__(
        self,
        project: dict[str, Any] | None,
        library: dict[str, dict[str, Any]] | None,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("镜头复核 · 歌紡ぎ")
        self.setObjectName("ShotReviewDialog")
        self.resize(1240, 750)
        self.setMinimumSize(880, 560)

        self.overrides: dict[str, dict[str, Any] | None] = {}
        self.selected_shot: str = ""

        safe_project = project if isinstance(project, dict) else {}
        safe_library = library if isinstance(library, dict) else {}

        self._fps = _extract_project_fps(safe_project)
        self._videos = _extract_videos(safe_project, self._fps)
        self._default_character, self._threshold, self._project_overrides = _extract_vision_meta(safe_project)
        self._timeline_usage = _extract_timeline_usage(safe_project, self._fps)
        self._thumbs = _LazyThumbnailProvider()
        self._frame_decoder = _AsyncFrameDecoder(self)
        self._frame_decoder.frame_ready.connect(self._on_hd_frame_ready)

        self._records: list[_ShotRecord] = []
        self._record_map: dict[str, _ShotRecord] = {}
        for shot_id in sorted(safe_library.keys(), key=_shot_sort_key):
            raw = safe_library.get(shot_id)
            if not isinstance(raw, dict):
                continue
            sid = str(shot_id)
            rec = _ShotRecord(
                shot_id=sid,
                raw_shot=raw,
                videos=self._videos,
                default_fps=self._fps,
                default_character=self._default_character,
                threshold=self._threshold,
                project_overrides=self._project_overrides,
                timeline_usage=self._timeline_usage.get(sid),
            )
            self._records.append(rec)
            self._record_map[rec.shot_id] = rec

        self._filter_mode: str = "all"
        self._syncing_detail: bool = False
        self._theme_connected: bool = False
        self._owns_local_qss: bool = False
        self._dialog_closed: bool = False
        self._tag_chip_widgets: list[QtWidgets.QWidget] = []
        self._themed_badges: list[_BadgePill] = []
        self._themed_hints: list[_HintBadge] = []

        # Right-side HD frame state
        self._hd_req_id: int = 0
        self._preview_mode: str = "thumb"  # "thumb" | "loading" | "hd" | "error"
        self._preview_position: str = "mid"  # "first" | "mid" | "last"
        self._preview_hd_pixmap: QtGui.QPixmap | None = None
        self._preview_hd_frame: int | None = None
        self._preview_hd_size: tuple[int, int] | None = None
        self._preview_error: str = ""

        self._build_ui()
        self._apply_theme_styles()

        THEME.changed.connect(self._on_theme_changed)
        self._theme_connected = True

        self._refresh_filter(preserve_shot=None)

    # ------------------------------------------------------------------ UI Build
    def _make_badge(self, text: str, tone: str, parent: QtWidgets.QWidget) -> _BadgePill:
        badge = _BadgePill(text, tone, parent)
        self._themed_badges.append(badge)
        return badge

    def _make_hint(self, tip: str, parent: QtWidgets.QWidget) -> _HintBadge:
        hint = _HintBadge(tip, parent=parent)
        self._themed_hints.append(hint)
        return hint

    def _attach_card_hint(self, card: GlassCard, tip: str) -> None:
        outer = card.layout()
        if outer is None or outer.count() == 0:
            return
        head = outer.itemAt(0).layout()
        if isinstance(head, QtWidgets.QHBoxLayout):
            hint = self._make_hint(tip, card)
            head.insertWidget(1, hint, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)

    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header
        header = QtWidgets.QHBoxLayout()
        header.setSpacing(8)
        title_lbl = QtWidgets.QLabel("镜头复核", self)
        title_lbl.setProperty("role", "page-title")
        header.addWidget(title_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(
            self._make_hint(
                "复核自动识别的镜头角色与场景标签，所有修改仅在点击「确认复核」后返回给主界面，取消不会写入任何文件。\n"
                "快捷键（非输入焦点时）：1 标为主角 · 2 非主角 · 3 跳过 · 0 恢复自动 · H 查看清晰帧 · ↑/↓ 切换镜头。",
                self,
            ),
            0,
            QtCore.Qt.AlignmentFlag.AlignVCenter,
        )
        header.addStretch(1)

        self.summary_badge = self._make_badge("共 0 镜头", "info", self)
        self.dirty_badge = self._make_badge("未改动", "muted", self)
        header.addWidget(self.summary_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.dirty_badge, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # Search & filter card
        filter_card = GlassCard(parent=self)
        filter_card.body.setSpacing(7)
        if filter_card.layout() is not None:
            filter_card.layout().setContentsMargins(14, 10, 14, 10)
        search_row = QtWidgets.QHBoxLayout()
        search_row.setSpacing(8)
        self.search_edit = QtWidgets.QLineEdit(filter_card)
        self.search_edit.setPlaceholderText("按镜头编号、标签或角色搜索（空格分隔多关键词）…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_search_changed)
        search_row.addWidget(self.search_edit, 1)

        self.btn_reset_filter = PillButton("重置筛选", variant="ghost", parent=filter_card)
        self.btn_reset_filter.clicked.connect(self.reset_filters)
        self.btn_reset_filter.setVisible(False)
        search_row.addWidget(self.btn_reset_filter, 0)
        filter_card.body.addLayout(search_row)

        # Wrapping flow layout for filter pills so 125% DPI / narrow widths never clip horizontally
        self._filter_chips_host = QtWidgets.QWidget(filter_card)
        self._filter_chips_host.setObjectName("ShotReviewFilterChipsHost")
        self._filter_chips_host.setStyleSheet("#ShotReviewFilterChipsHost { background: transparent; }")
        self._filter_chips_layout = _FlowLayout(self._filter_chips_host, spacing=6)
        self.filter_buttons: dict[str, PillButton] = {}
        for mode_key, label in FILTER_SPECS:
            btn = PillButton(label, variant="primary" if mode_key == "all" else "default", parent=self._filter_chips_host)
            btn.setProperty("filter_key", mode_key)
            btn.clicked.connect(lambda _checked=False, k=mode_key: self.set_filter(k))
            self.filter_buttons[mode_key] = btn
            self._filter_chips_layout.addWidget(btn)
        filter_card.body.addWidget(self._filter_chips_host)
        root.addWidget(filter_card)

        # Main split view
        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter, 1)

        # Left pane: shot list
        list_card = GlassCard("镜头列表", parent=splitter)
        self._attach_card_hint(list_card, "缩略图从素材同目录拼图页按需懒加载，不重新解码整集视频。")
        self.list_count_lbl = QtWidgets.QLabel("", list_card)
        self.list_count_lbl.setProperty("role", "muted")
        list_card.body.addWidget(self.list_count_lbl)

        self._list_stack = QtWidgets.QStackedWidget(list_card)
        list_card.body.addWidget(self._list_stack, 1)

        self._model = _ShotListModel(self)
        self._delegate = _ShotItemDelegate(self._thumbs, self)
        self.shot_list = QtWidgets.QListView(self._list_stack)
        self.shot_list.setModel(self._model)
        self.shot_list.setItemDelegate(self._delegate)
        self.shot_list.setUniformItemSizes(True)
        self.shot_list.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.shot_list.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.shot_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.shot_list.setMouseTracking(True)
        self.shot_list.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.shot_list.selectionModel().currentChanged.connect(self._on_current_changed)
        self._list_stack.addWidget(self.shot_list)

        # Empty state widget inside list stack
        empty_box = QtWidgets.QWidget(self._list_stack)
        e_lay = QtWidgets.QVBoxLayout(empty_box)
        e_lay.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        e_lay.setSpacing(8)
        self.empty_title_lbl = QtWidgets.QLabel("暂无可复核镜头", empty_box)
        self.empty_title_lbl.setProperty("role", "card-title")
        self.empty_title_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.empty_sub_lbl = QtWidgets.QLabel("", empty_box)
        self.empty_sub_lbl.setProperty("role", "muted")
        self.empty_sub_lbl.setWordWrap(True)
        self.empty_sub_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.empty_reset_btn = PillButton("显示全部镜头", variant="soft", parent=empty_box)
        self.empty_reset_btn.clicked.connect(self.reset_filters)
        e_lay.addWidget(self.empty_title_lbl)
        e_lay.addWidget(self.empty_sub_lbl)
        e_lay.addWidget(self.empty_reset_btn, 0, QtCore.Qt.AlignmentFlag.AlignCenter)
        self._list_stack.addWidget(empty_box)

        splitter.addWidget(list_card)

        # Right pane: scrollable detail & review editor
        detail_scroll = QtWidgets.QScrollArea(splitter)
        detail_scroll.setWidgetResizable(True)
        detail_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        detail_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        detail_host = QtWidgets.QWidget(detail_scroll)
        detail_host.setObjectName("ShotReviewDetailHost")
        detail_host.setStyleSheet("#ShotReviewDetailHost { background: transparent; }")
        detail_scroll.setWidget(detail_host)
        d_outer = QtWidgets.QVBoxLayout(detail_host)
        d_outer.setContentsMargins(0, 0, 4, 0)
        d_outer.setSpacing(8)

        self.detail_status_badge = self._make_badge("未选中", "muted", detail_host)
        detail_card = GlassCard(
            "",
            badge=self.detail_status_badge,
            parent=detail_host,
        )
        detail_card.body.setSpacing(6)
        if detail_card.layout() is not None:
            detail_card.layout().setContentsMargins(14, 10, 14, 10)
            detail_card.layout().setSpacing(6)
            head = detail_card.layout().itemAt(0).layout()
            if isinstance(head, QtWidgets.QHBoxLayout):
                self.detail_shot_lbl = QtWidgets.QLabel("—", detail_card)
                self.detail_shot_lbl.setFont(mono_font(11))
                self.detail_shot_lbl.setStyleSheet("font-weight: 700;")
                self.detail_dirty_lbl = QtWidgets.QLabel("", detail_card)
                self.detail_dirty_lbl.setProperty("role", "muted")
                head.insertWidget(0, self.detail_shot_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
                head.insertWidget(
                    1,
                    self._make_hint(
                        "选中时先立即显示 128×72 拼图缩略图；点击「查看清晰帧」或「首帧 / 中间 / 末帧」按需用本地 FFmpeg 解码约 800px 清晰画面（end 为排他端点）。",
                        detail_card,
                    ),
                    0,
                    QtCore.Qt.AlignmentFlag.AlignVCenter,
                )
                head.insertWidget(2, self.detail_dirty_lbl, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
        else:
            self.detail_shot_lbl = QtWidgets.QLabel("—", detail_card)
            self.detail_dirty_lbl = QtWidgets.QLabel("", detail_card)
        d_outer.addWidget(detail_card)

        self.preview_canvas = _PreviewCanvas(detail_card)
        detail_card.body.addWidget(self.preview_canvas)

        # On-demand HD frame controls row (compact height for 125% DPI ergonomics)
        hd_bar = QtWidgets.QHBoxLayout()
        hd_bar.setContentsMargins(0, 0, 0, 0)
        hd_bar.setSpacing(6)
        self.btn_hd_frame = PillButton("查看清晰帧", variant="soft", parent=detail_card)
        self.btn_hd_frame.setStyleSheet("padding: 4px 12px; min-height: 18px;")
        self.btn_hd_frame.setToolTip("按需用本地 FFmpeg 解码镜头中间一帧（宽约 800px，不写入素材目录）")
        self.btn_hd_frame.clicked.connect(lambda: self.request_hd_frame("mid"))
        hd_bar.addWidget(self.btn_hd_frame, 0)

        self.frame_pos_buttons: dict[str, PillButton] = {}
        for pos_key, pos_label in FRAME_POSITIONS:
            pbtn = PillButton(pos_label, variant="ghost", parent=detail_card)
            pbtn.setMinimumWidth(0)
            pbtn.setStyleSheet("padding: 4px 10px; min-height: 18px;")
            pbtn.setToolTip(f"解码并查看该镜头的{pos_label}（end 为排他端点）")
            pbtn.clicked.connect(lambda _checked=False, pk=pos_key: self.request_hd_frame(pk))
            self.frame_pos_buttons[pos_key] = pbtn
            hd_bar.addWidget(pbtn, 0)
        self.btn_frame_first = self.frame_pos_buttons["first"]
        self.btn_frame_mid = self.frame_pos_buttons["mid"]
        self.btn_frame_last = self.frame_pos_buttons["last"]
        hd_bar.addStretch(1)
        hd_bar.addWidget(
            self._make_hint(
                "「首帧」= start，「中间」= (start + end - 1) // 2，「末帧」= end - 1（end 为排他端点）。\n"
                "源视频缺失或无法解码时，仍保留缩略图正常复核。",
                detail_card,
            ),
            0,
            QtCore.Qt.AlignmentFlag.AlignVCenter,
        )
        detail_card.body.addLayout(hd_bar)

        self.preview_status_lbl = QtWidgets.QLabel("", detail_card)
        self.preview_status_lbl.setWordWrap(True)
        self.preview_status_lbl.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        detail_card.body.addWidget(self.preview_status_lbl)

        div_top = QtWidgets.QFrame(detail_card)
        div_top.setProperty("role", "divider")
        detail_card.body.addWidget(div_top)

        # Primary review actions right beneath preview so 125% DPI never requires scrolling to mark shots
        btn_row = QtWidgets.QHBoxLayout()
        btn_row.setSpacing(6)
        self.btn_target = PillButton("标为主角", variant="default", parent=detail_card)
        self.btn_non_target = PillButton("非主角", variant="default", parent=detail_card)
        self.btn_skip = PillButton("跳过", variant="default", parent=detail_card)
        self.btn_restore_auto = PillButton("恢复自动", variant="ghost", parent=detail_card)

        self.btn_target.clicked.connect(lambda: self.mark_current_target(True))
        self.btn_non_target.clicked.connect(lambda: self.mark_current_target(False))
        self.btn_skip.clicked.connect(self.mark_current_skip)
        self.btn_restore_auto.clicked.connect(self.restore_current_auto)

        for b in (self.btn_target, self.btn_non_target, self.btn_skip, self.btn_restore_auto):
            b.setMinimumWidth(0)
            b.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
            btn_row.addWidget(b, 1)
        detail_card.body.addLayout(btn_row)

        # Tag editing section (single compact input row + wrapping removable tag chips)
        tag_row = QtWidgets.QHBoxLayout()
        tag_row.setSpacing(6)
        tag_title = QtWidgets.QLabel("标签", detail_card)
        tag_title.setProperty("role", "muted")
        tag_row.addWidget(tag_title)
        tag_row.addWidget(self._make_hint("用逗号、顿号或空格分隔多个标签；点击下方标签胶囊可快速移除。", detail_card))
        self.tags_edit = QtWidgets.QLineEdit(detail_card)
        self.tags_edit.setPlaceholderText("输入标签，如：夜景, 特写, 微笑")
        self.tags_edit.setMinimumWidth(0)
        self.tags_edit.textEdited.connect(self._on_tags_edited)
        self.tags_edit.editingFinished.connect(self._commit_tags_edit)
        tag_row.addWidget(self.tags_edit, 1)
        self.btn_preset_tags = PillButton("常用标签 ▾", variant="soft", parent=detail_card)
        self.btn_preset_tags.clicked.connect(self._open_preset_tags_menu)
        tag_row.addWidget(self.btn_preset_tags, 0)
        detail_card.body.addLayout(tag_row)

        self._tag_chips_host = QtWidgets.QWidget(detail_card)
        self._tag_chips_host.setObjectName("ShotReviewTagChipsHost")
        self._tag_chips_host.setStyleSheet("#ShotReviewTagChipsHost { background: transparent; }")
        self._tag_chips_layout = _FlowLayout(self._tag_chips_host, spacing=6)
        detail_card.body.addWidget(self._tag_chips_host)

        # Metadata & note card
        info_card = GlassCard("镜头信息", parent=detail_host)
        info_card.body.setSpacing(6)
        if info_card.layout() is not None:
            info_card.layout().setContentsMargins(14, 10, 14, 10)
            info_card.layout().setSpacing(6)
        self._attach_card_hint(info_card, "时间线使用统计自 project.tracks.video[].clips；相似度是参考图向量相似度，不代表概率。")
        d_outer.addWidget(info_card)

        meta_grid = QtWidgets.QGridLayout()
        meta_grid.setContentsMargins(0, 0, 0, 0)
        meta_grid.setHorizontalSpacing(12)
        meta_grid.setVerticalSpacing(5)
        meta_grid.setColumnStretch(1, 1)

        def _row_key(text: str) -> QtWidgets.QLabel:
            lbl = QtWidgets.QLabel(text, info_card)
            lbl.setProperty("role", "muted")
            lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop | QtCore.Qt.AlignmentFlag.AlignLeft)
            return lbl

        # Timeline usage (top of info card — distinct from character match)
        meta_grid.addWidget(_row_key("时间线使用"), 0, 0)
        self.timeline_usage_lbl = QtWidgets.QLabel("—", info_card)
        self.timeline_usage_lbl.setWordWrap(True)
        self.timeline_usage_lbl.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        meta_grid.addWidget(self.timeline_usage_lbl, 0, 1)

        # Similarity (NOT probability) + faces + character
        sim_key_box = QtWidgets.QHBoxLayout()
        sim_key_box.setContentsMargins(0, 0, 0, 0)
        sim_key_box.setSpacing(4)
        sim_key_box.addWidget(_row_key("参考图相似度"))
        sim_key_box.addWidget(
            self._make_hint("画面人脸与参考图的向量余弦相似度，仅用于辅助复核，不代表角色概率。", info_card)
        )
        sim_key_box.addStretch(1)
        meta_grid.addLayout(sim_key_box, 1, 0)

        self.similarity_lbl = QtWidgets.QLabel("—", info_card)
        self.similarity_lbl.setWordWrap(True)
        self.similarity_lbl.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        meta_grid.addWidget(self.similarity_lbl, 1, 1)

        # Source (two-line readable filename + full directory, no ellipsis clipping)
        meta_grid.addWidget(_row_key("素材来源"), 2, 0)
        src_box = QtWidgets.QVBoxLayout()
        src_box.setContentsMargins(0, 0, 0, 0)
        src_box.setSpacing(1)
        self.source_name_lbl = QtWidgets.QLabel("—", info_card)
        self.source_name_lbl.setStyleSheet("font-weight: 600;")
        self.source_name_lbl.setWordWrap(True)
        self.source_name_lbl.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        self.source_dir_lbl = QtWidgets.QLabel("", info_card)
        self.source_dir_lbl.setProperty("role", "muted")
        self.source_dir_lbl.setWordWrap(True)
        self.source_dir_lbl.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        self.source_dir_lbl.setVisible(False)
        src_box.addWidget(self.source_name_lbl)
        src_box.addWidget(self.source_dir_lbl)
        meta_grid.addLayout(src_box, 2, 1)

        # Time & frame span
        meta_grid.addWidget(_row_key("时间范围"), 3, 0)
        self.time_lbl = QtWidgets.QLabel("—", info_card)
        self.time_lbl.setProperty("role", "mono")
        self.time_lbl.setWordWrap(True)
        self.time_lbl.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        meta_grid.addWidget(self.time_lbl, 3, 1)

        # Note (display & optional edit)
        meta_grid.addWidget(_row_key("备注"), 4, 0)
        self.note_edit = QtWidgets.QLineEdit(info_card)
        self.note_edit.setPlaceholderText("无备注（可选填写复核备注）")
        self.note_edit.setMinimumWidth(0)
        self.note_edit.textEdited.connect(self._on_note_edited)
        self.note_edit.editingFinished.connect(self._commit_note_edit)
        meta_grid.addWidget(self.note_edit, 4, 1)

        info_card.body.addLayout(meta_grid)

        d_outer.addStretch(1)
        splitter.addWidget(detail_scroll)
        splitter.setStretchFactor(0, 42)
        splitter.setStretchFactor(1, 58)
        splitter.setSizes([500, 700])

        # Footer
        footer = QtWidgets.QHBoxLayout()
        footer.setSpacing(8)
        self.footer_info_lbl = QtWidgets.QLabel("", self)
        self.footer_info_lbl.setProperty("role", "muted")
        self.footer_info_lbl.setWordWrap(True)
        footer.addWidget(self.footer_info_lbl, 1)

        self.btn_cancel = PillButton("取消", variant="ghost", parent=self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_confirm = PillButton("确认复核", variant="primary", parent=self)
        self.btn_confirm.clicked.connect(self.accept)
        footer.addWidget(self.btn_cancel, 0)
        footer.addWidget(self.btn_confirm, 0)
        root.addLayout(footer)

    # ------------------------------------------------------------------ Theming & Lifecycle
    def _apply_theme_styles(self) -> None:
        t = THEME.tokens
        app = QtWidgets.QApplication.instance()
        if app is not None and not app.styleSheet().strip():
            self._owns_local_qss = True
        if self._owns_local_qss:
            self.setStyleSheet(build_stylesheet(t))
        self.shot_list.setStyleSheet(
            f"QListView {{ background: transparent; border: none; outline: none; padding: 0px; }}"
        )
        for badge in self._themed_badges:
            badge.restyle()
        for hint in self._themed_hints:
            hint.restyle()
        self._style_preview_status()
        self._style_timeline_usage(self._current_record())
        self._rebuild_tag_chips(self._current_record())
        self.shot_list.viewport().update()
        self.preview_canvas.update()
        self.update()

    def _on_theme_changed(self, _tokens: Any) -> None:
        apply_windows_backdrop(self, dark=THEME.tokens.is_dark)
        self._apply_theme_styles()

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        apply_windows_backdrop(self, dark=THEME.tokens.is_dark)

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        t = THEME.tokens
        p = QtGui.QPainter(self)
        grad = QtGui.QLinearGradient(0, 0, self.width(), self.height())
        grad.setColorAt(0.0, qcolor(t.bg_canvas_top))
        grad.setColorAt(1.0, qcolor(t.bg_canvas_bottom))
        p.fillRect(self.rect(), grad)
        glow = QtGui.QRadialGradient(self.width() * 0.86, self.height() * 0.10, max(240, self.width() * 0.42))
        glow.setColorAt(0.0, QtGui.QColor(37, 116, 234, 22 if not t.is_dark else 34))
        glow.setColorAt(1.0, QtGui.QColor(37, 116, 234, 0))
        p.fillRect(self.rect(), glow)
        p.end()

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        focus = QtWidgets.QApplication.focusWidget()
        in_text_input = isinstance(focus, (QtWidgets.QLineEdit, QtWidgets.QPlainTextEdit, QtWidgets.QTextEdit))
        if not in_text_input and event.modifiers() == QtCore.Qt.KeyboardModifier.NoModifier:
            key = event.key()
            if key == QtCore.Qt.Key.Key_1:
                self.mark_current_target(True)
                return
            if key == QtCore.Qt.Key.Key_2:
                self.mark_current_target(False)
                return
            if key == QtCore.Qt.Key.Key_3:
                self.mark_current_skip()
                return
            if key == QtCore.Qt.Key.Key_0:
                self.restore_current_auto()
                return
            if key == QtCore.Qt.Key.Key_H:
                self.request_hd_frame("mid")
                return
        super().keyPressEvent(event)

    def accept(self) -> None:
        self._commit_tags_edit()
        self._commit_note_edit()
        self.overrides = self.collect_overrides()
        rec = self._current_record()
        self.selected_shot = rec.shot_id if rec is not None else ""
        super().accept()

    def reject(self) -> None:
        self.overrides = {}
        super().reject()

    def done(self, result: int) -> None:
        self._dialog_closed = True
        self._hd_req_id += 1
        try:
            self._frame_decoder.frame_ready.disconnect(self._on_hd_frame_ready)
        except (RuntimeError, TypeError):
            pass
        self._frame_decoder.shutdown()
        if self._theme_connected:
            try:
                THEME.changed.disconnect(self._on_theme_changed)
            except (RuntimeError, TypeError):
                pass
            self._theme_connected = False
        super().done(result)

    # ------------------------------------------------------------------ Public API & Filtering
    def collect_overrides(self) -> dict[str, dict[str, Any] | None]:
        """Return a fresh dict containing only user-modified shots (None for restored-auto shots)."""
        result: dict[str, dict[str, Any] | None] = {}
        for rec in self._records:
            if rec.is_dirty:
                result[rec.shot_id] = rec.build_override()
        return result

    def visible_shots(self) -> list[str]:
        return [self._model.record_at(i).shot_id for i in range(self._model.rowCount())]

    def set_search_text(self, text: str) -> None:
        self.search_edit.setText(text)

    def set_filter(self, mode: str) -> None:
        if mode not in self.filter_buttons:
            mode = "all"
        self._filter_mode = mode
        for key, btn in self.filter_buttons.items():
            btn.set_variant("primary" if key == mode else "default")
        self._refresh_filter(preserve_shot=self.selected_shot or None)

    def reset_filters(self) -> None:
        self._filter_mode = "all"
        for key, btn in self.filter_buttons.items():
            btn.set_variant("primary" if key == "all" else "default")
        with QtCore.QSignalBlocker(self.search_edit):
            self.search_edit.clear()
        self._refresh_filter(preserve_shot=self.selected_shot or None)

    def select_shot(self, shot_id: str, ensure_visible: bool = False) -> bool:
        row = self._model.row_of(shot_id)
        if row < 0 and ensure_visible and shot_id in self._record_map:
            self.reset_filters()
            row = self._model.row_of(shot_id)
        if row < 0:
            return False
        idx = self._model.index(row, 0)
        self.shot_list.setCurrentIndex(idx)
        self.shot_list.scrollTo(idx, QtWidgets.QAbstractItemView.ScrollHint.PositionAtCenter)
        return True

    def _on_search_changed(self, _text: str) -> None:
        self._refresh_filter(preserve_shot=self.selected_shot or None)

    def _refresh_filter(self, preserve_shot: str | None = None) -> None:
        cur_rec = self._current_record()
        if cur_rec is not None:
            self._commit_inputs_to(cur_rec)
        q = self.search_edit.text().strip().lower()
        tokens = [tok for tok in q.split() if tok]
        filtered = [rec for rec in self._records if rec.matches_filter(self._filter_mode) and rec.matches_search(tokens)]
        self._model.set_records(filtered)

        has_active_filter = bool(tokens) or self._filter_mode != "all"
        self.btn_reset_filter.setVisible(has_active_filter)

        if not filtered:
            self._list_stack.setCurrentIndex(1)
            if not self._records:
                self.empty_title_lbl.setText("暂无可复核镜头")
                self.empty_sub_lbl.setText("当前工程未包含镜头库或镜头列表为空。")
                self.empty_reset_btn.setVisible(False)
            else:
                self.empty_title_lbl.setText("没有符合条件的镜头")
                self.empty_sub_lbl.setText("可以调整搜索关键词或切回「全部」查看所有镜头。")
                self.empty_reset_btn.setVisible(True)
            self._reset_hd_preview(cancel_inflight=True)
            self.selected_shot = ""
            self._render_detail(None)
        else:
            self._list_stack.setCurrentIndex(0)
            target_row = self._model.row_of(preserve_shot) if preserve_shot else 0
            if target_row < 0:
                target_row = 0
            idx = self._model.index(target_row, 0)
            self.shot_list.setCurrentIndex(idx)
            rec = self._model.record_at(target_row)
            self._apply_selection(rec)

        self._update_counts()

    def _update_counts(self) -> None:
        total = len(self._records)
        on_timeline = sum(1 for r in self._records if r.is_on_timeline)
        matched = sum(1 for r in self._records if r.is_matched)
        review = sum(1 for r in self._records if r.is_review)
        no_face = sum(1 for r in self._records if r.is_no_face)
        skipped = sum(1 for r in self._records if r.is_skipped)
        modified = sum(1 for r in self._records if r.is_dirty)

        counts = {
            "all": total,
            "on_timeline": on_timeline,
            "matched": matched,
            "review": review,
            "no_face": no_face,
            "skipped": skipped,
            "modified": modified,
        }
        for key, label in FILTER_SPECS:
            self.filter_buttons[key].setText(f"{label} {counts[key]}")
        self._filter_chips_layout.invalidate()
        self._filter_chips_host.updateGeometry()

        self.summary_badge.set_tone(
            "info" if total else "muted",
            f"共 {total} · 时间线 {on_timeline} · 匹配 {matched} · 待复核 {review}",
        )
        if modified:
            self.dirty_badge.set_tone("warn", f"已改动 {modified} 项")
        else:
            self.dirty_badge.set_tone("muted", "未改动")

        shown = self._model.rowCount()
        self.list_count_lbl.setText(f"显示 {shown} / {total} 个镜头")
        self._update_footer(modified)

    def _update_footer(self, modified: int) -> None:
        sel_txt = f"当前选中：{self.selected_shot}" if self.selected_shot else "未选中镜头"
        mod_txt = f"已改动 {modified} 项" if modified else "尚无改动"
        self.footer_info_lbl.setText(f"{sel_txt} · {mod_txt}")

    # ------------------------------------------------------------------ Selection & Detail Rendering
    def _current_record(self) -> _ShotRecord | None:
        idx = self.shot_list.currentIndex()
        if not idx.isValid():
            return None
        return self._model.record_at(idx.row())

    def _on_current_changed(self, current: QtCore.QModelIndex, previous: QtCore.QModelIndex) -> None:
        if previous.isValid():
            prev_rec = self._model.record_at(previous.row())
            if prev_rec is not None:
                self._commit_inputs_to(prev_rec)
        rec = self._model.record_at(current.row()) if current.isValid() else None
        self._apply_selection(rec)

    def _apply_selection(self, rec: _ShotRecord | None) -> None:
        new_id = rec.shot_id if rec is not None else ""
        changed = new_id != self.selected_shot
        self.selected_shot = new_id
        if changed or rec is None:
            self._reset_hd_preview(cancel_inflight=True)
        self._render_detail(rec)
        modified = sum(1 for r in self._records if r.is_dirty)
        self._update_footer(modified)
        if changed:
            self.shot_selected.emit(new_id)

    # ------------------------------------------------------------------ On-Demand HD Frame Decoding
    def _reset_hd_preview(self, cancel_inflight: bool = True) -> None:
        self._hd_req_id += 1
        if cancel_inflight:
            self._frame_decoder.cancel_inflight()
        self._preview_mode = "thumb"
        self._preview_position = "mid"
        self._preview_hd_pixmap = None
        self._preview_hd_frame = None
        self._preview_hd_size = None
        self._preview_error = ""

    def request_hd_frame(self, position: str = "mid") -> bool:
        """Decode and display a ~800px frame for the selected shot on demand (``first`` / ``mid`` / ``last``)."""
        if self._dialog_closed:
            return False
        rec = self._current_record()
        if rec is None:
            return False
        pos = position if position in _FRAME_POS_LABEL else "mid"
        self._preview_position = pos

        frame_idx = rec.frame_for_position(pos)
        if frame_idx is None:
            self._hd_req_id += 1
            self._frame_decoder.cancel_inflight()
            self._preview_mode = "error"
            self._preview_hd_pixmap = None
            self._preview_hd_frame = None
            self._preview_hd_size = None
            self._preview_error = "镜头帧范围无效（缺少有效 start/end），已保留缩略图复核"
            self._render_preview_section(rec)
            return False

        if not rec.video_path:
            self._hd_req_id += 1
            self._frame_decoder.cancel_inflight()
            self._preview_mode = "error"
            self._preview_hd_pixmap = None
            self._preview_hd_frame = None
            self._preview_hd_size = None
            self._preview_error = "未关联源视频路径，已保留缩略图复核"
            self._render_preview_section(rec)
            return False

        self._hd_req_id += 1
        req_id = self._hd_req_id

        cached = self._frame_decoder.request(
            req_id=req_id,
            shot_id=rec.shot_id,
            position=pos,
            frame_index=frame_idx,
            video_path=rec.video_path,
            fps=rec.fps,
        )
        if cached is not None and not cached.isNull():
            self._preview_mode = "hd"
            self._preview_hd_pixmap = QtGui.QPixmap.fromImage(cached)
            self._preview_hd_frame = frame_idx
            self._preview_hd_size = (cached.width(), cached.height())
            self._preview_error = ""
            self._render_preview_section(rec)
            return True

        self._preview_mode = "loading"
        self._preview_hd_frame = frame_idx
        self._preview_error = ""
        self._render_preview_section(rec)
        return True

    def _on_hd_frame_ready(
        self,
        req_id: int,
        shot_id: str,
        position: str,
        frame_index: int,
        qimage: Any,
        error_msg: str,
    ) -> None:
        if self._dialog_closed:
            return
        # Strictly discard stale results after rapid shot or frame-position switches
        if req_id != self._hd_req_id or shot_id != self.selected_shot:
            return
        rec = self._current_record()
        if rec is None or rec.shot_id != shot_id:
            return

        if isinstance(qimage, QtGui.QImage) and not qimage.isNull():
            pm = QtGui.QPixmap.fromImage(qimage)
            if not pm.isNull():
                self._preview_mode = "hd"
                self._preview_position = position
                self._preview_hd_pixmap = pm
                self._preview_hd_frame = frame_index
                self._preview_hd_size = (qimage.width(), qimage.height())
                self._preview_error = ""
                self._render_preview_section(rec)
                return

        self._preview_mode = "error"
        self._preview_position = position
        self._preview_hd_pixmap = None
        self._preview_hd_frame = frame_index
        self._preview_hd_size = None
        self._preview_error = error_msg or "高清取帧失败，已保留缩略图复核"
        self._render_preview_section(rec)

    def _style_preview_status(self) -> None:
        t = THEME.tokens
        color_map = {
            "thumb": t.ink_muted,
            "loading": t.accent,
            "hd": t.ok,
            "error": t.err,
        }
        fg = color_map.get(self._preview_mode, t.ink_muted)
        self.preview_status_lbl.setStyleSheet(f"font-size: 8.5pt; color: {fg};")

    def _style_timeline_usage(self, rec: _ShotRecord | None) -> None:
        t = THEME.tokens
        if rec is not None and rec.is_on_timeline:
            self.timeline_usage_lbl.setStyleSheet(f"font-weight: 600; color: {t.soft_fg};")
        else:
            self.timeline_usage_lbl.setStyleSheet(f"color: {t.ink_muted};")

    def _render_preview_section(self, rec: _ShotRecord | None) -> None:
        has_rec = rec is not None
        self.btn_hd_frame.setEnabled(has_rec)
        for pbtn in self.frame_pos_buttons.values():
            pbtn.setEnabled(has_rec)

        if rec is None:
            self.preview_canvas.set_preview(
                None,
                placeholder="暂无可预览镜头" if not self._records else "请选择左侧镜头",
                subtext="空工程或当前筛选无匹配结果" if not self._records else "",
            )
            self.preview_status_lbl.setText("")
            self.btn_hd_frame.set_variant("soft")
            for pbtn in self.frame_pos_buttons.values():
                pbtn.set_variant("ghost")
            self._style_preview_status()
            return

        thumb_pm = self._thumbs.get_pixmap(rec.video_path, rec.shot_id)
        show_hd = self._preview_mode == "hd" and self._preview_hd_pixmap is not None and not self._preview_hd_pixmap.isNull()
        active_pm = self._preview_hd_pixmap if show_hd else thumb_pm
        self.preview_canvas.set_preview(
            active_pm,
            placeholder=f"镜头 {rec.shot_id} · 无缩略图",
            subtext="未找到同目录拼图缓存，可尝试「查看清晰帧」解码源帧",
            dimmed=rec.is_skipped,
        )

        pos_label = _FRAME_POS_LABEL.get(self._preview_position, "中间")
        if show_hd and self._preview_hd_size is not None and self._preview_hd_frame is not None:
            w, h = self._preview_hd_size
            self.preview_status_lbl.setText(f"当前显示：清晰帧 · {pos_label}（F{self._preview_hd_frame} · {w}×{h}）")
        elif self._preview_mode == "loading" and self._preview_hd_frame is not None:
            self.preview_status_lbl.setText(f"正在从源视频解码清晰帧（{pos_label} · F{self._preview_hd_frame}）…")
        elif self._preview_mode == "error":
            self.preview_status_lbl.setText(f"高清取帧提示：{self._preview_error}")
        elif thumb_pm is not None:
            self.preview_status_lbl.setText("缩略图（128×72）· 点「查看清晰帧」加载高清帧")
        else:
            self.preview_status_lbl.setText("无缩略图 · 点「查看清晰帧」解码")

        self.btn_hd_frame.set_variant("primary" if show_hd else "soft")
        for key, pbtn in self.frame_pos_buttons.items():
            is_active = self._preview_mode in ("hd", "loading") and key == self._preview_position
            pbtn.set_variant("soft" if is_active else "ghost")
        self._style_preview_status()

    def _render_detail(self, rec: _ShotRecord | None) -> None:
        self._syncing_detail = True
        try:
            enabled = rec is not None
            for w in (
                self.btn_target,
                self.btn_non_target,
                self.btn_skip,
                self.btn_restore_auto,
                self.btn_preset_tags,
                self.tags_edit,
                self.note_edit,
            ):
                w.setEnabled(enabled)

            if rec is None:
                self.detail_status_badge.set_tone("muted", "未选中")
                self._render_preview_section(None)
                self.detail_shot_lbl.setText("—")
                self.detail_dirty_lbl.setText("")
                self.source_name_lbl.setText("—")
                self.source_name_lbl.setToolTip("")
                self.source_dir_lbl.setText("")
                self.source_dir_lbl.setVisible(False)
                self.time_lbl.setText("—")
                self.timeline_usage_lbl.setText("—")
                self._style_timeline_usage(None)
                self.similarity_lbl.setText("—")
                self.note_edit.setText("")
                self.tags_edit.setText("")
                self._rebuild_tag_chips(None)
                for b in (self.btn_target, self.btn_non_target, self.btn_skip):
                    b.set_variant("default")
                self.btn_restore_auto.set_variant("ghost")
                return

            status_text, tone = rec.status_summary()
            self.detail_status_badge.set_tone(tone, status_text)

            self._render_preview_section(rec)

            self.detail_shot_lbl.setText(f"镜头 {rec.shot_id}")
            if rec.mode == "restore_auto":
                self.detail_dirty_lbl.setText("待恢复自动（确认后以 null 输出）")
            elif rec.is_dirty:
                self.detail_dirty_lbl.setText("本次已改动")
            elif rec.was_manual:
                self.detail_dirty_lbl.setText("已含历史人工复核")
            else:
                self.detail_dirty_lbl.setText("自动结果" if rec.has_vision else "未运行视觉模型")

            # Source display
            self.source_name_lbl.setText(rec.source_name)
            self.source_name_lbl.setToolTip(rec.source_full_path or rec.source_name)
            if rec.source_dir:
                self.source_dir_lbl.setText(rec.source_dir)
                self.source_dir_lbl.setToolTip(rec.source_full_path)
                self.source_dir_lbl.setVisible(True)
            else:
                self.source_dir_lbl.setText("")
                self.source_dir_lbl.setVisible(False)

            # Time
            self.time_lbl.setText(rec.time_summary_detail())

            # Timeline usage (distinct from character match)
            self.timeline_usage_lbl.setText(rec.timeline_summary_detail())
            self._style_timeline_usage(rec)

            # Similarity (explicitly NOT probability) + faces + character
            sim_parts: list[str] = []
            if rec.similarity is not None:
                sim_val = f"{rec.similarity:.3f}"
                extra_ref: list[str] = []
                if rec.threshold is not None:
                    extra_ref.append(f"阈值 {rec.threshold:.2f}")
                if rec.other_similarity is not None and rec.other_similarity > 0:
                    extra_ref.append(f"排除参考 {rec.other_similarity:.3f}")
                if extra_ref:
                    sim_val += f"（{' · '.join(extra_ref)}）"
                sim_parts.append(sim_val)
            else:
                sim_parts.append("未计算")
            if rec.faces is not None:
                sim_parts.append("0 张人脸（无人脸）" if rec.faces == 0 else f"{rec.faces} 张人脸")
            else:
                sim_parts.append("未检测人脸")
            if rec.character:
                sim_parts.append(f"参考角色：{rec.character}")
            self.similarity_lbl.setText(" · ".join(sim_parts))

            # Note & tags
            if self.note_edit.text() != rec.note:
                self.note_edit.setText(rec.note)
            joined_tags = ", ".join(rec.tags)
            if self.tags_edit.text() != joined_tags:
                self.tags_edit.setText(joined_tags)
            self._rebuild_tag_chips(rec)

            # Button active visual states
            self.btn_target.setText("标为主角")
            self.btn_target.setToolTip(f"标为目标角色「{rec.character}」" if rec.character else "标为主角镜头")
            if rec.is_skipped:
                self.btn_target.set_variant("default")
                self.btn_non_target.set_variant("default")
                self.btn_skip.set_variant("danger")
                self.btn_restore_auto.set_variant("ghost")
            elif rec.mode == "restore_auto":
                self.btn_target.set_variant("default")
                self.btn_non_target.set_variant("default")
                self.btn_skip.set_variant("default")
                self.btn_restore_auto.set_variant("soft")
            elif rec.target is True:
                self.btn_target.set_variant("primary")
                self.btn_non_target.set_variant("default")
                self.btn_skip.set_variant("default")
                self.btn_restore_auto.set_variant("ghost")
            elif rec.target is False and rec.effective_manual:
                self.btn_target.set_variant("default")
                self.btn_non_target.set_variant("soft")
                self.btn_skip.set_variant("default")
                self.btn_restore_auto.set_variant("ghost")
            else:
                self.btn_target.set_variant("default")
                self.btn_non_target.set_variant("default")
                self.btn_skip.set_variant("default")
                self.btn_restore_auto.set_variant("ghost")

            self.btn_restore_auto.setEnabled(rec.can_restore_auto)
            if rec.mode == "restore_auto":
                self.btn_restore_auto.setToolTip("已标记为恢复自动")
            elif rec.was_manual:
                self.btn_restore_auto.setToolTip("清除人工复核标记，恢复自动识别结果")
            elif rec.is_dirty:
                self.btn_restore_auto.setToolTip("撤销本次改动，恢复自动结果")
            else:
                self.btn_restore_auto.setToolTip("当前已是自动结果")
        finally:
            self._syncing_detail = False

    def _rebuild_tag_chips(self, rec: _ShotRecord | None) -> None:
        while self._tag_chips_layout.count():
            item = self._tag_chips_layout.takeAt(0)
            if item is not None:
                w = item.widget()
                if w is not None:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
        self._tag_chip_widgets.clear()

        if rec is None or not rec.tags:
            empty_lbl = QtWidgets.QLabel("暂无标签", self._tag_chips_host)
            empty_lbl.setProperty("role", "muted")
            self._tag_chips_layout.addWidget(empty_lbl)
            self._tag_chip_widgets.append(empty_lbl)
            self._tag_chips_layout.invalidate()
            self._tag_chips_host.updateGeometry()
            return

        t = THEME.tokens
        chip_css = (
            f"QPushButton {{ background-color: {t.soft_bg}; color: {t.soft_fg}; "
            f"border: 1px solid {t.border_subtle}; border-radius: 11px; "
            f"padding: 2px 10px; min-height: 20px; font-size: 8.5pt; font-weight: 500; }}"
            f"QPushButton:hover {{ background-color: {t.err_bg}; color: {t.err}; border-color: {t.err}; }}"
        )
        for tag in rec.tags:
            chip = QtWidgets.QPushButton(f"{tag} ×", self._tag_chips_host)
            chip.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
            chip.setToolTip(f"点击移除标签「{tag}」")
            chip.setStyleSheet(chip_css)
            chip.clicked.connect(lambda _checked=False, tg=tag: self._remove_tag(tg))
            self._tag_chips_layout.addWidget(chip)
            self._tag_chip_widgets.append(chip)
        self._tag_chips_layout.invalidate()
        self._tag_chips_host.updateGeometry()

    # ------------------------------------------------------------------ Editing Actions
    def _after_record_mutated(self, rec: _ShotRecord) -> None:
        row = self._model.row_of(rec.shot_id)
        if row >= 0:
            self._model.notify_row_changed(row)
        self._render_detail(rec)
        self._update_counts()

    def mark_current_target(self, is_target: bool) -> None:
        rec = self._current_record()
        if rec is None:
            return
        self._commit_inputs_to(rec)
        rec.mark_target(is_target)
        self._after_record_mutated(rec)

    def mark_current_skip(self) -> None:
        rec = self._current_record()
        if rec is None:
            return
        self._commit_inputs_to(rec)
        rec.mark_skip()
        self._after_record_mutated(rec)

    def restore_current_auto(self) -> None:
        rec = self._current_record()
        if rec is None or not rec.can_restore_auto:
            return
        rec.restore_auto()
        self._after_record_mutated(rec)

    def set_current_tags(self, tags: list[str] | str) -> None:
        rec = self._current_record()
        if rec is None:
            return
        rec.set_tags(tags)
        self._after_record_mutated(rec)

    def _on_tags_edited(self, text: str) -> None:
        if self._syncing_detail:
            return
        rec = self._current_record()
        if rec is None:
            return
        rec.set_tags(text)
        row = self._model.row_of(rec.shot_id)
        if row >= 0:
            self._model.notify_row_changed(row)
        self._rebuild_tag_chips(rec)
        self._update_counts()
        self.btn_restore_auto.setEnabled(rec.can_restore_auto)

    def _commit_tags_edit(self) -> None:
        if self._syncing_detail:
            return
        rec = self._current_record()
        if rec is None:
            return
        rec.set_tags(self.tags_edit.text())
        self._after_record_mutated(rec)

    def _on_note_edited(self, text: str) -> None:
        if self._syncing_detail:
            return
        rec = self._current_record()
        if rec is None:
            return
        rec.set_note(text)
        row = self._model.row_of(rec.shot_id)
        if row >= 0:
            self._model.notify_row_changed(row)
        self._update_counts()
        self.btn_restore_auto.setEnabled(rec.can_restore_auto)

    def _commit_note_edit(self) -> None:
        if self._syncing_detail:
            return
        rec = self._current_record()
        if rec is None:
            return
        rec.set_note(self.note_edit.text())
        self._after_record_mutated(rec)

    def _commit_inputs_to(self, rec: _ShotRecord) -> None:
        if self._syncing_detail:
            return
        parsed_tags = _normalize_tags(self.tags_edit.text())
        if parsed_tags != rec.tags:
            rec.set_tags(parsed_tags)
        note_text = self.note_edit.text().strip()
        if note_text != rec.note:
            rec.set_note(note_text)

    def _remove_tag(self, tag: str) -> None:
        rec = self._current_record()
        if rec is None:
            return
        updated = [t for t in rec.tags if t != tag]
        rec.set_tags(updated)
        self._after_record_mutated(rec)

    def _toggle_preset_tag(self, tag: str) -> None:
        rec = self._current_record()
        if rec is None:
            return
        if tag in rec.tags:
            updated = [t for t in rec.tags if t != tag]
        else:
            updated = [*rec.tags, tag]
        rec.set_tags(updated)
        self._after_record_mutated(rec)

    def _open_preset_tags_menu(self) -> None:
        rec = self._current_record()
        if rec is None:
            return
        menu = FrostedMenu(self)
        menu.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose, True)
        menu.add_header("常用标签")
        current_set = set(rec.tags)
        for tag in PRESET_TAGS:
            prefix = "✓ " if tag in current_set else "   "
            menu.add_action(f"{prefix}{tag}", lambda tg=tag: self._toggle_preset_tag(tg))
        menu.popup_under(self.btn_preset_tags)
