"""Post-render MAD transition & flash-frame verification (Task F · transition_qc).

Read-only inspection of a rendered video against ``mad_project.json`` cut points:
- Maps timeline cuts from rational project FPS (e.g. 24000/1001) directly to output FPS
  (e.g. 60) via absolute timestamps to prevent cumulative per-clip rounding drift.
- Decodes only compact frame windows around each cut boundary and video tail.
- Detects stray single-frame insertions, unexpected black/white frames, A->B->A->B
  previous-shot flashbacks, and truncated tails while separating expected hard cuts,
  flash-white, fade-in/fade-out, and dissolves.
- Flags unsupported variable frame rate (VFR) videos explicitly.
- Optional ``--sheet`` renders side-by-side before/after frames with frame numbers;
  never writes an empty sheet when there are zero findings and never overwrites files.
"""
from __future__ import annotations

import argparse
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DEFAULT_PROJ_FPS = Fraction(24000, 1001)
_THUMB_W = 160
_THUMB_H = 90

_STREAM_VIDEO_RE = re.compile(r"Stream\s+#0:\d+.*:\s*Video:\s*(.+)$", re.I)
_FPS_RE = re.compile(r",\s*(\d+(?:\.\d+)?)\s*fps\b", re.I)
_TBR_RE = re.compile(r",\s*(\d+(?:\.\d+)?)\s*tbr\b", re.I)
_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", re.I)
_VFR_RE = re.compile(
    r"VFR:([0-9.]+)\s*\((\d+)/(\d+)\)(?:\s*min:\s*(\d+)\s*max:\s*(\d+))?",
    re.I,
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


def _resolve_ffmpeg() -> str:
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        exe = get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return str(exe)
    except Exception:
        pass
    found = shutil.which("ffmpeg")
    if found:
        return str(found)
    raise RuntimeError("未找到可用的本地 FFmpeg 可执行文件。")


def project_fps_fraction(project: dict[str, Any]) -> Fraction:
    """Return exact rational FPS for ``project`` (defaults to 24000/1001)."""
    fps_raw = project.get("fps")
    if isinstance(fps_raw, dict):
        try:
            num = int(fps_raw.get("num", 24000))
            den = int(fps_raw.get("den", 1001))
            if num > 0 and den > 0:
                return Fraction(num, den)
        except (TypeError, ValueError):
            pass
    elif not isinstance(fps_raw, bool) and isinstance(fps_raw, (int, float)) and math.isfinite(fps_raw) and fps_raw > 0:
        return _approx_fps_fraction(float(fps_raw))
    elif isinstance(fps_raw, str) and "/" in fps_raw:
        try:
            frac = Fraction(fps_raw.strip())
            if frac > 0:
                return frac
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    return _DEFAULT_PROJ_FPS


def map_timeline_frame_to_output(
    timeline_frame: int,
    proj_fps: Fraction,
    out_fps: Fraction | float,
) -> tuple[float, int]:
    """Map absolute timeline frame to ``(seconds, output_frame)`` without cumulative rounding drift."""
    out_frac = out_fps if isinstance(out_fps, Fraction) else _approx_fps_fraction(float(out_fps))
    sec_frac = Fraction(int(timeline_frame), 1) / proj_fps
    out_frame = int(round(sec_frac * out_frac))
    return float(sec_frac), max(0, out_frame)


def _approx_fps_fraction(val: float) -> Fraction:
    if not math.isfinite(val) or val <= 0:
        return _DEFAULT_PROJ_FPS
    best = min(_CANONICAL_FPS, key=lambda cand: abs(float(cand) - val))
    tol = max(0.007, val * 0.0004)
    if abs(float(best) - val) <= tol:
        return best
    nearest = round(val)
    if nearest > 0 and abs(nearest - val) <= 0.005:
        return Fraction(nearest, 1)
    return Fraction(val).limit_denominator(10000)


def _dissolve_output_frames(
    prev_clip: dict[str, Any],
    curr_clip: dict[str, Any],
    proj_fps: Fraction,
    out_fps: Fraction,
) -> int:
    """Mirror ``mad/transition_timing.py`` dissolve duration using rational project/output FPS."""
    prev_start = int(prev_clip.get("start", 0))
    prev_len = max(1, int(prev_clip.get("length", 1)))
    curr_start = int(curr_clip.get("start", 0))
    curr_len = max(1, int(curr_clip.get("length", 1)))
    if prev_start + prev_len != curr_start:
        return 0
    trans_proj = max(0, int(curr_clip.get("transition_in") or 0)) or max(
        0, int(prev_clip.get("transition_out") or 0)
    )
    effect = str(curr_clip.get("effect") or "cut").strip().lower()
    if trans_proj > 0:
        sec_frac = Fraction(trans_proj, 1) / proj_fps
    elif effect == "dissolve":
        sec_frac = Fraction(7, 25)  # 0.28s default in mad/transition_timing.py
    else:
        return 0
    cap_out = int(Fraction(min(prev_len, curr_len), 1) * out_fps / proj_fps / 2)
    return max(0, min(int(round(sec_frac * out_fps)), cap_out))


def probe_video_info(video_path: str | Path) -> dict[str, Any]:
    """Probe output video FPS, duration, estimated frame count, and VFR hint via local FFmpeg."""
    path = Path(video_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"找不到待检查视频文件：{path}")

    ff = _resolve_ffmpeg()
    proc = subprocess.run(
        [ff, "-hide_banner", "-nostdin", "-i", str(path)],
        capture_output=True,
        creationflags=_CREATE_NO_WINDOW,
        timeout=20,
    )
    stderr = proc.stderr.decode("utf-8", errors="replace")

    video_desc = ""
    for line in stderr.splitlines():
        mv = _STREAM_VIDEO_RE.search(line)
        if mv:
            video_desc = mv.group(1)
            break

    fps_m = _FPS_RE.search(video_desc) if video_desc else None
    tbr_m = _TBR_RE.search(video_desc) if video_desc else None
    dur_m = _DUR_RE.search(stderr)

    fps_val = float(fps_m.group(1)) if fps_m else (float(tbr_m.group(1)) if tbr_m else 0.0)
    tbr_val = float(tbr_m.group(1)) if tbr_m else fps_val
    if fps_val <= 0:
        raise ValueError(f"无法从视频流读取有效帧率：{path.name}")

    duration_sec = 0.0
    if dur_m:
        duration_sec = int(dur_m.group(1)) * 3600 + int(dur_m.group(2)) * 60 + float(dur_m.group(3))

    out_fps = _approx_fps_fraction(fps_val)
    frame_count = max(0, int(round(duration_sec * float(out_fps)))) if duration_sec > 0 else 0

    # Quick VFR detection on first ~90 frames (cheap and fast)
    vfr_ratio = 0.0
    vfr_detected = False
    vfr_reason = ""
    if tbr_val > 0 and abs(fps_val - tbr_val) / max(fps_val, tbr_val) > 0.03:
        vfr_detected = True
        vfr_reason = f"平均帧率 ({fps_val:.3f} fps) 与流基准帧率 ({tbr_val:.3f} tbr) 差异较大"

    try:
        vp = subprocess.run(
            [
                ff,
                "-hide_banner",
                "-nostdin",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-an",
                "-frames:v",
                "90",
                "-vf",
                "vfrdet",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            creationflags=_CREATE_NO_WINDOW,
            timeout=20,
        )
        v_err = vp.stderr.decode("utf-8", errors="replace")
        vm = _VFR_RE.search(v_err)
        if vm:
            vfr_ratio = float(vm.group(1))
            min_d = int(vm.group(4)) if vm.group(4) is not None else None
            max_d = int(vm.group(5)) if vm.group(5) is not None else None
            # 1-tick container timestamp quantization (e.g. 16/17 ms for 60 fps or
            # 41/42 ms for 24000/1001 in MKV 1/1000 timebase) is CFR, not VFR.
            is_tick_jitter = min_d is not None and max_d is not None and (max_d - min_d) <= 1
            if vfr_ratio > 0.05 and not is_tick_jitter:
                vfr_detected = True
                vfr_reason = f"vfrdet 检出可变帧率比例 {vfr_ratio:.2f}（{vm.group(2)}/{vm.group(3)}）"
    except Exception:
        pass

    return {
        "path": str(path),
        "fps": out_fps,
        "fps_float": float(out_fps),
        "duration_sec": round(duration_sec, 4),
        "frame_count": frame_count,
        "vfr": vfr_detected,
        "vfr_ratio": round(vfr_ratio, 4),
        "vfr_reason": vfr_reason,
    }


def _decode_window_ffmpeg(
    video_path: Path,
    out_fps: Fraction,
    start_frame: int,
    count: int,
    width: int = _THUMB_W,
    height: int = _THUMB_H,
) -> list[np.ndarray]:
    """Decode only ``count`` RGB frames starting at ``start_frame`` via local FFmpeg."""
    if count <= 0:
        return []
    ff = _resolve_ffmpeg()
    start_frame = max(0, int(start_frame))
    # Seek 0.25 output frame before start_frame (when > 0) so .6f rounding-up
    # (e.g. 58/60 -> 0.966667) or 1 ms MKV timestamp quantization never drops
    # start_frame while still skipping start_frame - 1 cleanly.
    if start_frame > 0:
        seek_sec = max(0.0, float((Fraction(start_frame, 1) - Fraction(1, 4)) / out_fps))
    else:
        seek_sec = 0.0
    # Two-stage seek when > 2.5s for fast + frame-accurate positioning; direct output -ss for short clips
    if seek_sec > 2.5:
        coarse = round(max(0.0, seek_sec - 1.8), 6)
        fine = max(0.0, seek_sec - coarse)
        cmd = [
            ff,
            "-nostdin",
            "-v",
            "error",
            "-ss",
            f"{coarse:.6f}",
            "-i",
            str(video_path),
            "-ss",
            f"{fine:.6f}",
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-frames:v",
            str(count),
            "-vf",
            f"scale={width}:{height}",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ]
    else:
        cmd = [
            ff,
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(video_path),
            *(["-ss", f"{seek_sec:.6f}"] if seek_sec > 0.0 else []),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-frames:v",
            str(count),
            "-vf",
            f"scale={width}:{height}",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "-",
        ]
    proc = subprocess.run(cmd, capture_output=True, creationflags=_CREATE_NO_WINDOW, timeout=30)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg 窗口抽帧失败（F{start_frame}）：{err[:240]}")
    frame_bytes = width * height * 3
    raw = proc.stdout
    n = len(raw) // frame_bytes
    if n <= 0:
        return []
    arr = np.frombuffer(raw[: n * frame_bytes], dtype=np.uint8).reshape(n, height, width, 3)
    return [arr[i].copy() for i in range(n)]


# --------------------------------------------------------------------------- Core Frame Window Analysis
def _frame_diff(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.abs(a.astype(np.float32) - b.astype(np.float32)).mean())


def _verify_repeated_cut_frame(project, clip, out_fps, cut, frames, start, hits):
    """Check an apparent stray run against the first source frame of a hard cut."""
    if clip.get("effect", "cut") != "cut" or clip.get("speed", 1) != 1 or clip.get("scale", 100) != 100:
        return hits
    try:
        idx = int(clip["source"])
        if idx < 0:
            return hits
        source = project["media"]["videos"][idx]
        fps = _approx_fps_fraction(float(source["fps"]))
        repeats = round(out_fps / fps)
        if repeats < 2 or repeats > len(hits):
            return hits
        run = set(range(cut, cut + repeats))
        if not run.issubset(h["output_frame"] for h in hits if h["category"] == "stray_frame"):
            return hits
        # Only inspect a local, generated proxy. Missing or unverifiable media
        # must leave the original findings intact.
        path = Path(source["path"])
        if (not path.is_absolute() or path.anchor.startswith(("//", "\\\\"))
                or not re.fullmatch(r"[0-9a-f]{16}\.mp4", path.name)
                or not (path.parent / ".mad-cache").is_file() or not path.is_file()
                or path.resolve() != path):
            return hits
        first = _decode_window_ffmpeg(path, fps, int(clip["frame"]), 1)
        if first and all(_frame_diff(frames[f - start], first[0]) < 2.0 for f in run):
            return [h for h in hits if h["category"] != "stray_frame" or h["output_frame"] not in run]
    except (KeyError, IndexError, TypeError, ValueError, ArithmeticError, OSError, RuntimeError, subprocess.SubprocessError):
        pass
    return hits


def _blend_residual(x: np.ndarray, a: np.ndarray, b: np.ndarray) -> float:
    """Minimum mean absolute difference between frame ``x`` and convex blend ``(1-t)*a + t*b``, ``t in [0,1]``."""
    af = a.astype(np.float32)
    bf = b.astype(np.float32)
    xf = x.astype(np.float32)
    d = bf - af
    denom = float(np.sum(d * d))
    if denom < 1e-3:
        return float(np.abs(xf - af).mean())
    t = float(np.sum((xf - af) * d) / denom)
    t = max(0.0, min(1.0, t))
    proj = af + t * d
    return float(np.abs(xf - proj).mean())


def _is_black_frame(frame: np.ndarray) -> bool:
    f = frame.astype(np.float32)
    return float(f.mean()) < 10.0 and float(f.std()) < 12.0


def _is_white_frame(frame: np.ndarray) -> bool:
    f = frame.astype(np.float32)
    return float(f.mean()) > 245.0 and float(f.std()) < 12.0


def _is_smooth_black_fade(lumas: list[float], *, into_black: bool) -> bool:
    """Return True when luma ramps monotonically into or out of black rather than snapping."""
    if len(lumas) < 3:
        return False
    seq = lumas if into_black else list(reversed(lumas))
    steps = [prev_v - next_v for prev_v, next_v in zip(seq, seq[1:])]
    if any(step < -2.0 for step in steps):
        return False
    if max(steps) > 35.0:
        return False
    decreasing_steps = sum(1 for step in steps if step >= 2.0)
    has_intermediate_dim = any(8.0 <= v <= 45.0 for v in seq[1:-1])
    # A slow ramp can still be below 8 at the penultimate sample, e.g. 0,4,7,12.
    return decreasing_steps >= 2 and (has_intermediate_dim or decreasing_steps == len(steps) >= 3)


def analyze_boundary_window(
    frames: list[np.ndarray],
    start_frame: int,
    cut_frame: int,
    clip: dict[str, Any],
    prev_clip: dict[str, Any] | None,
    out_fps: float,
) -> list[dict[str, Any]]:
    """Analyze a small frame window around one cut boundary and return structured findings.

    Separates expected hard cuts, flash-white, fade-in/fade-out, and dissolves from
    anomalous black/white single frames, A->B->A->B flashbacks, and stray frame insertions.
    """
    n = len(frames)
    if n < 3:
        return []

    clip_id = str(clip.get("id") or "")
    effect = str(clip.get("effect") or "cut").strip().lower()
    prev_effect = str(prev_clip.get("effect") or "cut").strip().lower() if prev_clip else "cut"
    trans_in = int(clip.get("transition_in") or 0)
    trans_out = int(prev_clip.get("transition_out") or 0) if prev_clip else 0

    has_timeline_gap = bool(
        prev_clip is not None
        and (int(prev_clip.get("start", 0)) + max(1, int(prev_clip.get("length", 1))))
        < int(clip.get("start", 0))
    )
    expect_flash = effect == "flash"
    expect_fade_black = effect == "fade_in" or prev_effect == "fade_out"
    expect_dissolve = (not has_timeline_gap) and (effect == "dissolve" or trans_in > 0 or trans_out > 0)

    anchor_a = frames[0]
    anchor_b = frames[-1]
    ab_diff = _frame_diff(anchor_a, anchor_b)
    a_is_black = _is_black_frame(anchor_a)
    b_is_black = _is_black_frame(anchor_b)
    a_is_white = _is_white_frame(anchor_a)
    b_is_white = _is_white_frame(anchor_b)
    a_luma = float(anchor_a.mean())
    b_luma = float(anchor_b.mean())
    black_ref = np.zeros_like(anchor_a)
    white_ref = np.full_like(anchor_a, 255)

    findings: list[dict[str, Any]] = []
    flagged_indices: set[int] = set()

    def _emit(
        local_idx: int,
        category: str,
        basis: str,
        confidence: str,
        confidence_note: str,
    ) -> None:
        fn = start_frame + local_idx
        flagged_indices.add(local_idx)
        findings.append(
            {
                "clip_id": clip_id,
                "seconds": round(fn / out_fps, 4) if out_fps > 0 else 0.0,
                "output_frame": fn,
                "expected_cut_frame": cut_frame,
                "effect": effect,
                "category": category,
                "basis": basis,
                "confidence": confidence,  # "high" | "low"
                "confidence_note": confidence_note,
                "_window_local_idx": local_idx,
            }
        )

    # 1. Detect unexpected isolated black/white frames
    black_idxs = [i for i in range(1, n - 1) if _is_black_frame(frames[i])]
    white_idxs = [i for i in range(1, n - 1) if _is_white_frame(frames[i])]

    if black_idxs and not (a_is_black or b_is_black):
        if has_timeline_gap:
            # Intentional empty timeline gap before cut_frame is naturally black.
            black_idxs = [i for i in black_idxs if start_frame + i >= cut_frame]
        if not black_idxs:
            pass
        elif expect_fade_black:
            # Verify whether blackness is part of a smooth fade ramp rather than an abrupt 1-frame snap
            for i in black_idxs:
                prev_luma = float(frames[i - 1].mean())
                next_luma = float(frames[i + 1].mean())
                is_fade_out_ramp = prev_effect == "fade_out" and prev_luma < a_luma * 0.75
                is_fade_in_ramp = effect == "fade_in" and next_luma < b_luma * 0.75
                if prev_luma > 45.0 and next_luma > 45.0 and not (is_fade_out_ramp or is_fade_in_ramp):
                    _emit(
                        i,
                        "black_frame",
                        f"虽配置淡入/淡出，但 F{start_frame + i} 两侧画面均较亮（{prev_luma:.0f}/{next_luma:.0f}），疑似单帧黑场",
                        "low",
                        "淡入/淡出边界处的低置信提示，请目检拼图确认",
                    )
        else:
            # Group contiguous dark runs (1-2 frames = clear glitch)
            run_start = black_idxs[0]
            run_len = len(black_idxs)
            conf = "high" if run_len <= 2 else "low"
            note = "清晰黑帧闪入" if conf == "high" else "连续暗帧，低置信提示（可能是暗场镜头）"
            _emit(
                run_start,
                "black_frame",
                f"切点附近出现异常黑帧（F{start_frame + run_start}，连续 {run_len} 帧，亮度 {float(frames[run_start].mean()):.1f}）",
                conf,
                note,
            )

    if white_idxs and not (a_is_white or b_is_white):
        if not expect_flash:
            run_start = white_idxs[0]
            run_len = len(white_idxs)
            conf = "high" if run_len <= 2 else "low"
            note = "非 flash 效果却出现闪白帧" if conf == "high" else "连续高光白帧，低置信提示"
            _emit(
                run_start,
                "white_frame",
                f"非闪白效果切点出现异常白帧（F{start_frame + run_start}，连续 {run_len} 帧，亮度 {float(frames[run_start].mean()):.1f}）",
                conf,
                note,
            )

    # 2. Classify sequence into A / B / X to catch A->B->A->B flashbacks and stray frames
    if ab_diff < 18.0 and not (has_timeline_gap or expect_flash or expect_fade_black or expect_dissolve):
        # With similar anchors the A/B classifier cannot distinguish the two
        # sides. Check only isolated intrusions between matching still frames.
        for i in range(1, n - 1):
            if i in flagged_indices or _is_black_frame(frames[i]) or _is_white_frame(frames[i]):
                continue
            left, right = frames[i - 1], frames[i + 1]
            if (_frame_diff(left, right) < 6.0 and _frame_diff(left, anchor_a) < 12.0
                    and _frame_diff(right, anchor_b) < 12.0
                    and _blend_residual(frames[i], left, right) >= 20.0):
                _emit(i, "stray_frame", f"相同画面间夹入单帧异画面（F{start_frame + i}）",
                      "high", "检查静止段中是否混入其他镜头")
    elif ab_diff >= 18.0:
        labels: list[str] = []
        for f in frames:
            da = _frame_diff(f, anchor_a)
            db = _frame_diff(f, anchor_b)
            if da < 12.0 and da + 6.0 < db:
                labels.append("A")
            elif db < 12.0 and db + 6.0 < da:
                labels.append("B")
            else:
                labels.append("X")

        # Check for A -> ... -> B -> ... -> A -> ... -> B flashback
        first_b = next((i for i, lb in enumerate(labels) if lb == "B"), None)
        if first_b is not None:
            flashback_a = [
                i for i in range(first_b + 1, n - 1) if labels[i] == "A" and i not in flagged_indices
            ]
            if flashback_a:
                fb_i = flashback_a[0]
                seq_str = "".join(labels)
                _emit(
                    fb_i,
                    "flashback",
                    f"切入下一镜后短暂回闪上一镜（F{start_frame + fb_i}，窗口序列 {seq_str}）",
                    "high" if not expect_dissolve else "low",
                    "典型的 A→B→A→B 漏帧回闪" if not expect_dissolve else "叠化区间出现回退，低置信提示请复核",
                )

        # Check for stray single/double foreign frame X (not matching A, B, or linear blend of A & B)
        for i in range(1, n - 1):
            if i in flagged_indices or labels[i] != "X":
                continue
            if has_timeline_gap and start_frame + i < cut_frame and _is_black_frame(frames[i]):
                continue
            if expect_flash:
                if (
                    float(frames[i].mean()) > max(a_luma, b_luma) + 18.0
                    or _blend_residual(frames[i], white_ref, anchor_b) < 13.5
                    or _blend_residual(frames[i], anchor_a, white_ref) < 13.5
                ):
                    continue  # Expected white flash ramp
            if expect_fade_black:
                if (
                    float(frames[i].mean()) < min(a_luma, b_luma) - 12.0
                    or (effect == "fade_in" and _blend_residual(frames[i], black_ref, anchor_b) < 13.5)
                    or (prev_effect == "fade_out" and _blend_residual(frames[i], anchor_a, black_ref) < 13.5)
                ):
                    continue  # Expected black fade ramp

            res = _blend_residual(frames[i], anchor_a, anchor_b)
            if expect_dissolve and res >= 13.5:
                # During a multi-frame dissolve between moving clips, intermediate frames
                # follow smooth local motion even when anchors are ~20+ frames apart.
                # Require an actual local discontinuity before flagging a stray frame.
                if (
                    _blend_residual(frames[i], frames[i - 1], frames[i + 1]) < 10.0
                    and _frame_diff(frames[i], frames[i - 1]) < 20.0
                    and _frame_diff(frames[i], frames[i + 1]) < 20.0
                ):
                    continue
            if res >= 20.0:
                _emit(
                    i,
                    "stray_frame",
                    f"切点夹入与前后两镜及线性叠化均不符的异常帧（F{start_frame + i}，残差 {res:.1f}）",
                    "high",
                    "疑似第三镜头漏帧或编码切点残帧",
                )
            elif res >= 13.5 and not expect_dissolve:
                _emit(
                    i,
                    "stray_frame",
                    f"切点存在轻微异常过渡帧（F{start_frame + i}，残差 {res:.1f}）",
                    "low",
                    "低置信提示（可能是压缩伪影或快速运动模糊），建议目检",
                )

    return findings


def _render_finding_sheet(
    findings_with_strips: list[tuple[dict[str, Any], list[tuple[int, np.ndarray]]]],
    sheet_path: Path,
) -> int:
    """Render side-by-side frame strips around each finding; never overwrites an existing file."""
    if not findings_with_strips:
        return 0
    sheet_path.parent.mkdir(parents=True, exist_ok=True)
    max_cols = max(len(strip) for _, strip in findings_with_strips)
    cell_w = _THUMB_W + 8
    cell_h = _THUMB_H + 26
    header_h = 26
    row_h = header_h + cell_h + 6
    board_w = max(480, max_cols * cell_w + 16)
    board_h = len(findings_with_strips) * row_h + 12

    board = Image.new("RGB", (board_w, board_h), "#EEF5FF")
    draw = ImageDraw.Draw(board)
    try:
        font = ImageFont.truetype("msyh.ttc", 13)
        small = ImageFont.truetype("msyh.ttc", 11)
    except OSError:
        font = ImageFont.load_default()
        small = font

    for r_idx, (item, strip) in enumerate(findings_with_strips):
        y0 = 8 + r_idx * row_h
        title = (
            f"{item['clip_id']}  {item['seconds']:.3f}s  F{item['output_frame']}  "
            f"[{item['category']} / {item['confidence']}]  {item['basis']}"
        )
        draw.text((8, y0 + 3), title[:110], fill="#0F243C", font=font)
        for c_idx, (fn, frame) in enumerate(strip):
            x = 8 + c_idx * cell_w
            y = y0 + header_h
            im = Image.fromarray(frame).resize((_THUMB_W, _THUMB_H))
            board.paste(im, (x, y))
            is_hit = fn == item["output_frame"]
            border_c = "#C82828" if is_hit else "#B0C8E4"
            draw.rectangle([x, y, x + _THUMB_W - 1, y + _THUMB_H - 1], outline=border_c, width=3 if is_hit else 1)
            lbl = f"▶ F{fn}" if is_hit else f"F{fn}"
            draw.text((x + 4, y + _THUMB_H + 3), lbl, fill="#C82828" if is_hit else "#385472", font=small)

    with sheet_path.open("xb") as fh:
        board.save(fh, "PNG")
    return len(findings_with_strips)


def _load_project_dict(project: dict[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(project, dict):
        return project
    p = Path(project).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"找不到 MAD 工程文件：{p}")
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("MAD 工程 JSON 格式无效。")
    return data


def _extract_primary_clips(project: dict[str, Any]) -> list[dict[str, Any]]:
    tracks = project.get("tracks")
    if isinstance(tracks, dict) and isinstance(tracks.get("video"), list):
        visible = [tr for tr in tracks["video"] if isinstance(tr, dict) and not tr.get("muted") and tr.get("clips")]
        if visible:
            return sorted(
                [c for c in visible[0]["clips"] if isinstance(c, dict)],
                key=lambda c: int(c.get("start", 0)),
            )
    if isinstance(project.get("cuts"), list):
        legacy_clips = [
            {
                "id": f"c{i + 1:03d}",
                "start": int(c.get("start", 0)),
                "length": max(1, int(c.get("length", 1))),
                "effect": str(c.get("effect") or "cut"),
                "transition_in": int(c.get("transition_in", 0)),
                "transition_out": int(c.get("transition_out", 0)),
            }
            for i, c in enumerate(project["cuts"])
            if isinstance(c, dict)
        ]
        return sorted(legacy_clips, key=lambda c: int(c.get("start", 0)))
    return []


def inspect_transitions(
    project: dict[str, Any] | str | Path,
    video_path: str | Path | None = None,
    *,
    window: int = 4,
    sheet: str | Path | None = None,
    frame_reader: Callable[[int, int], list[np.ndarray]] | None = None,
    video_meta: dict[str, Any] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Inspect cut boundaries and tail of a rendered video against a MAD project timeline.

    Parameters
    ----------
    project:
        Read-only ``mad_project.json`` dict or path.
    video_path:
        Existing rendered video file path (optional when ``frame_reader`` and ``video_meta``
        are supplied for synthetic testing).
    window:
        Number of frames to inspect on each side of a cut boundary (default ``4``).
    sheet:
        Optional NEW PNG path to write side-by-side contact sheet for findings only.
        Never writes a file if there are zero findings; fails if path already exists.
    frame_reader:
        Optional callback ``(start_frame, count) -> list[np.ndarray]`` (RGB uint8).
    video_meta:
        Optional metadata dict ``{"fps": Fraction|float, "frame_count": int, "vfr": bool}``.
    progress:
        Optional progress callback ``(done, total, message)``.
    """
    proj = _load_project_dict(project)
    clips = _extract_primary_clips(proj)
    if not clips:
        raise ValueError("工程中未找到可检查的视频片段。")

    if sheet is not None and Path(sheet).exists():
        raise FileExistsError(f"拼图输出路径已存在，拒绝覆盖：{sheet}")

    proj_fps = project_fps_fraction(proj)
    if video_meta is not None:
        raw_fps = video_meta.get("fps", 60)
        out_fps = raw_fps if isinstance(raw_fps, Fraction) else _approx_fps_fraction(float(raw_fps))
        vinfo = {
            "path": str(video_path or ""),
            "fps": out_fps,
            "fps_float": float(out_fps),
            "duration_sec": float(video_meta.get("duration_sec") or (video_meta.get("frame_count", 0) / float(out_fps))),
            "frame_count": int(video_meta.get("frame_count") or 0),
            "vfr": bool(video_meta.get("vfr", False)),
            "vfr_ratio": float(video_meta.get("vfr_ratio", 0.0)),
            "vfr_reason": str(video_meta.get("vfr_reason") or ("视频为可变帧率 (VFR)" if video_meta.get("vfr") else "")),
        }
    else:
        if not video_path:
            raise ValueError("请提供已存在的视频路径。")
        vinfo = probe_video_info(video_path)
        out_fps = vinfo["fps"]

    def _read_frames(start_f: int, count: int) -> list[np.ndarray]:
        if frame_reader is not None:
            return frame_reader(start_f, count)
        assert video_path is not None
        return _decode_window_ffmpeg(Path(video_path).resolve(), out_fps, start_f, count)

    half_win = max(2, int(window))
    coverage_complete = not vinfo["vfr"]
    warnings: list[str] = []
    if vinfo["vfr"]:
        warnings.append(
            f"检测到不支持的可变帧率 (VFR)：{vinfo['vfr_reason'] or '流帧率不稳定'}，切点帧映射仅供参考，建议先转恒定帧率。"
        )

    findings: list[dict[str, Any]] = []
    sheet_entries: list[tuple[dict[str, Any], list[tuple[int, np.ndarray]]]] = []

    # Opening (head) check on clips[0] when timeline starts at frame 0 without fade_in
    first_clip = clips[0]
    first_start_tl = int(first_clip.get("start", 0))
    first_end_tl = first_start_tl + max(1, int(first_clip.get("length", 1)))
    _, first_end_out = map_timeline_frame_to_output(first_end_tl, proj_fps, out_fps)
    actual_frames = vinfo["frame_count"]
    if (
        first_start_tl == 0
        and str(first_clip.get("effect") or "cut").strip().lower() != "fade_in"
        and int(first_clip.get("transition_in") or 0) <= 0
    ):
        head_req = min(4, max(0, first_end_out))
        if actual_frames > 0:
            head_req = min(head_req, actual_frames)
        if head_req >= 2:
            head_frames = _read_frames(0, head_req)
            if len(head_frames) < 2:
                coverage_complete = False
                warnings.append(
                    f"片头 {first_clip.get('id', '')} 抽帧窗口不足（仅 {len(head_frames)} 帧），未能核验首帧画面。"
                )
            elif _is_black_frame(head_frames[0]) and not _is_black_frame(head_frames[-1]):
                head_lumas = [float(f.mean()) for f in head_frames]
                if not _is_smooth_black_fade(head_lumas, into_black=False):
                    hit = {
                        "clip_id": str(first_clip.get("id") or ""),
                        "seconds": 0.0,
                        "output_frame": 0,
                        "expected_cut_frame": 0,
                        "effect": str(first_clip.get("effect") or "cut"),
                        "category": "black_frame",
                        "basis": f"非淡入片头首帧 F0 突现黑帧（亮度 {head_lumas[0]:.1f}，后续画面亮度 {head_lumas[-1]:.1f}）",
                        "confidence": "high",
                        "confidence_note": "疑似片头补黑或首帧偏移异常",
                    }
                    findings.append(hit)
                    if sheet is not None:
                        sheet_entries.append((hit, [(k, f) for k, f in enumerate(head_frames)]))
        elif actual_frames > 0:
            coverage_complete = False
            warnings.append(
                f"片头 {first_clip.get('id', '')} 可用核验帧不足（仅 {head_req} 帧），未能核验首帧画面。"
            )

    # Check every cut boundary clip[i] (i >= 1)
    boundaries: list[tuple[dict[str, Any], dict[str, Any], float, int, int, int, int]] = []
    for i in range(1, len(clips)):
        prev_c = clips[i - 1]
        curr_c = clips[i]
        _, prev_start_out = map_timeline_frame_to_output(int(prev_c["start"]), proj_fps, out_fps)
        cut_sec, cut_out_f = map_timeline_frame_to_output(int(curr_c["start"]), proj_fps, out_fps)
        curr_end_tl = int(curr_c["start"]) + max(1, int(curr_c.get("length", 1)))
        _, curr_end_out = map_timeline_frame_to_output(curr_end_tl, proj_fps, out_fps)
        trans_out_f = _dissolve_output_frames(prev_c, curr_c, proj_fps, out_fps)
        boundaries.append((prev_c, curr_c, cut_sec, cut_out_f, prev_start_out, curr_end_out, trans_out_f))

    checked_boundaries = 0
    total_checks = len(boundaries) + 1  # +1 for tail check
    for idx, (prev_c, curr_c, _cut_sec, cut_out_f, prev_start_out, curr_end_out, trans_out_f) in enumerate(boundaries):
        if progress:
            progress(idx, total_checks, f"检查切点 {curr_c.get('id', '')} (F{cut_out_f})")
        # Clamp window within adjacent clips so short clips never bleed into clips[i-2]/clips[i+1],
        # while expanding dissolve windows to cover both dissolve start and dissolve end.
        req_start = max(0, prev_start_out, cut_out_f - half_win)
        req_end = cut_out_f + trans_out_f + half_win
        if curr_end_out > cut_out_f:
            req_end = min(req_end, curr_end_out - 1)
        w_start = req_start
        w_end = req_end
        if actual_frames > 0:
            w_end = min(w_end, actual_frames - 1)
        w_count = w_end - w_start + 1
        min_needed_end = cut_out_f + trans_out_f
        if w_count < 3 or w_start >= cut_out_f or w_end < min_needed_end:
            warnings.append(
                f"切点 {curr_c.get('id', '')} (F{cut_out_f}) 有效采样窗口不足"
                f"（需覆盖 F{req_start}–F{max(req_end, min_needed_end)}，可用仅 {max(0, w_count)} 帧），"
                "未纳入自动判定，请人工复核。"
            )
            continue
        frames = _read_frames(w_start, w_count)
        actual_end = w_start + len(frames) - 1
        if len(frames) < 3 or w_start >= cut_out_f or actual_end < min_needed_end:
            warnings.append(
                f"切点 {curr_c.get('id', '')} (F{cut_out_f}) 实际解码窗口不足"
                f"（请求 F{w_start}–F{w_end} 共 {w_count} 帧，仅解得 {len(frames)} 帧），"
                "未纳入自动判定，请人工复核。"
            )
            continue
        checked_boundaries += 1
        hits = analyze_boundary_window(frames, w_start, cut_out_f, curr_c, prev_c, float(out_fps))
        if hits and frame_reader is None and not trans_out_f and not vinfo["vfr"]:
            hits = _verify_repeated_cut_frame(proj, curr_c, out_fps, cut_out_f, frames, w_start, hits)
        for hit in hits:
            local_i = hit.pop("_window_local_idx")
            findings.append(hit)
            if sheet is not None:
                lo = max(0, local_i - 2)
                hi = min(len(frames), local_i + 3)
                strip = [(w_start + k, frames[k]) for k in range(lo, hi)]
                sheet_entries.append((hit, strip))

    # Tail check: expected ending frame vs actual video length + unexpected black tail frame
    last_clip = clips[-1]
    end_tl = int(last_clip["start"]) + max(1, int(last_clip.get("length", 1)))
    end_sec, expected_total = map_timeline_frame_to_output(end_tl, proj_fps, out_fps)
    if progress:
        progress(len(boundaries), total_checks, f"检查片尾 {last_clip.get('id', '')}")

    tol_frames = max(2, int(round(0.08 * float(out_fps))))
    last_effect = str(last_clip.get("effect") or "cut").strip().lower()
    last_expect_fade_out = last_effect == "fade_out" or int(last_clip.get("transition_out") or 0) > 0
    if actual_frames <= 0:
        coverage_complete = False
        warnings.append(
            f"未能读取视频总帧数（预期 {expected_total} 帧），片尾完整性与末帧黑场未完成自动核验。"
        )
    elif actual_frames < expected_total - tol_frames:
        short_by = expected_total - actual_frames
        hit = {
            "clip_id": str(last_clip.get("id") or ""),
            "seconds": round(actual_frames / float(out_fps), 4),
            "output_frame": max(0, actual_frames - 1),
            "expected_cut_frame": expected_total,
            "effect": str(last_clip.get("effect") or "cut"),
            "category": "short_tail",
            "basis": f"视频提前结束：预期共 {expected_total} 帧 ({end_sec:.3f}s)，实际约 {actual_frames} 帧（缺少约 {short_by} 帧）",
            "confidence": "high",
            "confidence_note": "成片尾段可能被截断或帧率换算丢失尾部",
        }
        findings.append(hit)
        if sheet is not None and actual_frames > 0:
            t_start = max(0, actual_frames - 5)
            t_frames = _read_frames(t_start, min(5, actual_frames))
            if t_frames:
                sheet_entries.append((hit, [(t_start + k, f) for k, f in enumerate(t_frames)]))
    else:
        if actual_frames > expected_total + tol_frames:
            warnings.append(
                f"视频总帧数（约 {actual_frames} 帧）多于末片段终点（预期 {expected_total} 帧），"
                "可能含片尾字幕延展或额外补帧，请人工复核片尾。"
            )
        if not last_expect_fade_out:
            _, last_start_out = map_timeline_frame_to_output(int(last_clip["start"]), proj_fps, out_fps)
            tail_start = max(0, last_start_out, actual_frames - 4)
            tail_req = actual_frames - tail_start
            if tail_req < 2:
                coverage_complete = False
                warnings.append(
                    f"片尾 {last_clip.get('id', '')} 可用核验帧不足（仅 {tail_req} 帧），未能核验末帧黑场。"
                )
            else:
                tail_frames = _read_frames(tail_start, tail_req)
                if len(tail_frames) < tail_req:
                    coverage_complete = False
                    warnings.append(
                        f"片尾 {last_clip.get('id', '')} 抽帧窗口不足（仅解得 {len(tail_frames)} 帧），未能核验末帧黑场。"
                    )
                elif _is_black_frame(tail_frames[-1]) and not _is_black_frame(tail_frames[0]):
                    tail_lumas = [float(f.mean()) for f in tail_frames]
                    if not _is_smooth_black_fade(tail_lumas, into_black=True):
                        fn = tail_start + len(tail_frames) - 1
                        hit = {
                            "clip_id": str(last_clip.get("id") or ""),
                            "seconds": round(fn / float(out_fps), 4),
                            "output_frame": fn,
                            "expected_cut_frame": expected_total,
                            "effect": str(last_clip.get("effect") or "cut"),
                            "category": "black_frame",
                            "basis": f"非淡出片尾末帧 F{fn} 突变为黑帧（亮度 {tail_lumas[-1]:.1f}）",
                            "confidence": "high",
                            "confidence_note": "疑似片尾补黑或编码尾帧异常",
                        }
                        findings.append(hit)
                        if sheet is not None:
                            sheet_entries.append((hit, [(tail_start + k, f) for k, f in enumerate(tail_frames)]))

    sheet_written = ""
    if sheet is not None and sheet_entries:
        sheet_p = Path(sheet).resolve()
        _render_finding_sheet(sheet_entries, sheet_p)
        sheet_written = str(sheet_p)

    return {
        "video": vinfo["path"],
        "project_fps": f"{proj_fps.numerator}/{proj_fps.denominator}",
        "output_fps": f"{out_fps.numerator}/{out_fps.denominator}",
        "output_fps_float": round(float(out_fps), 4),
        "video_frames": actual_frames,
        "expected_frames": expected_total,
        "vfr": vinfo["vfr"],
        "warnings": warnings,
        "checked_boundaries": checked_boundaries,
        "coverage_complete": coverage_complete and checked_boundaries == len(boundaries),
        "finding_count": len(findings),
        "findings": findings,
        "sheet": sheet_written,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="歌紡ぎ · 合成视频转场与闪帧验收（只读检查，不修改工程或视频）"
    )
    parser.add_argument("project", type=Path, help="mad_project.json 路径")
    parser.add_argument("video", type=Path, help="已导出的视频文件路径")
    parser.add_argument("--window", type=int, default=4, help="每个切点前后各抽查的输出帧数（默认 4）")
    parser.add_argument("--sheet", type=Path, default=None, help="可选：疑点前后帧并排拼图 PNG 路径（新文件；无疑点不生成）")
    parser.add_argument("--output", type=Path, default=None, help="可选：将 JSON 报告另存至新文件")
    args = parser.parse_args(argv)

    try:
        if args.output is not None and args.output.exists():
            raise FileExistsError(f"报告输出路径已存在，拒绝覆盖：{args.output}")
        report = inspect_transitions(
            args.project,
            args.video,
            window=args.window,
            sheet=args.sheet,
            progress=lambda i, n, msg: print(f"[{i + 1}/{n}] {msg}", file=sys.stderr),
        )
        payload = json.dumps(report, ensure_ascii=False, indent=2)
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as fh:
                fh.write(payload + "\n")
        print(payload)
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
