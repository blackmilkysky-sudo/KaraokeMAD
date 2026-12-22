"""Verify background survival in an actual Adobe merged render, not an AEP."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import subprocess

from imageio_ffmpeg import get_ffmpeg_exe
import numpy as np


_SIZE = (192, 108)
_DEFAULT_ZONE = (.04, .62, .96, .97)


def _zone_mask(shape, zone):
    if (len(zone) != 4 or not all(math.isfinite(x) and 0 <= x <= 1 for x in zone)
            or zone[0] >= zone[2] or zone[1] >= zone[3]):
        raise ValueError("字幕区域须为 4 个 0 到 1 的横纵比例（左、上、右、下）。")
    h, w = shape[:2]
    x0, y0, x1, y1 = zone
    y, x = np.ogrid[:h, :w]
    inside = (x / w >= x0) & (x / w < x1) & (y / h >= y0) & (y / h < y1)
    if not inside.any() or inside.mean() >= .9:
        raise ValueError("字幕区域太小，或留下的背景比对区域不足 10%。")
    return inside


def _sample_frame(path, seconds):
    w, h = _SIZE
    cmd = [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-v", "error",
           "-ss", f"{seconds:.6f}", "-i", str(path), "-an", "-sn",
           "-frames:v", "1", "-vf", f"scale={w}:{h}", "-pix_fmt", "rgb24",
           "-c:v", "rawvideo", "-threads", "1", "-f", "rawvideo", "-"]
    p = subprocess.run(cmd, capture_output=True, timeout=35,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if p.returncode or len(p.stdout) != w * h * 3:
        raise ValueError(f"{Path(path).name} 在 {seconds:.3f} 秒无法解码一帧。")
    return np.frombuffer(p.stdout, np.uint8).reshape(h, w, 3)


def compare_frames(background, composite, *, zone=_DEFAULT_ZONE):
    """Compare one pair. A dark reference cannot be a positive witness."""
    if (background.shape != composite.shape or len(background.shape) != 3 or
            background.shape[2] != 3 or not background.size):
        raise ValueError("对照与合成帧须有相同非空 RGB 尺寸。")
    text = _zone_mask(background.shape, zone)
    outside = ~text
    a = np.asarray(background, dtype=np.int16)
    b = np.asarray(composite, dtype=np.int16)
    diff = np.abs(a - b)
    ref_visible = float((a[outside].max(axis=1) >= 16).mean())
    out_visible = float((b[outside].max(axis=1) >= 16).mean())
    mean_error = float(diff[outside].mean())
    text_delta = float((diff[text].max(axis=1) >= 24).mean())
    if ref_visible < .1:
        state = "inconclusive_dark_reference"
    elif out_visible <= ref_visible * .08:
        state = "background_blackout"
    elif mean_error > 12:
        state = "background_mismatch"
    else:
        state = "background_preserved"
    return {
        "state": state, "reference_visible_fraction": round(ref_visible, 5),
        "composite_visible_fraction": round(out_visible, 5),
        "background_mean_rgb_error": round(mean_error, 4),
        "subtitle_zone_changed_fraction": round(text_delta, 5),
    }


def inspect_render(background, composite, times, *, zone=_DEFAULT_ZONE):
    """Use the normal rendered files and matching timeline-relative times."""
    background, composite = Path(background).resolve(strict=True), Path(composite).resolve(strict=True)
    samples = sorted(set(float(t) for t in times))
    if not samples or len(samples) > 60 or any(not math.isfinite(t) or t < 0 for t in samples):
        raise ValueError("至少提供 1 个非负时间点，最多 60 个。")
    _zone_mask((_SIZE[1], _SIZE[0], 3), zone)
    checks = []
    for t in samples:
        try:
            a = _sample_frame(background, t)
            b = _sample_frame(composite, t)
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            checks.append({"time_sec": t, "state": "sample_unavailable", "error": str(exc)})
            continue
        checks.append({"time_sec": t, **compare_frames(a, b, zone=zone)})
    states = {r["state"] for r in checks}
    if states & {"background_blackout", "background_mismatch"}:
        status = "failed"
    elif states != {"background_preserved"} or max(r.get("subtitle_zone_changed_fraction", 0) for r in checks) < .003:
        status = "needs_review"
    else:
        status = "passed_sampled"
    return {"schema": "utatsumugi.ae_composite_check.v1", "status": status,
            "background": str(background), "composite": str(composite),
            "subtitle_zone": list(zone), "samples": checks,
            "notes": "仅比较采样时间；背景须同帧且色彩一致。字幕区变化不是可读性或全曲验收。"
                     "参考帧过暗、未解码或字幕区无变化时不得自动通过。"}


def main(argv=None):
    cli = argparse.ArgumentParser(description="检测 AE 合并短样明明有字幕却丢底图的情况")
    cli.add_argument("background", type=Path, help="相同时间轴、无字幕的对照成片")
    cli.add_argument("composite", type=Path, help="Adobe 实际渲染的合并成片")
    cli.add_argument("--at", type=float, action="append", required=True, help="秒；可重复")
    cli.add_argument("--zone", nargs=4, type=float, default=_DEFAULT_ZONE, metavar=("L", "T", "R", "B"))
    cli.add_argument("--output", type=Path, help="可选，新建 JSON 报告；不覆盖")
    args = cli.parse_args(argv)
    try:
        result = inspect_render(args.background, args.composite, args.at, zone=tuple(args.zone))
        payload = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        if args.output is not None:
            with args.output.open("x", encoding="utf-8") as f:
                f.write(payload)
    except (OSError, ValueError) as exc:
        cli.exit(2, f"{exc}\n")
    print(payload, end="")
    return {"passed_sampled": 0, "failed": 1, "needs_review": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
