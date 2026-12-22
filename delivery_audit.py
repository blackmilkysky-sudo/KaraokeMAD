"""Read-only post-delivery consistency audit for On / Off / Backing Vocal versions.

Verifies delivered song video files against one another and against their own
master audio tracks using the bundled FFmpeg binary (never requiring system
``ffprobe``) and ``audio_drift`` multi-window sync diagnostics:

- Checks stream presence, dimensions, exact rational frame rate (preserving
  ``24000/1001`` etc.), full decoded frame count (detecting decode errors),
  packet/frame end times, and compressed video stream SHA-256 (independent of
  container remuxing or audio tracks).
- Compares each version's audio stream against its own master track via
  multi-window drift analysis; flags low-energy, low-confidence, or missing-tool
  cases as ``review`` rather than assuming zero offset, and only fails on
  > 1 output frame offset when supported by reliable windows.
- Streams all FFmpeg output in memory without writing to the delivery folder,
  supports prompt cancellation, and always reaps child subprocesses on exit.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from fractions import Fraction
import hashlib
import math
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
from typing import Any

import delivery

try:
    import audio_drift as _audio_drift
except Exception:
    _audio_drift = None

try:
    import numpy as _np
except Exception:
    _np = None

SCHEMA_VERSION = 1
VERSIONS: dict[str, str] = dict(delivery.VERSIONS)
_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_AUDIT_NOTE = (
    "本报告仅执行只读流解析、全帧解码校验、压缩视频流哈希、多窗口波形比对、声道与片尾声音检查，"
    "不代表已完成人工实听或画面观感验收。"
)

_CANONICAL_FPS: tuple[Fraction, ...] = (
    Fraction(24000, 1001),
    Fraction(24, 1),
    Fraction(25, 1),
    Fraction(30000, 1001),
    Fraction(30, 1),
    Fraction(48000, 1001),
    Fraction(48, 1),
    Fraction(50, 1),
    Fraction(60000, 1001),
    Fraction(60, 1),
    Fraction(120000, 1001),
    Fraction(120, 1),
)

_TB_RE = re.compile(r"^#tb\s+(\d+):\s*(\d+)/(\d+)\s*$")
_MEDIA_TYPE_RE = re.compile(r"^#media_type\s+(\d+):\s*(\w+)\s*$")
_CODEC_ID_RE = re.compile(r"^#codec_id\s+(\d+):\s*([^\s]+)\s*$")
_DIM_RE = re.compile(r"^#dimensions\s+(\d+):\s*(\d+)x(\d+)\s*$")
_STREAM_VIDEO_RE = re.compile(r"Stream\s+#0:\d+.*:\s*Video:\s*(.+)$")
_STREAM_AUDIO_RE = re.compile(r"Stream\s+#0:\d+.*:\s*Audio:\s*(.+)$")
_BANNER_DIM_RE = re.compile(r",\s*(\d{2,5})x(\d{2,5})(?:\s*\[|,|\s*$)")
_BANNER_FPS_RE = re.compile(r",\s*(\d+(?:\.\d+)?)\s+fps\b")
_BANNER_TBR_RE = re.compile(r",\s*(\d+(?:\.\d+)?)\s+tbr\b")
_BANNER_SR_RE = re.compile(r",\s*(\d+)\s+Hz\b")
_BANNER_CH_RE = re.compile(r",\s*\d+\s+Hz,\s*([^,]+)")
_STREAMHASH_RE = re.compile(r"^(\d+),([a-zA-Z]+),SHA256=([0-9a-fA-F]{64})\s*$")


def _resolve_ffmpeg() -> str | None:
    import workflow_state as ws

    return ws.resolve_ffmpeg(required=False) or None


def _terminate_and_wait(proc: subprocess.Popen[bytes]) -> None:
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5.0)
    except Exception:
        pass


def _close_pipes(proc: subprocess.Popen[bytes]) -> None:
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except (OSError, ValueError):
                pass


def _reap_process(proc: subprocess.Popen[bytes]) -> None:
    _terminate_and_wait(proc)
    _close_pipes(proc)


def _check_cancelled(cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise InterruptedError("已取消交付核对")


def _run_ffmpeg_lines(
    ffmpeg_exe: str,
    args: list[str],
    *,
    cancelled: Callable[[], bool],
    on_stdout_line: Callable[[str], None] | None = None,
    on_stderr_line: Callable[[str], None] | None = None,
) -> tuple[int, list[str]]:
    """Stream FFmpeg stdout/stderr line-by-line with prompt cancellation and cleanup."""
    _check_cancelled(cancelled)
    cmd = [ffmpeg_exe, "-nostdin", "-hide_banner", *args]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_FLAGS,
    )
    events: queue.Queue[tuple[str, str | None]] = queue.Queue(maxsize=512)
    stop_evt = threading.Event()
    stderr_lines: list[str] = []

    def _pump(stream: Any, tag: str) -> None:
        try:
            while not stop_evt.is_set():
                raw = stream.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                while not stop_evt.is_set():
                    try:
                        events.put((tag, text), timeout=0.05)
                        break
                    except queue.Full:
                        continue
        except Exception:
            pass
        finally:
            # Never lose EOF when a slow consumer temporarily fills the queue.
            while not stop_evt.is_set():
                try:
                    events.put((tag, None), timeout=0.05)
                    break
                except queue.Full:
                    continue

    t_out: threading.Thread | None = None
    t_err: threading.Thread | None = None
    done_streams = 0
    try:
        t_out = threading.Thread(target=_pump, args=(proc.stdout, "out"), daemon=True)
        t_err = threading.Thread(target=_pump, args=(proc.stderr, "err"), daemon=True)
        t_out.start()
        t_err.start()

        while done_streams < 2:
            _check_cancelled(cancelled)
            try:
                tag, line = events.get(timeout=0.05)
            except queue.Empty:
                continue
            if line is None:
                done_streams += 1
                continue
            if tag == "out":
                if on_stdout_line is not None:
                    on_stdout_line(line)
            else:
                if len(stderr_lines) < 400:
                    stderr_lines.append(line)
                if on_stderr_line is not None:
                    on_stderr_line(line)

        while proc.poll() is None:
            _check_cancelled(cancelled)
            try:
                proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                continue
        return int(proc.returncode or 0), stderr_lines
    finally:
        stop_evt.set()
        _terminate_and_wait(proc)
        if t_out is not None:
            t_out.join(timeout=1.0)
        if t_err is not None:
            t_err.join(timeout=1.0)
        _close_pipes(proc)


def _run_ffmpeg_bytes(
    ffmpeg_exe: str,
    args: list[str],
    *,
    cancelled: Callable[[], bool],
) -> tuple[int, bytes, list[str]]:
    """Stream FFmpeg binary stdout (e.g. mono f32le PCM) with prompt cancellation."""
    _check_cancelled(cancelled)
    cmd = [ffmpeg_exe, "-nostdin", "-hide_banner", *args]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_FLAGS,
    )
    chunks: queue.Queue[bytes | None] = queue.Queue(maxsize=128)
    stderr_lines: list[str] = []
    stop_evt = threading.Event()

    def _pump_stdout() -> None:
        try:
            while not stop_evt.is_set():
                block = proc.stdout.read(65536) if proc.stdout is not None else b""
                if not block:
                    break
                while not stop_evt.is_set():
                    try:
                        chunks.put(block, timeout=0.05)
                        break
                    except queue.Full:
                        continue
        except Exception:
            pass
        finally:
            while not stop_evt.is_set():
                try:
                    chunks.put(None, timeout=0.05)
                    break
                except queue.Full:
                    continue

    def _pump_stderr() -> None:
        try:
            while not stop_evt.is_set() and proc.stderr is not None:
                raw = proc.stderr.readline()
                if not raw:
                    break
                if len(stderr_lines) < 200:
                    stderr_lines.append(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        except Exception:
            pass

    t_out: threading.Thread | None = None
    t_err: threading.Thread | None = None
    buf = bytearray()
    try:
        t_out = threading.Thread(target=_pump_stdout, daemon=True)
        t_err = threading.Thread(target=_pump_stderr, daemon=True)
        t_out.start()
        t_err.start()

        while True:
            _check_cancelled(cancelled)
            try:
                item = chunks.get(timeout=0.05)
            except queue.Empty:
                continue
            if item is None:
                break
            buf.extend(item)

        while proc.poll() is None:
            _check_cancelled(cancelled)
            try:
                proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                continue
        return int(proc.returncode or 0), bytes(buf), stderr_lines
    finally:
        stop_evt.set()
        _terminate_and_wait(proc)
        if t_out is not None:
            t_out.join(timeout=1.0)
        if t_err is not None:
            t_err.join(timeout=1.0)
        _close_pipes(proc)


def _fps_matches_banner(candidate: Fraction, banner_fps: float | None) -> bool:
    if candidate <= 0:
        return False
    val = float(candidate)
    if not (1.0 <= val <= 1000.0):
        return False
    if banner_fps is None or banner_fps <= 0:
        return val <= 240.0
    # FFmpeg banner fps is rounded to 2 decimal places (<= 0.005), while NTSC
    # 1000/1001 vs integer rates differ by ~0.1% (e.g. 23.976 vs 24).
    tol = max(0.007, banner_fps * 0.0004)
    return abs(val - banner_fps) <= tol


def _resolve_rational_fps(
    *,
    probe_tb: Fraction | None,
    packet_tb: Fraction | None,
    packet_durations: Counter[int],
    banner_fps: float | None,
    decoded_frames: int,
    video_end_sec: float,
) -> Fraction | None:
    """Resolve exact rational FPS (e.g. 24000/1001, 60/1) without ffprobe."""
    if probe_tb is not None and probe_tb > 0:
        cand = Fraction(probe_tb.denominator, probe_tb.numerator)
        if _fps_matches_banner(cand, banner_fps):
            # Matroska's rounded nanosecond duration can produce a near-equivalent
            # FFmpeg time base (e.g. 317/19001). Normalize only sub-ppm differences.
            known = min(_CANONICAL_FPS, key=lambda k: abs(k - cand))
            if abs(cand - known) * 1_000_000 <= known:
                return known
            return cand

    if packet_tb is not None and packet_tb > 0 and packet_durations:
        positive = [(dur, cnt) for dur, cnt in packet_durations.items() if dur > 0]
        if positive:
            total_cnt = sum(cnt for _dur, cnt in positive)
            positive.sort(key=lambda item: (-item[1], item[0]))
            mode_dur, mode_cnt = positive[0]
            # Only trust mode packet duration for uniform CFR ticks (at most rare
            # boundary truncation); alternating quantized ticks (e.g. 41/42 ms in
            # MKV or 3753/3754 in 90 kHz TS) bias mode_dur away from true FPS.
            if mode_cnt * 20 >= total_cnt * 19:
                cand = Fraction(packet_tb.denominator, packet_tb.numerator * mode_dur)
                if _fps_matches_banner(cand, banner_fps):
                    return cand

    if banner_fps is not None and banner_fps > 0:
        best_known = min(_CANONICAL_FPS, key=lambda k: abs(float(k) - banner_fps))
        if abs(float(best_known) - banner_fps) <= max(0.007, banner_fps * 0.0004):
            return best_known
        nearest = round(banner_fps)
        if nearest > 0 and abs(nearest - banner_fps) <= 0.005:
            return Fraction(nearest, 1)
        return Fraction(banner_fps).limit_denominator(1001)

    if decoded_frames > 0 and video_end_sec > 0:
        est = decoded_frames / video_end_sec
        best_known = min(_CANONICAL_FPS, key=lambda k: abs(float(k) - est))
        if abs(float(best_known) - est) / float(best_known) <= 0.00045:
            return best_known
        return Fraction(est).limit_denominator(1001)

    return None


def _parse_signed_int(raw: str) -> int | None:
    if not raw:
        return None
    if raw[0] == "-":
        return int(raw) if len(raw) > 1 and raw[1:].isdigit() else None
    return int(raw) if raw.isdigit() else None


def _probe_av_start_offset_sec(
    ffmpeg_exe: str,
    path: Path,
    *,
    cancelled: Callable[[], bool],
) -> float | None:
    """Measure decoded first-audio-PTS minus first-video-PTS on the same container clock.

    Positive values mean decoded audio starts after video frame 0 (audio lags video).
    Negative values mean decoded audio starts before video frame 0 (audio leads video).
    """
    tbs: dict[int, Fraction] = {}
    kinds: dict[int, str] = {}
    first_pts: dict[int, Fraction] = {}

    def _on_out(line: str) -> None:
        if line.startswith("#"):
            m = _TB_RE.match(line)
            if m and int(m[3]) > 0:
                tbs[int(m[1])] = Fraction(int(m[2]), int(m[3]))
                return
            m = _MEDIA_TYPE_RE.match(line)
            if m:
                kinds[int(m[1])] = m[2].lower()
            return
        if not line[:1].isdigit():
            return
        parts = line.split(",", 4)
        if len(parts) < 3:
            return
        try:
            idx = int(parts[0].strip())
        except ValueError:
            return
        if idx in first_pts:
            return
        tb = tbs.get(idx)
        pts_int = _parse_signed_int(parts[2].strip())
        if tb is not None and pts_int is not None:
            first_pts[idx] = pts_int * tb

    rc, _err = _run_ffmpeg_lines(
        ffmpeg_exe,
        [
            "-v", "error",
            "-copyts",
            "-i", str(path),
            "-map", "0:v:0",
            "-map", "0:a:0",
            # A per-output frame limit can end the muxer before the later stream
            # emits its first frame. Trim independently without resetting PTS.
            "-vf", "trim=end_frame=1",
            "-af", "atrim=end_sample=32",
            "-enc_time_base:v", "demux",
            "-fps_mode", "passthrough",
            "-f", "framecrc",
            "-",
        ],
        cancelled=cancelled,
        on_stdout_line=_on_out,
    )
    if rc != 0:
        return None
    v_idx = next((idx for idx, kind in sorted(kinds.items()) if kind == "video"), None)
    a_idx = next((idx for idx, kind in sorted(kinds.items()) if kind == "audio"), None)
    if v_idx is None or a_idx is None:
        return None
    if v_idx not in first_pts or a_idx not in first_pts:
        return None
    val = float(first_pts[a_idx] - first_pts[v_idx])
    return val if math.isfinite(val) else None


def _inspect_media_streams(
    ffmpeg_exe: str,
    path: Path,
    *,
    cancelled: Callable[[], bool],
    progress: Callable[[str], None],
    label: str,
) -> dict[str, Any]:
    """Inspect packet streams, hashes, rational FPS, and full decoded video frames."""
    progress(f"正在解析 {label} 音视频流与尾帧时间…")
    time_bases: dict[int, Fraction] = {}
    media_types: dict[int, str] = {}
    codec_ids: dict[int, str] = {}
    dimensions: dict[int, tuple[int, int]] = {}
    packet_counts: dict[int, int] = {}
    min_pts: dict[int, Fraction] = {}
    max_pts: dict[int, Fraction] = {}
    max_end: dict[int, Fraction] = {}
    video_durations: Counter[int] = Counter()

    banner_video_codec = ""
    banner_width: int | None = None
    banner_height: int | None = None
    banner_fps: float | None = None
    banner_audio_codec = ""
    banner_sample_rate: int | None = None
    banner_channels = ""
    input_section_active = False

    def _on_framecrc_out(line: str) -> None:
        if line.startswith("#"):
            m = _TB_RE.match(line)
            if m:
                idx, num, den = int(m[1]), int(m[2]), int(m[3])
                if den > 0:
                    time_bases[idx] = Fraction(num, den)
                return
            m = _MEDIA_TYPE_RE.match(line)
            if m:
                media_types[int(m[1])] = m[2].lower()
                return
            m = _CODEC_ID_RE.match(line)
            if m:
                codec_ids[int(m[1])] = m[2].lower()
                return
            m = _DIM_RE.match(line)
            if m:
                dimensions[int(m[1])] = (int(m[2]), int(m[3]))
                return
            return
        if not line[:1].isdigit():
            return
        parts = line.split(",", 5)
        if len(parts) < 4:
            return
        try:
            idx = int(parts[0].strip())
        except ValueError:
            return
        packet_counts[idx] = packet_counts.get(idx, 0) + 1
        tb = time_bases.get(idx)
        if tb is None:
            return
        pts_raw = parts[2].strip()
        dts_raw = parts[1].strip()
        dur_raw = parts[3].strip()
        ts_int = _parse_signed_int(pts_raw)
        if ts_int is None:
            ts_int = _parse_signed_int(dts_raw)
        dur_parsed = _parse_signed_int(dur_raw)
        dur_int = dur_parsed if dur_parsed is not None else 0
        if media_types.get(idx) == "video" and dur_int > 0:
            video_durations[dur_int] += 1
        if ts_int is not None:
            pts_sec = ts_int * tb
            end_sec = (ts_int + max(0, dur_int)) * tb
            prev_min = min_pts.get(idx)
            if prev_min is None or pts_sec < prev_min:
                min_pts[idx] = pts_sec
            prev_pts = max_pts.get(idx)
            if prev_pts is None or pts_sec > prev_pts:
                max_pts[idx] = pts_sec
            prev_end = max_end.get(idx)
            if prev_end is None or end_sec > prev_end:
                max_end[idx] = end_sec

    def _on_framecrc_err(line: str) -> None:
        nonlocal input_section_active
        nonlocal banner_video_codec, banner_width, banner_height, banner_fps
        nonlocal banner_audio_codec, banner_sample_rate, banner_channels
        if line.startswith("Input #0"):
            input_section_active = True
            return
        if line.startswith("Output #0"):
            input_section_active = False
            return
        if not input_section_active:
            return
        mv = _STREAM_VIDEO_RE.search(line)
        if mv and not banner_video_codec:
            desc = mv[1]
            banner_video_codec = desc.split(",", 1)[0].strip().split(" ", 1)[0].lower()
            md = _BANNER_DIM_RE.search(desc)
            if md:
                banner_width, banner_height = int(md[1]), int(md[2])
            mf = _BANNER_FPS_RE.search(desc) or _BANNER_TBR_RE.search(desc)
            if mf:
                try:
                    banner_fps = float(mf[1])
                except ValueError:
                    pass
            return
        ma = _STREAM_AUDIO_RE.search(line)
        if ma and not banner_audio_codec:
            desc = ma[1]
            banner_audio_codec = desc.split(",", 1)[0].strip().split(" ", 1)[0].lower()
            msr = _BANNER_SR_RE.search(desc)
            if msr:
                banner_sample_rate = int(msr[1])
            mch = _BANNER_CH_RE.search(desc)
            if mch:
                banner_channels = mch[1].strip()

    rc_scan, err_scan = _run_ffmpeg_lines(
        ffmpeg_exe,
        ["-i", str(path), "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-f", "framecrc", "-"],
        cancelled=cancelled,
        on_stdout_line=_on_framecrc_out,
        on_stderr_line=_on_framecrc_err,
    )

    video_idx = next((idx for idx, kind in sorted(media_types.items()) if kind == "video"), None)
    audio_idx = next((idx for idx, kind in sorted(media_types.items()) if kind == "audio"), None)
    has_video = video_idx is not None
    has_audio = audio_idx is not None

    if rc_scan != 0:
        detail = "\n".join(err_scan[-6:]).strip()
        return {
            "ok": False,
            "error_code": "corrupted_media",
            "error_message": f"{label} 流解析失败或文件已损坏：{detail[-240:] or 'FFmpeg 返回非零状态'}",
            "has_video": has_video,
            "has_audio": has_audio,
            "video": None,
            "audio": None,
        }

    # Stream-level compressed packet SHA-256 (independent of container framing/metadata).
    video_sha256: str | None = None
    audio_sha256: str | None = None
    if has_video or has_audio:
        progress(f"正在计算 {label} 压缩流 SHA-256…")

        def _on_hash_out(line: str) -> None:
            nonlocal video_sha256, audio_sha256
            mh = _STREAMHASH_RE.match(line.strip())
            if not mh:
                return
            kind = mh[2].lower()
            digest = mh[3].lower()
            if kind == "v" and video_sha256 is None:
                video_sha256 = digest
            elif kind == "a" and audio_sha256 is None:
                audio_sha256 = digest

        rc_hash, err_hash = _run_ffmpeg_lines(
            ffmpeg_exe,
            [
                "-v", "error",
                "-i", str(path),
                "-map", "0:v:0?",
                "-map", "0:a:0?",
                "-c", "copy",
                "-f", "streamhash",
                "-hash", "sha256",
                "-",
            ],
            cancelled=cancelled,
            on_stdout_line=_on_hash_out,
        )
        if rc_hash != 0:
            detail = "\n".join(err_hash[-4:]).strip()
            return {
                "ok": False,
                "error_code": "stream_hash_failed",
                "error_message": f"{label} 压缩流哈希计算失败：{detail[-240:] or 'FFmpeg 返回非零状态'}",
                "has_video": has_video,
                "has_audio": has_audio,
                "video": None,
                "audio": None,
            }

    video_info: dict[str, Any] | None = None
    if has_video and video_idx is not None:
        # 1-frame decode probe to extract exact rational frame rate timebase (e.g. 1001/24000).
        probe_tb: Fraction | None = None

        def _on_probe_out(line: str) -> None:
            nonlocal probe_tb
            if probe_tb is None and line.startswith("#tb"):
                m = _TB_RE.match(line)
                if m and int(m[1]) == 0 and int(m[3]) > 0:
                    probe_tb = Fraction(int(m[2]), int(m[3]))

        _run_ffmpeg_lines(
            ffmpeg_exe,
            ["-v", "error", "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-f", "framecrc", "-"],
            cancelled=cancelled,
            on_stdout_line=_on_probe_out,
        )

        # Full video decode check: count every decoded frame and fail on decode errors.
        progress(f"正在完整解码核验 {label} 视频帧…")
        decoded_frames = 0
        out_time_us: int | None = None

        def _on_decode_progress(line: str) -> None:
            nonlocal decoded_frames, out_time_us
            if line.startswith("frame="):
                val = line.split("=", 1)[1].strip()
                if val.isdigit():
                    decoded_frames = int(val)
            elif line.startswith("out_time_us="):
                val = line.split("=", 1)[1].strip()
                if val.lstrip("-").isdigit():
                    out_time_us = int(val)

        rc_dec, err_dec = _run_ffmpeg_lines(
            ffmpeg_exe,
            [
                "-v", "error",
                "-xerror",
                "-i", str(path),
                "-map", "0:v:0",
                "-an", "-sn", "-dn",
                "-fps_mode", "passthrough",
                "-progress", "pipe:1",
                "-nostats",
                "-f", "null",
                "-",
            ],
            cancelled=cancelled,
            on_stdout_line=_on_decode_progress,
        )
        decode_err_text = "\n".join(line for line in err_dec if line.strip()).strip()
        if rc_dec != 0 or decode_err_text:
            return {
                "ok": False,
                "error_code": "video_decode_error",
                "error_message": f"{label} 视频完整解码失败：{decode_err_text[-240:] or 'FFmpeg 解码返回错误'}",
                "has_video": True,
                "has_audio": has_audio,
                "video": None,
                "audio": None,
            }

        v_min_frac = min_pts.get(video_idx)
        v_origin = v_min_frac if v_min_frac is not None else Fraction(0, 1)
        v_pts_frac = max_pts.get(video_idx)
        v_end_frac = max_end.get(video_idx)
        v_pts_rel = (v_pts_frac - v_origin) if v_pts_frac is not None else None
        v_end_rel = (v_end_frac - v_origin) if v_end_frac is not None else None
        raw_end_sec = float(v_end_rel) if v_end_rel is not None else 0.0
        if raw_end_sec <= 0.0 and out_time_us is not None and out_time_us > 0:
            raw_end_sec = out_time_us / 1_000_000.0

        fps_frac = _resolve_rational_fps(
            probe_tb=probe_tb,
            packet_tb=time_bases.get(video_idx),
            packet_durations=video_durations,
            banner_fps=banner_fps,
            decoded_frames=decoded_frames,
            video_end_sec=raw_end_sec,
        )
        if v_pts_rel is not None and fps_frac is not None and fps_frac > 0:
            nominal_last_end = float(v_pts_rel + Fraction(fps_frac.denominator, fps_frac.numerator))
            if v_end_rel is None or v_end_rel <= v_pts_rel:
                raw_end_sec = max(raw_end_sec, nominal_last_end)

        dim = dimensions.get(video_idx)
        width = dim[0] if dim else banner_width
        height = dim[1] if dim else banner_height
        frame_dur_ms = (
            round(float(Fraction(fps_frac.denominator * 1000, fps_frac.numerator)), 4)
            if fps_frac is not None and fps_frac > 0
            else None
        )
        video_info = {
            "codec": codec_ids.get(video_idx) or banner_video_codec,
            "width": width,
            "height": height,
            "fps": f"{fps_frac.numerator}/{fps_frac.denominator}" if fps_frac is not None else None,
            "fps_num": fps_frac.numerator if fps_frac is not None else None,
            "fps_den": fps_frac.denominator if fps_frac is not None else None,
            "fps_float": round(float(fps_frac), 6) if fps_frac is not None else None,
            "frame_duration_ms": frame_dur_ms,
            "decoded_frames": decoded_frames,
            "packet_count": packet_counts.get(video_idx, 0),
            "last_frame_pts_sec": round(float(v_pts_rel), 6) if v_pts_rel is not None else None,
            "end_sec": round(raw_end_sec, 6) if raw_end_sec > 0 else None,
            "stream_sha256": video_sha256,
        }

    audio_info: dict[str, Any] | None = None
    av_start_offset_sec: float | None = None
    if has_audio and audio_idx is not None:
        a_end_frac = max_end.get(audio_idx)
        if has_video and video_idx is not None and min_pts.get(video_idx) is not None:
            a_origin = min_pts[video_idx]
        else:
            a_min_frac = min_pts.get(audio_idx)
            a_origin = a_min_frac if a_min_frac is not None else Fraction(0, 1)
        a_end_rel = (a_end_frac - a_origin) if a_end_frac is not None else None
        audio_info = {
            "codec": codec_ids.get(audio_idx) or banner_audio_codec,
            "sample_rate": banner_sample_rate,
            "channels": banner_channels,
            "packet_count": packet_counts.get(audio_idx, 0),
            "end_sec": round(float(a_end_rel), 6) if a_end_rel is not None else None,
            "stream_sha256": audio_sha256,
        }
        if has_video and video_idx is not None and audio_info["packet_count"] > 0:
            av_start_offset_sec = _probe_av_start_offset_sec(
                ffmpeg_exe, path, cancelled=cancelled
            )

    return {
        "ok": True,
        "error_code": "",
        "error_message": "",
        "has_video": has_video,
        "has_audio": has_audio,
        "video": video_info,
        "audio": audio_info,
        "av_start_offset_sec": av_start_offset_sec,
    }


def _decode_stereo_audio(
    ffmpeg_exe: str,
    path: Path,
    sample_rate: int,
    *,
    cancelled: Callable[[], bool],
) -> tuple[Any, str]:
    """Keep both channels for identity checks before downmixing for drift."""
    if _np is None:
        raise ImportError("缺少 numpy，无法解码音频数组")
    rc, raw_bytes, err_lines = _run_ffmpeg_bytes(
        ffmpeg_exe,
        [
            "-v", "error",
            "-i", str(path),
            "-map", "0:a:0",
            "-ac", "2",
            "-ar", str(int(sample_rate)),
            "-f", "f32le",
            "-",
        ],
        cancelled=cancelled,
    )
    if rc != 0:
        detail = "\n".join(err_lines[-4:]).strip()
        raise RuntimeError(f"音频解码失败（{path.name}）：{detail[-240:] or 'FFmpeg 返回非零状态'}")
    if len(raw_bytes) % 8:
        raise RuntimeError(f"立体声音频解码数据不完整（{path.name}）")
    return _np.frombuffer(raw_bytes, dtype="<f4").reshape(-1, 2), hashlib.sha256(raw_bytes).hexdigest()


def _channel_issue(master: Any, output: Any) -> tuple[str, str] | None:
    """Flag strong channel discrepancies for listening, independently of sync."""
    n = min(len(master), len(output))
    if not n:
        return None
    a, b = master[:n], output[:n]

    def power(x):
        return float(_np.dot(x, x)) / n

    left, right = power(a[:, 0]), power(a[:, 1])
    out_left, out_right = power(b[:, 0]), power(b[:, 1])
    if min(left + right, out_left + out_right) < 1e-8:
        return None  # Whole-track silence is handled by the drift check.
    for name, ref, actual in (("左", left, out_left), ("右", right, out_right)):
        # A channel carrying at least 1% of the original power has effectively vanished.
        if ref >= 0.01 * (left + right) and actual < 1e-6 * (out_left + out_right):
            return "audio_channel_missing", f"成片的{name}声道接近静音，请与母带对照复听。"

    side = a[:, 0] - a[:, 1]
    side_power = power(side)
    if side_power < 0.01 * (left + right):
        return None  # Mono and very narrow masters have no reliable stereo reference.
    out_side = b[:, 0] - b[:, 1]
    out_side_power = power(out_side)
    if out_side_power < 1e-5 * (out_left + out_right):
        return "stereo_collapsed", "母带左右声道有明显差异，成片两侧几乎相同，请检查是否误转为单声道。"

    # Channel exchange keeps L+R intact and reverses L-R. Do not infer a
    # swap from polarity alone or when there is no common in-phase signal.
    if float(_np.dot(side, out_side)) / n < -0.95 * math.sqrt(side_power * out_side_power):
        mid, out_mid = a[:, 0] + a[:, 1], b[:, 0] + b[:, 1]
        mid_power, out_mid_power = power(mid), power(out_mid)
        if (mid_power >= 0.01 * (left + right) and out_mid_power >= 0.01 * (out_left + out_right)
                and float(_np.dot(mid, out_mid)) / n > 0.95 * math.sqrt(mid_power * out_mid_power)):
            return "stereo_channels_reversed", "成片左右声道疑似与母带相反，请分别核对左右声道。"
    return None


def _last_active_sec(samples: Any, sample_rate: int) -> float:
    """Estimate the end of audible material independently of container padding."""
    block = max(1, round(sample_rate * 0.020))
    whole = len(samples) // block * block
    if not whole:
        return 0.0
    frames = samples[:whole].reshape(-1, block)
    # 20 ms RMS blocks. Ignore quiet noise below -60 dBFS or 50 dB below
    # the loudest block. Ignore an incomplete final block.
    power = _np.einsum("ij,ij->i", frames, frames) / block
    active = _np.flatnonzero(power >= max(1e-6, float(power.max()) * 1e-5))
    return (int(active[-1]) + 1) * block / sample_rate if len(active) else 0.0


def _listening_hint(first: Any, second: Any, sample_rate: int) -> str:
    """Locate a contrasting four-second excerpt, never use it to decide identity."""
    size = min(len(first), len(second))
    if size < 4 * sample_rate:
        return ""
    a, b = first[:size], second[:size]
    rms_a = math.sqrt(float(_np.dot(a, a)) / size)
    rms_b = math.sqrt(float(_np.dot(b, b)) / size)
    if min(rms_a, rms_b) < 1e-4:
        return ""
    # Match overall level so a gain change alone cannot suggest a vocal entry.
    diff = a / rms_a - b / rms_b
    seconds = size // sample_rate
    chunks = diff[:seconds * sample_rate].reshape(seconds, sample_rate)
    power = _np.einsum("ij,ij->i", chunks, chunks) / sample_rate
    scores = _np.convolve(power, _np.ones(4), mode="valid")
    start = int(scores.argmax())
    if scores[start] < 0.0004:  # Difference RMS below 1% of the normalized masters.
        return ""
    end = start + 4
    return (f"建议对照复听母带差异较明显的片段 "
            f"{start // 60:02d}:{start % 60:02d}–{end // 60:02d}:{end % 60:02d}。")


def _summarize_drift(
    raw_report: Mapping[str, Any],
    *,
    frame_threshold_ms: float | None,
    version_key: str,
    label: str,
    audio_codec: str = "",
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Translate an ``audio_drift`` report into audit status and structured findings.

    Never treats low-confidence or low-energy results as zero offset, and only
    fails for exceeding one output frame when supported by reliable windows.
    """
    windows = [dict(w) for w in (raw_report.get("windows") or []) if isinstance(w, Mapping)]
    reliable_windows = [
        {
            "start_sec": w.get("start_sec"),
            "end_sec": w.get("end_sec"),
            "center_sec": w.get("center_sec"),
            "offset_ms": w.get("offset_ms"),
            "confidence": w.get("confidence"),
            "method": w.get("method"),
        }
        for w in windows
        if w.get("reliable") is True and w.get("offset_ms") is not None
    ]
    reliable_count = len(reliable_windows)
    total_count = len(windows)
    classification = str(raw_report.get("classification") or "inconclusive")

    offsets = [abs(float(w["offset_ms"])) for w in reliable_windows]
    max_reliable_abs = round(max(offsets), 2) if offsets else None
    median_off = raw_report.get("median_offset_ms") if reliable_count >= 2 else None
    cum_drift = raw_report.get("estimated_cumulative_drift_ms") if reliable_count >= 2 else None
    splice_jump = raw_report.get("splice_jump_ms") if reliable_count >= 3 else None

    findings: list[dict[str, str]] = []
    drift_status = "pass"

    # Rule 1: Only reliable windows can fail on exceeding 1 output frame.
    exceeded_windows = (
        [w for w in reliable_windows if abs(float(w["offset_ms"])) > frame_threshold_ms]
        if frame_threshold_ms is not None and frame_threshold_ms > 0
        else []
    )
    recommendation = str(raw_report.get("recommendation") or "")
    if exceeded_windows:
        drift_status = "fail"
        worst = max(exceeded_windows, key=lambda w: abs(float(w["offset_ms"])))
        hint = ""
        if (audio_codec.lower() == "aac" and classification == "fixed_offset"
                and median_off is not None and abs(median_off) > frame_threshold_ms):
            # The waveform alone cannot distinguish a late edit from a
            # delay introduced by encoding or muxing.
            direction = "偏晚" if median_off < 0 else "偏早"
            hint = (
                f"AAC 相对母带{direction}约 {abs(median_off):.2f} ms。"
                "先从同一时间范围导出无损混音（WAV 或 AIFF）并核对母带。"
                "若无损混音同步，请保留原画面，用无损混音重新封装并复测，避免重复调整时间线。"
            )
            recommendation = hint
        findings.append(
            {
                "version": version_key,
                "severity": "fail",
                "code": "audio_offset_exceeds_frame",
                "message": (
                    f"{label} 有 {len(exceeded_windows)}/{reliable_count} 个可靠窗口相对母带偏差超过 1 帧"
                    f"（单帧阈值 {frame_threshold_ms:.2f} ms，最大可靠偏差 {float(worst['offset_ms']):+.2f} ms，"
                    f"位于 {worst['center_sec']}s 处）。{hint}"
                ),
            }
        )
    elif (
        frame_threshold_ms is not None
        and frame_threshold_ms > 0
        and classification == "gradual_drift"
        and cum_drift is not None
        and abs(float(cum_drift)) > frame_threshold_ms
    ):
        drift_status = "fail"
        findings.append(
            {
                "version": version_key,
                "severity": "fail",
                "code": "audio_drift_exceeds_frame",
                "message": (
                    f"{label} 在可靠窗口中检出逐渐漂移，估计累计偏差 {float(cum_drift):+.2f} ms，"
                    f"超过 1 帧阈值（{frame_threshold_ms:.2f} ms）。"
                ),
            }
        )
    elif (
        frame_threshold_ms is not None
        and frame_threshold_ms > 0
        and classification == "local_splice"
        and splice_jump is not None
        and abs(float(splice_jump)) > frame_threshold_ms
    ):
        drift_status = "fail"
        findings.append(
            {
                "version": version_key,
                "severity": "fail",
                "code": "audio_splice_exceeds_frame",
                "message": (
                    f"{label} 在可靠窗口间检出局部跳变 {float(splice_jump):+.2f} ms，"
                    f"超过 1 帧阈值（{frame_threshold_ms:.2f} ms）。"
                ),
            }
        )
    elif reliable_count == 0:
        drift_status = "review"
        statuses = {str(w.get("status") or "") for w in windows}
        if windows and statuses <= {"skipped_silence"}:
            findings.append(
                {
                    "version": version_key,
                    "severity": "review",
                    "code": "audio_low_energy",
                    "message": (
                        f"{label} 检测窗口均为静音或低能量，无法验证与母带的同步偏差（不视作零偏移，待人工复核）。"
                    ),
                }
            )
        else:
            findings.append(
                {
                    "version": version_key,
                    "severity": "review",
                    "code": "audio_sync_inconclusive",
                    "message": (
                        f"{label} 与母带比对未获得可靠相关窗口（0/{total_count}），证据不足或音轨内容不匹配"
                        "（不视作零偏移，待人工复核）。"
                    ),
                }
            )
    elif reliable_count < 2:
        drift_status = "review"
        findings.append(
            {
                "version": version_key,
                "severity": "review",
                "code": "audio_insufficient_windows",
                "message": (
                    f"{label} 仅获得 {reliable_count}/{total_count} 个可靠窗口，不足以确认整曲无漂移（待人工复核）。"
                ),
            }
        )
    elif classification in ("gradual_drift", "local_splice"):
        drift_status = "review"
        findings.append(
            {
                "version": version_key,
                "severity": "review",
                "code": "audio_sync_unstable",
                "message": (
                    f"{label} 窗口间存在非零漂移或跳变趋势（分类：{classification}），建议人工复听确认。"
                ),
            }
        )
    elif classification != "fixed_offset":
        drift_status = "review"
        findings.append(
            {
                "version": version_key,
                "severity": "review",
                "code": "audio_sync_inconclusive",
                "message": (
                    f"{label} 多窗口偏移未能收敛为稳定对齐（分类：{classification}），需人工复核。"
                ),
            }
        )

    summary = {
        "status": drift_status,
        "classification": classification,
        "reliable_window_count": reliable_count,
        "total_window_count": total_count,
        "median_offset_ms": median_off,
        "max_reliable_abs_offset_ms": max_reliable_abs,
        "frame_threshold_ms": round(frame_threshold_ms, 4) if frame_threshold_ms is not None else None,
        "drift_rate_ms_per_sec": raw_report.get("drift_rate_ms_per_sec"),
        "estimated_cumulative_drift_ms": cum_drift,
        "splice_jump_ms": splice_jump,
        "splice_between_sec": raw_report.get("splice_between_sec"),
        "reliable_windows": reliable_windows,
        "windows": windows,
        "recommendation": recommendation,
    }
    return summary, findings


def _apply_av_start_offset(
    raw_report: Mapping[str, Any],
    av_start_offset_sec: float | None,
) -> Mapping[str, Any]:
    """Fold container first-packet A/V PTS offset into waveform drift offsets.

    ``av_start_offset_sec = first_decoded_audio_pts - first_decoded_video_pts``.
    Because ``_decode_stereo_audio`` strips container timestamps, a positive
    ``av_start_offset_sec`` means decoded audio actually lags video by that amount
    (reducing ``offset_ms`` in ``audio_drift``'s positive=ahead sign convention).
    """
    if av_start_offset_sec is None or not math.isfinite(av_start_offset_sec):
        return raw_report
    delta_ms = av_start_offset_sec * 1000.0
    if abs(delta_ms) < 1e-3:
        return raw_report

    adjusted = dict(raw_report)
    new_windows: list[dict[str, Any]] = []
    for w in raw_report.get("windows") or []:
        if not isinstance(w, Mapping):
            continue
        wc = dict(w)
        if wc.get("offset_ms") is not None:
            wc["offset_ms"] = round(float(wc["offset_ms"]) - delta_ms, 2)
        new_windows.append(wc)
    adjusted["windows"] = new_windows
    if raw_report.get("median_offset_ms") is not None:
        adjusted["median_offset_ms"] = round(float(raw_report["median_offset_ms"]) - delta_ms, 2)
    if abs(delta_ms) >= 0.5:
        rec = str(raw_report.get("recommendation") or "")
        med = adjusted.get("median_offset_ms")
        if med is not None and adjusted.get("classification") == "fixed_offset":
            # Advice calculated from decoded PCM alone may now have the
            # wrong sign, or suggest correcting a delay already cancelled by PTS.
            rec = "请按成片播放时间核对同步。"
            if abs(med) > 5:
                direction = "偏晚" if med < 0 else "偏早"
                rec = f"成片音频{direction}，请核对音轨起点。"
        note = (
            f"已计入容器音视频首包偏移（音频相对视频起点 {delta_ms:+.2f} ms，"
            f"合并后中位偏移 {float(med):+.2f} ms）。"
            if med is not None
            else f"已计入容器音视频首包偏移（音频相对视频起点 {delta_ms:+.2f} ms）。"
        )
        adjusted["recommendation"] = f"{rec} {note}".strip() if rec else note
    return adjusted


def _mean_reliable_confidence(drift_summary: Mapping[str, Any] | None) -> float:
    if not isinstance(drift_summary, Mapping):
        return 0.0
    rel = drift_summary.get("reliable_windows") or []
    vals = [float(w["confidence"]) for w in rel if isinstance(w, Mapping) and w.get("confidence") is not None]
    return sum(vals) / len(vals) if vals else 0.0


def _compare_window_scores(
    own_windows: Any,
    alt_windows: Any,
) -> tuple[float, float, int]:
    """Compare mean correlation across all non-mutually-silent evaluated windows.

    Unlike reliable-only averages, this penalizes windows where one master fails
    to correlate (or is silent while the output has audio) so shared intro/outro
    windows cannot mask mismatched vocal sections.
    """
    skip_statuses = {"skipped_silence", "skipped_no_overlap"}
    own_list = [w for w in (own_windows or []) if isinstance(w, Mapping)]
    alt_list = [w for w in (alt_windows or []) if isinstance(w, Mapping)]

    if own_list and len(own_list) == len(alt_list):
        own_sum = 0.0
        alt_sum = 0.0
        active = 0
        for ow, aw in zip(own_list, alt_list):
            o_skip = str(ow.get("status") or "") in skip_statuses
            a_skip = str(aw.get("status") or "") in skip_statuses
            if o_skip and a_skip:
                continue
            active += 1
            if not o_skip:
                own_sum += float(ow.get("confidence") or 0.0)
            if not a_skip:
                alt_sum += float(aw.get("confidence") or 0.0)
        if active == 0:
            return 0.0, 0.0, 0
        return own_sum / active, alt_sum / active, active

    own_active = [w for w in own_list if str(w.get("status") or "") not in skip_statuses]
    alt_active = [w for w in alt_list if str(w.get("status") or "") not in skip_statuses]
    denom = max(len(own_active), len(alt_active))
    if denom == 0:
        return 0.0, 0.0, 0
    own_sum = sum(float(w.get("confidence") or 0.0) for w in own_active)
    alt_sum = sum(float(w.get("confidence") or 0.0) for w in alt_active)
    return own_sum / denom, alt_sum / denom, denom


def inspect_versions(
    outputs: Mapping[str, str | Path | None],
    masters: Mapping[str, str | Path | None],
    *,
    cancelled: Callable[[], bool] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Audit delivered song versions read-only for stream consistency and master audio sync.

    ``masters`` defines the required version keys (subset of ``on``, ``off``,
    ``chorus``; may contain a single version). ``outputs`` maps version keys to
    the delivered video files to inspect.
    """
    if not isinstance(outputs, Mapping):
        raise TypeError("outputs 必须是以版本键为键的路径映射")
    if not isinstance(masters, Mapping):
        raise TypeError("masters 必须是以版本键为键的路径映射")
    if not masters:
        raise ValueError("masters 不能为空，请至少指定一个要核对的版本")
    unknown_keys = sorted(set(masters.keys()) - set(VERSIONS.keys()))
    if unknown_keys:
        raise ValueError(f"masters 包含未知版本键：{', '.join(unknown_keys)}")

    cancel_fn = cancelled if cancelled is not None else (lambda: False)
    progress_fn = progress if progress is not None else (lambda _msg: None)
    requested = [k for k in VERSIONS if k in masters]

    _check_cancelled(cancel_fn)
    ffmpeg_exe = _resolve_ffmpeg()

    findings: list[dict[str, str]] = []
    versions_out: dict[str, dict[str, Any]] = {}

    if ffmpeg_exe is None:
        findings.append(
            {
                "version": "all",
                "severity": "review",
                "code": "missing_ffmpeg",
                "message": "未找到可用的内置或系统 FFmpeg，无法自动核对成片音视频流与同步偏差（待人工复核）。",
            }
        )
        for key in requested:
            _check_cancelled(cancel_fn)
            out_val = outputs.get(key)
            mst_val = masters.get(key)
            out_p = Path(out_val) if out_val else None
            mst_p = Path(mst_val) if mst_val else None
            exists = bool(out_p and out_p.is_file())
            ver_status = "review"
            if not exists:
                ver_status = "fail"
                findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "missing_output",
                        "message": f"缺少要求的版本成片：{VERSIONS[key]}。",
                    }
                )
            if not mst_p or not mst_p.is_file():
                ver_status = "fail"
                findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "missing_master",
                        "message": f"缺少 {VERSIONS[key]} 对应的母带音频文件，无法核对音轨同步。",
                    }
                )
            versions_out[key] = {
                "label": VERSIONS[key],
                "status": ver_status,
                "output_path": str(out_p) if out_p else "",
                "master_path": str(mst_p) if mst_p else "",
                "exists": exists,
                "has_video": False,
                "has_audio": False,
                "video": None,
                "audio": None,
                "drift": None,
            }
        overall = "fail" if any(f["severity"] == "fail" for f in findings) else "review"
        return {
            "version": SCHEMA_VERSION,
            "status": overall,
            "note": _AUDIT_NOTE,
            "requested_versions": requested,
            "versions": versions_out,
            "findings": findings,
        }

    decoded_masters: dict[str, tuple[Any, str]] = {}
    decoded_outputs: dict[str, tuple[Any, str]] = {}

    for key in requested:
        _check_cancelled(cancel_fn)
        label = VERSIONS[key]
        out_val = outputs.get(key)
        mst_val = masters.get(key)
        out_p = Path(out_val).resolve() if out_val else None
        mst_p = Path(mst_val).resolve() if mst_val else None

        ver_findings: list[dict[str, str]] = []
        entry: dict[str, Any] = {
            "label": label,
            "status": "pass",
            "output_path": str(out_p) if out_p else "",
            "master_path": str(mst_p) if mst_p else "",
            "exists": bool(out_p and out_p.is_file()),
            "has_video": False,
            "has_audio": False,
            "video": None,
            "audio": None,
            "drift": None,
        }

        if not out_p or not out_p.is_file():
            ver_findings.append(
                {
                    "version": key,
                    "severity": "fail",
                    "code": "missing_output",
                    "message": f"缺少要求的版本成片：{label}。",
                }
            )
            entry["status"] = "fail"
            versions_out[key] = entry
            findings.extend(ver_findings)
            continue

        media = _inspect_media_streams(
            ffmpeg_exe, out_p, cancelled=cancel_fn, progress=progress_fn, label=label
        )
        entry["has_video"] = bool(media["has_video"])
        entry["has_audio"] = bool(media["has_audio"])
        entry["video"] = media["video"]
        entry["audio"] = media["audio"]

        if not media["ok"]:
            ver_findings.append(
                {
                    "version": key,
                    "severity": "fail",
                    "code": media["error_code"],
                    "message": media["error_message"],
                }
            )
        else:
            if not media["has_video"] or media["video"] is None:
                ver_findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "missing_video_stream",
                        "message": f"{label} 缺少有效的视频流。",
                    }
                )
            else:
                v = media["video"]
                if not v["width"] or not v["height"]:
                    ver_findings.append(
                        {
                            "version": key,
                            "severity": "fail",
                            "code": "invalid_video_dimensions",
                            "message": f"{label} 无法确定视频画幅尺寸。",
                        }
                    )
                if not v["fps"]:
                    ver_findings.append(
                        {
                            "version": key,
                            "severity": "fail",
                            "code": "invalid_video_fps",
                            "message": f"{label} 无法确定视频帧率。",
                        }
                    )
                if not v["decoded_frames"] or v["decoded_frames"] <= 0:
                    ver_findings.append(
                        {
                            "version": key,
                            "severity": "fail",
                            "code": "empty_video_stream",
                            "message": f"{label} 完整解码后视频帧数为 0。",
                        }
                    )
                if not v["stream_sha256"]:
                    ver_findings.append(
                        {
                            "version": key,
                            "severity": "fail",
                            "code": "missing_video_hash",
                            "message": f"{label} 未能计算压缩视频流 SHA-256。",
                        }
                    )

            if not media["has_audio"] or media["audio"] is None:
                ver_findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "missing_audio_stream",
                        "message": f"{label} 缺少有效的音频流。",
                    }
                )
            elif media["audio"]["packet_count"] <= 0:
                ver_findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "empty_audio_stream",
                        "message": f"{label} 音频流不包含任何有效数据包。",
                    }
                )
            elif (
                media["video"] is not None
                and media["video"]["end_sec"] is not None
                and media["audio"]["end_sec"] is not None
            ):
                end_diff = abs(float(media["video"]["end_sec"]) - float(media["audio"]["end_sec"]))
                if end_diff > 0.55:
                    ver_findings.append(
                        {
                            "version": key,
                            "severity": "review",
                            "code": "stream_end_mismatch",
                            "message": (
                                f"{label} 画面尾帧时间（{media['video']['end_sec']:.3f}s）与音轨结束时间"
                                f"（{media['audio']['end_sec']:.3f}s）相差 {end_diff:.3f}s，请复核片尾。"
                            ),
                        }
                    )

            # Audio vs own master multi-window drift audit.
            if (
                media["has_audio"]
                and media["audio"] is not None
                and media["audio"]["packet_count"] > 0
            ):
                _check_cancelled(cancel_fn)
                if not mst_p or not mst_p.is_file():
                    ver_findings.append(
                        {
                            "version": key,
                            "severity": "fail",
                            "code": "missing_master",
                            "message": f"缺少 {label} 对应的母带音频文件，无法核对音轨同步。",
                        }
                    )
                elif _audio_drift is None:
                    ver_findings.append(
                        {
                            "version": key,
                            "severity": "review",
                            "code": "missing_drift_tool",
                            "message": f"缺少 audio_drift 分析依赖，无法自动比对 {label} 与母带的同步偏差（待人工复核）。",
                        }
                    )
                else:
                    frame_thresh = (
                        float(media["video"]["frame_duration_ms"])
                        if media["video"] is not None and media["video"]["frame_duration_ms"] is not None
                        else None
                    )
                    try:
                        progress_fn(f"正在比对 {label} 音频与母带同步偏差…")
                        sr = _audio_drift.DEFAULT_SR
                        ref_pcm, ref_hash = _decode_stereo_audio(ffmpeg_exe, mst_p, sr, cancelled=cancel_fn)
                        tgt_pcm, tgt_hash = _decode_stereo_audio(ffmpeg_exe, out_p, sr, cancelled=cancel_fn)
                        _check_cancelled(cancel_fn)
                        channel_issue = _channel_issue(ref_pcm, tgt_pcm)
                        if channel_issue:
                            code, text = channel_issue
                            ver_findings.append({"version": key, "severity": "review",
                                                 "code": code, "message": f"{label} {text}"})
                        ref_arr = (ref_pcm[:, 0] + ref_pcm[:, 1]) * 0.5
                        tgt_arr = (tgt_pcm[:, 0] + tgt_pcm[:, 1]) * 0.5
                        del ref_pcm, tgt_pcm
                        if len(tgt_arr) == 0:
                            ver_findings.append(
                                {
                                    "version": key,
                                    "severity": "fail",
                                    "code": "empty_audio_stream",
                                    "message": f"{label} 音频解码后为空（0 采样点）。",
                                }
                            )
                        elif len(ref_arr) == 0:
                            ver_findings.append(
                                {
                                    "version": key,
                                    "severity": "fail",
                                    "code": "empty_master_audio",
                                    "message": f"{label} 对应的母带音频解码后为空（0 采样点）。",
                                }
                            )
                        else:
                            decoded_masters[key] = (ref_arr, ref_hash)
                            decoded_outputs[key] = (tgt_arr, tgt_hash)
                            _check_cancelled(cancel_fn)
                            raw_drift = _audio_drift.analyze_drift_arrays(
                                ref_arr, tgt_arr, sample_rate=sr, ref_label=str(mst_p), target_label=str(out_p)
                            )
                            raw_drift = _apply_av_start_offset(
                                raw_drift, media.get("av_start_offset_sec")
                            )
                            drift_summary, drift_findings = _summarize_drift(
                                raw_drift,
                                frame_threshold_ms=frame_thresh,
                                version_key=key,
                                label=label,
                                audio_codec=str(media["audio"].get("codec") or ""),
                            )
                            if media.get("av_start_offset_sec") is None and media.get("has_video"):
                                if drift_summary["status"] == "pass":
                                    drift_summary["status"] = "review"
                                drift_findings.append({
                                    "version": key, "severity": "review",
                                    "code": "av_start_unconfirmed",
                                    "message": f"{label} 无法确认音视频首帧时间差，请人工复核同步。",
                                })
                            entry["drift"] = drift_summary
                            ver_findings.extend(drift_findings)
                            # A common trim or a silence pad can leave the video/audio
                            # endpoints and all shared drift windows in agreement.
                            master_end = _last_active_sec(ref_arr, sr)
                            output_end = _last_active_sec(tgt_arr, sr)
                            if master_end - output_end > 0.12 + 1e-6:
                                ver_findings.append({
                                    "version": key, "severity": "review",
                                    "code": "audio_tail_missing",
                                    "message": (
                                        f"{label} 成片最后检出声音约在 {output_end:.2f} 秒，"
                                        f"母带约在 {master_end:.2f} 秒。请复听片尾，"
                                        "检查尾音是否被截断或被静音替代。"
                                    ),
                                })
                    except InterruptedError:
                        raise
                    except ImportError as exc:
                        ver_findings.append(
                            {
                                "version": key,
                                "severity": "review",
                                "code": "missing_drift_tool",
                                "message": f"缺少音频分析依赖，无法自动比对 {label} 与母带的同步偏差（{exc}，待人工复核）。",
                            }
                        )
                    except Exception as exc:
                        ver_findings.append(
                            {
                                "version": key,
                                "severity": "fail",
                                "code": "audio_drift_error",
                                "message": f"{label} 与母带音频比对失败：{exc}",
                            }
                        )

        if any(f["severity"] == "fail" for f in ver_findings):
            entry["status"] = "fail"
        elif any(f["severity"] == "review" for f in ver_findings):
            entry["status"] = "review"
        versions_out[key] = entry
        findings.extend(ver_findings)

    # Cross-version video consistency checks (required when multiple versions are requested).
    valid_video_keys = [
        key for key in requested
        if versions_out[key]["video"] is not None and versions_out[key]["has_video"]
    ]
    if len(valid_video_keys) >= 2:
        ref_key = valid_video_keys[0]
        ref_v = versions_out[ref_key]["video"]
        ref_label = VERSIONS[ref_key]
        ref_fps = (
            Fraction(ref_v["fps_num"], ref_v["fps_den"])
            if ref_v["fps_num"] and ref_v["fps_den"]
            else None
        )
        end_tol = max(0.005, 0.5 / float(ref_fps)) if ref_fps is not None and ref_fps > 0 else 0.02

        for key in valid_video_keys[1:]:
            cur_v = versions_out[key]["video"]
            cur_label = VERSIONS[key]
            cross_fail = False

            if (
                ref_v["stream_sha256"]
                and cur_v["stream_sha256"]
                and cur_v["stream_sha256"] != ref_v["stream_sha256"]
            ):
                cross_fail = True
                findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "video_stream_hash_mismatch",
                        "message": f"{cur_label} 的压缩视频流 SHA-256 与 {ref_label} 不一致，未共用同一视频流。",
                    }
                )
            if (cur_v["width"], cur_v["height"]) != (ref_v["width"], ref_v["height"]):
                cross_fail = True
                findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "video_dimensions_mismatch",
                        "message": (
                            f"{cur_label} 画幅（{cur_v['width']}×{cur_v['height']}）与 {ref_label}"
                            f"（{ref_v['width']}×{ref_v['height']}）不一致。"
                        ),
                    }
                )
            cur_fps = (
                Fraction(cur_v["fps_num"], cur_v["fps_den"])
                if cur_v["fps_num"] and cur_v["fps_den"]
                else None
            )
            if cur_fps != ref_fps:
                cross_fail = True
                findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "video_fps_mismatch",
                        "message": f"{cur_label} 帧率（{cur_v['fps']}）与 {ref_label}（{ref_v['fps']}）不一致。",
                    }
                )
            if cur_v["decoded_frames"] != ref_v["decoded_frames"]:
                cross_fail = True
                findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "video_frame_count_mismatch",
                        "message": (
                            f"{cur_label} 完整解码帧数（{cur_v['decoded_frames']}）与 {ref_label}"
                            f"（{ref_v['decoded_frames']}）不一致。"
                        ),
                    }
                )
            if (
                ref_v["end_sec"] is not None
                and cur_v["end_sec"] is not None
                and abs(float(cur_v["end_sec"]) - float(ref_v["end_sec"])) > end_tol
            ):
                cross_fail = True
                findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "video_end_time_mismatch",
                        "message": (
                            f"{cur_label} 视频尾帧时间（{cur_v['end_sec']:.3f}s）与 {ref_label}"
                            f"（{ref_v['end_sec']:.3f}s）不一致。"
                        ),
                    }
                )

            if cross_fail:
                versions_out[key]["status"] = "fail"

    # Cross-version audio sanity checks (catch duplicate reuse or swapped tracks).
    if len(decoded_outputs) >= 2 and _audio_drift is not None:
        sr = int(getattr(_audio_drift, "DEFAULT_SR", 8000))
        keys_with_audio = [k for k in requested if k in decoded_outputs and k in decoded_masters]

        # 1. Identical non-silent output audio when masters differ.
        seen_out_audio: dict[str, tuple[str, bool]] = {}
        for key in keys_with_audio:
            out_arr, out_pcm_hash = decoded_outputs[key]
            _mst_arr, mst_pcm_hash = decoded_masters[key]
            has_energy = bool(
                _np is not None
                and len(out_arr) > 0
                and float(_np.sqrt(_np.mean(out_arr.astype(_np.float64) ** 2))) >= 1e-4
            )
            stream_hash = (versions_out[key]["audio"] or {}).get("stream_sha256")
            for prev_key, (prev_sig, prev_has_energy) in seen_out_audio.items():
                if not (has_energy and prev_has_energy):
                    continue
                prev_mst_hash = decoded_masters[prev_key][1]
                prev_stream_hash = (versions_out[prev_key]["audio"] or {}).get("stream_sha256")
                same_output = (
                    (out_pcm_hash == prev_sig)
                    or (stream_hash is not None and stream_hash == prev_stream_hash)
                )
                if same_output and mst_pcm_hash != prev_mst_hash:
                    findings.append(
                        {
                            "version": key,
                            "severity": "fail",
                            "code": "duplicate_output_audio",
                            "message": (
                                f"{VERSIONS[key]} 与 {VERSIONS[prev_key]} 的输出音轨完全相同，"
                                "但各自母带不同，疑似误复用同一音轨。"
                            ),
                        }
                    )
                    versions_out[key]["status"] = "fail"
                    break
            seen_out_audio[key] = (out_pcm_hash, has_energy)

        # 2. Swapped / ambiguous track detection across distinct masters.
        # Do not skip when own_conf >= 0.75: versions sharing accompaniment
        # (e.g. On Vocal vs Off Vocal vs Backing Vocals) can easily correlate
        # > 0.75 even when swapped or indistinguishable.
        for key in keys_with_audio:
            _check_cancelled(cancel_fn)
            own_drift = versions_out[key]["drift"]
            own_rel = int(own_drift.get("reliable_window_count", 0)) if isinstance(own_drift, Mapping) else 0
            own_conf = _mean_reliable_confidence(own_drift)
            own_all_wins = own_drift.get("windows") if isinstance(own_drift, Mapping) else []
            tgt_arr, _ = decoded_outputs[key]
            _, own_mst_hash = decoded_masters[key]

            best_wrong: tuple[float, str] | None = None
            best_ambiguous: tuple[float, float, float, str] | None = None

            for other_key in keys_with_audio:
                if other_key == key:
                    continue
                _check_cancelled(cancel_fn)
                other_mst_arr, other_mst_hash = decoded_masters[other_key]
                if other_mst_hash == own_mst_hash:
                    continue
                alt_report = _audio_drift.analyze_drift_arrays(
                    other_mst_arr,
                    tgt_arr,
                    sample_rate=sr,
                    ref_label=other_key,
                    target_label=key,
                )
                alt_all_wins = alt_report.get("windows") or []
                alt_rel = int(alt_report.get("reliable_windows", 0))
                alt_wins = [
                    w for w in alt_all_wins
                    if isinstance(w, Mapping) and w.get("reliable") is True
                ]
                alt_conf = (
                    sum(float(w.get("confidence", 0.0)) for w in alt_wins) / len(alt_wins)
                    if alt_wins
                    else 0.0
                )
                own_score, alt_score, active_cnt = _compare_window_scores(own_all_wins, alt_all_wins)

                # A shared fade-in or shared accompaniment can produce reliable
                # matches on the wrong master. Check both reliable-window means
                # and active-window scores across all non-silent windows.
                strong_alternative = (
                    alt_rel >= 3
                    and alt_conf >= 0.98
                    and (
                        (alt_conf - own_conf) >= 0.10
                        or (active_cnt >= 3 and (alt_score - own_score) >= 0.10)
                    )
                )
                is_wrong_master = (
                    alt_rel >= 2
                    and alt_conf >= 0.85
                    and (
                        own_rel == 0
                        or (alt_conf - own_conf) >= 0.25
                        or (active_cnt >= 2 and (alt_score - own_score) >= 0.25)
                        or strong_alternative
                    )
                )
                if is_wrong_master:
                    if best_wrong is None or alt_conf > best_wrong[0]:
                        best_wrong = (alt_conf, other_key)
                    continue

                # When two masters share very similar accompaniment, waveform
                # correlation may match both nearly equally (or even favor the
                # other master slightly). Never report an inconclusive identity
                # check as pass; require human listening review.
                is_ambiguous_master = (
                    alt_rel >= 2
                    and alt_conf >= 0.50
                    and active_cnt >= 2
                    and (
                        alt_score >= own_score
                        or (alt_score >= 0.50 and (own_score - alt_score) < 0.05)
                    )
                )
                if is_ambiguous_master:
                    if best_ambiguous is None or alt_score > best_ambiguous[0]:
                        best_ambiguous = (alt_score, own_score, alt_conf, other_key)

            if best_wrong is not None:
                alt_conf, other_key = best_wrong
                findings.append(
                    {
                        "version": key,
                        "severity": "fail",
                        "code": "audio_wrong_master_match",
                        "message": (
                            f"{VERSIONS[key]} 的输出音轨与 {VERSIONS[other_key]} 母带高度匹配"
                            f"（平均相关度 {alt_conf:.2f}），但偏离自身母带，疑似错轨。"
                        ),
                    }
                )
                versions_out[key]["status"] = "fail"
            elif best_ambiguous is not None and versions_out[key]["status"] != "fail":
                alt_score, own_score, _alt_conf, other_key = best_ambiguous
                if alt_score > own_score + 0.005:
                    msg = (
                        f"{VERSIONS[key]} 的输出音轨在有效窗口中与 {VERSIONS[other_key]} 母带相关性"
                        f"（{alt_score:.2f}）高于自身母带（{own_score:.2f}），"
                        "但不足以仅靠波形判定错轨（待人工实听复核）。"
                    )
                else:
                    msg = (
                        f"{VERSIONS[key]} 与 {VERSIONS[other_key]} 母带伴奏高度相似，"
                        f"有效窗口相关性过于接近（自身 {own_score:.2f} vs 另一母带 {alt_score:.2f}），"
                        "单靠波形相关性无法确认未错轨（待人工实听复核）。"
                    )
                hint = _listening_hint(decoded_masters[key][0], decoded_masters[other_key][0], sr)
                findings.append(
                    {
                        "version": key,
                        "severity": "review",
                        "code": "audio_master_ambiguous",
                        "message": msg + hint,
                    }
                )
                if versions_out[key]["status"] == "pass":
                    versions_out[key]["status"] = "review"

    if any(f["severity"] == "fail" for f in findings) or any(
        v["status"] == "fail" for v in versions_out.values()
    ):
        overall_status = "fail"
    elif any(f["severity"] == "review" for f in findings) or any(
        v["status"] == "review" for v in versions_out.values()
    ):
        overall_status = "review"
    else:
        overall_status = "pass"

    return {
        "version": SCHEMA_VERSION,
        "status": overall_status,
        "note": _AUDIT_NOTE,
        "requested_versions": requested,
        "versions": versions_out,
        "findings": findings,
    }
