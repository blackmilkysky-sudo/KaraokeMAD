"""Actual pixel checks for native Nico overlays and libass-rendered ASS subtitles.

Complements Step 5 width estimation by rendering single 1920x1080 frames at active
subtitle timestamps via local FFmpeg/libass (never encodes full-song video, never alters
the original ASS file):
- Dual-background matting (pure black + pure white) recovers exact pixel coverage alpha,
  catching both white text and dark outlines/shadows.
- Inspects body (正文), upper kana (上方假名), and lower romaji (下方罗马音) bounds.
- Flags: ``edge_touch`` (with explicit note that off-canvas overflow pixels are invisible
  and cannot be precisely measured), ``safe_area_exceed``, ``no_visible_glyph``, and
  ``collision`` (suspected inter-line / inter-layer pixel overlap).
- Supports ``--margin``, ``--max-samples``, and optional ``--sheet`` (findings only,
  never overwrites existing files). Reports checked vs uncovered counts and reasons.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import layout

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_ASS_TIME_RE = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2})(?:\.(\d{1,3}))?$")
_TAG_BLOCK_RE = re.compile(r"\{[^}]*\}")
_FN_OVERRIDE_RE = re.compile(r"\\fn([^\\}]+)")
_HARD_BREAK_RE = re.compile(r"\\[Nn]")
_CANVAS_W = 1920
_CANVAS_H = 1080
_ALPHA_THRESHOLD = 14


def _resolve_ffmpeg() -> str:
    import workflow_state as ws

    return ws.resolve_ffmpeg(required=True)


def parse_ass_time(text: str) -> float:
    m = _ASS_TIME_RE.fullmatch((text or "").strip())
    if not m:
        raise ValueError(f"无效的 ASS 时间戳：{text!r}")
    h, mn, sc = int(m.group(1)), int(m.group(2)), int(m.group(3))
    frac_str = m.group(4) or "0"
    frac = int(frac_str) / (10 ** len(frac_str))
    return h * 3600.0 + mn * 60.0 + sc + frac


def strip_ass_tags(text: str) -> str:
    no_tags = _TAG_BLOCK_RE.sub("", text or "")
    return _HARD_BREAK_RE.sub(" ", no_tags)


def _classify_role(style_name: str) -> str:
    low = (style_name or "").strip().lower()
    if low == "kana" or "ruby" in low or "kana" in low:
        return "kana"
    if low == "romaji" or "roma" in low:
        return "romaji"
    return "body"


@dataclass
class AssDialogue:
    event_index: int
    line_number: int
    layer: int
    start: float
    end: float
    style: str
    role: str
    raw_line: str
    raw_text: str
    plain_text: str


@dataclass
class ParsedAss:
    play_res_x: int
    play_res_y: int
    header_lines: list[str]
    events_header_line: str
    dialogues: list[AssDialogue]
    fonts: list[str]


def parse_ass_file(ass_path: str | Path) -> ParsedAss:
    """Parse an ASS file read-only into PlayRes, style fonts, and Dialogue events."""
    p = Path(ass_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"找不到 ASS 字幕文件：{p}")
    text = p.read_text(encoding="utf-8-sig")
    raw_lines = text.splitlines()

    play_x, play_y = _CANVAS_W, _CANVAS_H
    header_lines: list[str] = []
    events_header_line = "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"
    dialogues: list[AssDialogue] = []
    fonts_seen: list[str] = []
    fonts_set: set[str] = set()

    def _remember_font(fname: str) -> None:
        cleaned = fname.strip().lstrip("@")
        if cleaned and cleaned not in fonts_set:
            fonts_set.add(cleaned)
            fonts_seen.append(cleaned)

    in_events = False
    in_styles = False
    for line_no, raw in enumerate(raw_lines, 1):
        stripped = raw.strip()
        low = stripped.lower()
        if low.startswith("[events]"):
            in_events = True
            in_styles = False
            header_lines.append(raw)
            continue
        if low.startswith("[v4+ styles]") or low.startswith("[v4 styles]"):
            in_styles = True
            in_events = False
            header_lines.append(raw)
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_events = False
            in_styles = False
            header_lines.append(raw)
            continue

        if not in_events:
            header_lines.append(raw)
            if low.startswith("playresx:"):
                try:
                    val = int(stripped.split(":", 1)[1].strip())
                    if val > 0:
                        play_x = val
                except ValueError:
                    pass
            elif low.startswith("playresy:"):
                try:
                    val = int(stripped.split(":", 1)[1].strip())
                    if val > 0:
                        play_y = val
                except ValueError:
                    pass
            elif in_styles and low.startswith("style:"):
                parts = stripped.split(":", 1)[1].split(",")
                if len(parts) >= 2:
                    _remember_font(parts[1])
        else:
            if low.startswith("format:"):
                events_header_line = raw
                continue
            if low.startswith("dialogue:"):
                body = stripped.split(":", 1)[1].lstrip()
                fields = body.split(",", 9)
                if len(fields) < 10:
                    continue
                try:
                    layer = int(fields[0].strip())
                    s_sec = parse_ass_time(fields[1])
                    e_sec = parse_ass_time(fields[2])
                except ValueError:
                    continue
                style = fields[3].strip()
                raw_txt = fields[9]
                for m in _FN_OVERRIDE_RE.finditer(raw_txt):
                    _remember_font(m.group(1))
                dialogues.append(
                    AssDialogue(
                        event_index=len(dialogues),
                        line_number=line_no,
                        layer=layer,
                        start=s_sec,
                        end=e_sec,
                        style=style,
                        role=_classify_role(style),
                        raw_line=raw,
                        raw_text=raw_txt,
                        plain_text=strip_ass_tags(raw_txt),
                    )
                )

    return ParsedAss(
        play_res_x=play_x,
        play_res_y=play_y,
        header_lines=header_lines,
        events_header_line=events_header_line,
        dialogues=dialogues,
        fonts=fonts_seen,
    )


def _write_subset_ass(parsed: ParsedAss, dialogues: list[AssDialogue], dest: Path) -> None:
    lines = list(parsed.header_lines)
    if not any(l.strip().lower().startswith("[events]") for l in lines):
        lines.append("[Events]")
    lines.append(parsed.events_header_line)
    for d in dialogues:
        lines.append(d.raw_line)
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _render_dual_bg_mask(
    ass_file_in_cwd: str,
    cwd: Path,
    seconds: float,
    width: int = _CANVAS_W,
    height: int = _CANVAS_H,
) -> tuple[np.ndarray, np.ndarray]:
    """Render one frame at ``seconds`` onto pure black & pure white via libass.

    Returns ``(coverage_mask_bool_HxW, black_bg_rgb_HxWx3)``.
    Exact alpha recovery: ``alpha_255 = 255 - (C_white - C_black)``.
    """
    ff = _resolve_ffmpeg()
    ms = max(0, int(round(float(seconds) * 1000.0)))
    fc = (
        f"[0:v]format=rgb24,settb=1/1000,setpts=PTS+{ms},ass={ass_file_in_cwd},setpts=PTS-STARTPTS[b];"
        f"[1:v]format=rgb24,settb=1/1000,setpts=PTS+{ms},ass={ass_file_in_cwd},setpts=PTS-STARTPTS[w];"
        "[b][w]concat=n=2:v=1:a=0"
    )
    cmd = [
        ff,
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c=0x000000:s={width}x{height}:r=1:d=1",
        "-f",
        "lavfi",
        "-i",
        f"color=c=0xFFFFFF:s={width}x{height}:r=1:d=1",
        "-filter_complex",
        fc,
        "-frames:v",
        "2",
        "-pix_fmt",
        "rgb24",
        "-f",
        "rawvideo",
        "-",
    ]
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, creationflags=_CREATE_NO_WINDOW, timeout=30)
    expected = width * height * 3 * 2
    if proc.returncode != 0 or len(proc.stdout) != expected:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg/libass 渲染失败（{seconds:.3f}s）：{err[:260]}")
    arr = np.frombuffer(proc.stdout, dtype=np.uint8).reshape(2, height, width, 3)
    black, white = arr[0], arr[1]
    bg_diff = np.clip(white.astype(np.int16) - black.astype(np.int16), 0, 255)
    alpha_est = (255 - bg_diff).max(axis=2)
    mask = alpha_est > _ALPHA_THRESHOLD
    return mask, black.copy()


def _mask_bbox(mask: np.ndarray) -> dict[str, int] | None:
    ys, xs = np.where(mask)
    if len(xs) == 0:
        return None
    x0, x1 = int(xs.min()), int(xs.max())
    y0, y1 = int(ys.min()), int(ys.max())
    return {
        "left": x0,
        "top": y0,
        "right": x1,
        "bottom": y1,
        "width": x1 - x0 + 1,
        "height": y1 - y0 + 1,
        "pixels": int(len(xs)),
    }


def _select_sample_times(dialogues: list[AssDialogue], max_samples: int) -> tuple[list[tuple[float, list[AssDialogue]]], int, str]:
    """Build candidate active subtitle timestamps and apply uniform + widest-line sampling cap."""
    valid = [d for d in dialogues if d.end > d.start + 1e-4]
    if not valid:
        return [], 0, ""

    # Collect candidate timestamps: midpoints of every body event + midpoints of any overlap intervals
    raw_times: list[float] = []
    body_events = [d for d in valid if d.role == "body"]
    seed_events = body_events if body_events else valid
    for d in seed_events:
        raw_times.append(round((d.start + d.end) * 0.5, 3))

    # Also add midpoints of simultaneous body overlaps (to guarantee collision checks!)
    sorted_body = sorted(body_events, key=lambda d: (d.start, d.end))
    for i in range(len(sorted_body)):
        for j in range(i + 1, len(sorted_body)):
            ov_s = max(sorted_body[i].start, sorted_body[j].start)
            ov_e = min(sorted_body[i].end, sorted_body[j].end)
            if ov_e > ov_s + 0.05:
                raw_times.append(round((ov_s + ov_e) * 0.5, 3))

    # Deduplicate close timestamps within 40ms
    raw_times.sort()
    dedup_times: list[float] = []
    for t in raw_times:
        if not dedup_times or t - dedup_times[-1] >= 0.04:
            dedup_times.append(t)

    candidates: list[tuple[float, list[AssDialogue]]] = []
    for t in dedup_times:
        active = [d for d in valid if d.start <= t < d.end]
        if active:
            candidates.append((t, active))

    total = len(candidates)
    if total <= max_samples:
        return candidates, 0, ""

    # Prioritize: first, last, top longest-text events, plus evenly spaced coverage
    chosen_idx: set[int] = {0, total - 1}
    # Add top 25% of budget by max plain text length
    by_len = sorted(
        range(total),
        key=lambda i: max((len(d.plain_text) for d in candidates[i][1]), default=0),
        reverse=True,
    )
    for idx in by_len[: max(1, max_samples // 4)]:
        if len(chosen_idx) < max_samples:
            chosen_idx.add(idx)
    # Fill remaining evenly across timeline
    if len(chosen_idx) < max_samples:
        step = (total - 1) / max(1, max_samples - 1)
        for k in range(max_samples):
            idx = int(round(k * step))
            if len(chosen_idx) < max_samples:
                chosen_idx.add(min(total - 1, idx))
    # Backfill linearly if rounding collided
    for idx in range(total):
        if len(chosen_idx) >= max_samples:
            break
        chosen_idx.add(idx)

    selected = [candidates[i] for i in sorted(chosen_idx)]
    uncovered = total - len(selected)
    reason = f"候选时间点共 {total} 处，超过采样上限 max_samples={max_samples}，已优先覆盖首尾与最长句并均匀抽样，其余 {uncovered} 处未抽检"
    return selected, uncovered, reason


def _render_subtitle_sheet(
    sheet_items: list[tuple[dict[str, Any], np.ndarray, int, int]],
    sheet_path: Path,
) -> int:
    if not sheet_items:
        return 0
    sheet_path.parent.mkdir(parents=True, exist_ok=True)
    tw, th = 640, 360
    scale_x = tw / _CANVAS_W
    scale_y = th / _CANVAS_H
    cols = min(2, len(sheet_items))
    rows = (len(sheet_items) + cols - 1) // cols
    cell_w = tw + 16
    cell_h = th + 42
    board = Image.new("RGB", (cols * cell_w + 16, rows * cell_h + 16), "#EEF5FF")
    draw = ImageDraw.Draw(board)
    try:
        font = ImageFont.truetype("msyh.ttc", 13)
    except OSError:
        font = ImageFont.load_default()

    for idx, (finding, black_frame, mx, my) in enumerate(sheet_items):
        cx = 8 + (idx % cols) * cell_w
        cy = 8 + (idx // cols) * cell_h
        im = Image.fromarray(black_frame).resize((tw, th), Image.Resampling.BILINEAR)
        board.paste(im, (cx, cy))
        # Draw safe-area box in blue
        sx0, sy0 = cx + int(round(mx * scale_x)), cy + int(round(my * scale_y))
        sx1, sy1 = cx + int(round((_CANVAS_W - mx) * scale_x)), cy + int(round((_CANVAS_H - my) * scale_y))
        draw.rectangle([sx0, sy0, sx1, sy1], outline="#52CDFF", width=1)
        # Draw finding bbox in red/amber
        bbox = finding.get("bbox")
        if isinstance(bbox, dict):
            bx0 = cx + int(round(bbox["left"] * scale_x))
            by0 = cy + int(round(bbox["top"] * scale_y))
            bx1 = cx + int(round(bbox["right"] * scale_x))
            by1 = cy + int(round(bbox["bottom"] * scale_y))
            col = "#E11D48" if finding["code"] in ("edge_touch", "collision") else "#F59E0B"
            draw.rectangle([bx0, by0, bx1, by1], outline=col, width=2)
        caption = f"{finding['seconds']:.2f}s  [{finding['code']}]  {finding['role']}  {finding['message']}"
        draw.text((cx + 2, cy + th + 6), caption[:78], fill="#0F243C", font=font)

    with sheet_path.open("xb") as fh:
        board.save(fh, "PNG")
    return len(sheet_items)


def _nico_rgba(image):
    # The compositor uses RGBA8888 (premultiplied for plates). The owning
    # QImage must stay alive while its array view is in use.
    return np.frombuffer(image.constBits(), np.uint8).reshape(image.height(), image.width(), 4)


def _nico_line_visible(plate, frame, sec):
    """A visible neighbour or countdown must not hide a dropped lyric line."""
    left, top = plate.canvas_x, plate.canvas_y
    x0, y0 = max(0, -left), max(0, -top)
    x1 = min(plate.before_plate.width(), frame.shape[1] - left)
    y1 = min(plate.before_plate.height(), frame.shape[0] - top)
    if x0 >= x1 or y0 >= y1:
        return False
    split = round(plate.wipe_x(sec))
    for image, lo, hi in ((plate.after_plate, x0, min(x1, split)),
                          (plate.before_plate, max(x0, split), x1)):
        if hi <= lo:
            continue
        expected = _nico_rgba(image)[y0:y1, lo:hi, 3]
        actual = frame[top+y0:top+y1, left+lo:left+hi, 3]
        if np.any((expected >= 8) & (actual >= 8)):
            return True
    return False


def inspect_nico(text, config, video="", roles=None, max_samples=16):
    """Check every native plate and compare sampled preview and export pixels."""
    import nico_renderer as nr
    missing = {}
    glyph_cache = {}

    def check_glyphs(number, font, value):
        # Look at shaped runs so Qt's actual fallback fonts count as coverage.
        key = font.key(), value
        if key not in glyph_cache:
            layout = nr.QtGui.QTextLayout(value, font)
            layout.beginLayout()
            layout.createLine()
            layout.endLayout()
            runs = layout.glyphRuns()
            glyph_cache[key] = bool(runs) and all(0 not in run.glyphIndexes() for run in runs)
        if not glyph_cache[key]:
            missing.setdefault(number, set()).add(value)

    info = nr.probe_video_stream(video) if video else dict(width=1920, height=1080, duration=None)
    width, height = info["width"], info["height"]
    comp = nr.NicoFrameCompositor(text, config, width=width, height=height,
                                  singer_roles=roles, glyph_check=check_glyphs)
    plates = comp.plates
    if not plates or width != comp.width or height != comp.height:
        raise ValueError("没有可检查的 Nico 字幕，或画布尺寸过小。")
    findings = []
    if config.cue_font_file and not comp.cue_font_family:
        findings.append(dict(code="missing_cue_font", message="提示点字体缺失或不可用，请重新选择字体。"))
    preset = config.active_preset
    families = {name.casefold() for name in nr.QtGui.QFontDatabase.families()}
    tiers = [("正文", preset.main_font)]
    if config.reading in ("kana", "both"):
        tiers.append(("注音", preset.ruby_font))
    if config.reading in ("romaji", "both"):
        tiers.append(("罗马音", preset.romaji_font))
    for label, font in tiers:
        name = font.font_name.strip()
        if name and name.casefold() not in families and not layout._find_font(name, font.face_name, 64):
            comp.notes.append(f"{label}字体「{name}」未找到，已使用回退字体，请核对字形和行宽。")

    def flag(code, plate, message, sec=None):
        sec = plate.sing_start_sec if sec is None else sec
        findings.append(dict(code=code, line=plate.line_number, seconds=round(sec, 3),
                             message=f"第 {plate.line_number} 行 {sec:.2f}s · {message}"))

    # Include the actual outline/shadow pixels. Transparent plate padding may
    # legally extend outside the frame. Check the two wipe states separately.
    layers = []
    for p in plates:
        if p.line_number in missing:
            flag("missing_glyph", p, "字库缺字 " + "、".join(sorted(missing[p.line_number])))
        if info["duration"] is not None and p.sing_end_sec > info["duration"] + .05:
            flag("past_video_end", p, "演唱时间超过背景视频末尾")
        layers.append((p.begin_sec, p.end_sec, p, p, p.canvas_x, p.canvas_y))
        cue = p.cue_dots
        if cue:
            layers.append((max(p.begin_sec, cue.lead_start_sec), min(p.end_sec, cue.line_start_sec+.08),
                           p, cue, cue.plate_x, cue.plate_y))

    active = []
    for begin, end, p, layer, x, y in sorted(layers, key=lambda item: item[0]):
        label = "字幕" if layer is p else "倒计时"
        before = _nico_rgba(layer.before_plate)[:, :, 3]
        after = _nico_rgba(layer.after_plate)[:, :, 3]
        h, w = before.shape
        for alpha in (before, after):
            rows = np.flatnonzero(np.max(alpha, axis=1) >= 8)
            cols = np.flatnonzero(np.max(alpha, axis=0) >= 8)
            if not len(rows):
                flag("no_visible_glyph", p, label + "图层为空")
                break
            if (x + cols[0] <= 0 or x + cols[-1] >= width-1 or y + rows[0] <= 0
                    or y + rows[-1] >= height-1 or cols[0] == 0 or cols[-1] == w-1
                    or rows[0] == 0 or rows[-1] == h-1):
                flag("edge_touch", p, label + "像素触边或被裁切")
                break
        mask = np.maximum(before, after) >= 64
        active = [a for a in active if a[0] > begin]
        for stop, other, ox, oy, other_mask in active:
            t = (begin + min(stop, end)) / 2
            if min(p.opacity(t), other.opacity(t)) < .1:
                continue
            left, top = max(x, ox), max(y, oy)
            right, bottom = min(x+w, ox+other_mask.shape[1]), min(y+h, oy+other_mask.shape[0])
            if right <= left or bottom <= top:
                continue
            a = mask[top-y:bottom-y, left-x:right-x]
            b = other_mask[top-oy:bottom-oy, left-ox:right-ox]
            if np.count_nonzero(a & b) >= 4:
                flag("collision", p, f"{label}与第 {other.line_number} 行像素重叠", t)
        active.append((end, p, x, y, mask))

    roi_y, roi_h = comp.compute_roi_band()
    samples = []
    count = min(len(plates), max(1, int(max_samples)))
    for idx in np.linspace(0, len(plates)-1, count, dtype=int):
        p = plates[idx]
        t = (p.sing_start_sec + p.sing_end_sec) / 2
        samples.append(round(t, 3))
        preview = comp.render_overlay_image(t)
        full = _nico_rgba(preview)
        raw = comp.render_overlay_roi_rgba_bytes(t, roi_y, roi_h)
        band = np.frombuffer(raw, np.uint8).reshape(roi_h, width, 4)
        if not _nico_line_visible(p, full, t):
            flag("empty_frame", p, "演唱中点未显示本行字幕", t)
        elif (np.any(full[:roi_y, :, 3]) or np.any(full[roi_y+roi_h:, :, 3])
              or not np.array_equal(full[roi_y:roi_y+roi_h], band)):
            flag("overlay_mismatch", p, "预览与成片字幕区域的颜色或透明度不符", t)
    for note in comp.notes:
        if "跳过" in note or "缺少变体假名字库" in note:
            item = dict(code="incomplete_lyrics", message=note)
            match = re.match(r"第\s*(\d+)\s*行", note)
            if match:
                item["line"] = int(match[1])
            findings.append(item)
    return dict(engine="nico", width=width, height=height, line_count=len(plates),
                samples=samples, findings=findings, finding_count=len(findings),
                blocking_count=len(findings), warnings=list(dict.fromkeys(comp.notes)))


def inspect_subtitles(
    ass_path: str | Path,
    *,
    margin: int = 96,
    margin_y: int | None = None,
    max_samples: int = 24,
    sheet: str | Path | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Inspect actual 1920x1080 rendered pixels of an ASS subtitle file using local FFmpeg/libass.

    Never modifies ``ass_path`` and never encodes full-song video.
    """
    ass_file = Path(ass_path).resolve()
    if sheet is not None and Path(sheet).exists():
        raise FileExistsError(f"疑点拼图路径已存在，拒绝覆盖：{sheet}")
    if max_samples < 1:
        raise ValueError("max_samples 必须为正整数。")

    mx = max(0, int(margin))
    my = max(0, int(margin_y)) if margin_y is not None else max(0, int(round(mx * _CANVAS_H / _CANVAS_W)))

    parsed = parse_ass_file(ass_file)

    # Check local availability of fonts referenced by ASS (missing font -> explicit fallback warning)
    warnings: list[str] = []
    missing_fonts: list[str] = []
    for fname in parsed.fonts:
        if layout._find_font(fname, "Regular", 48) is None:
            missing_fonts.append(fname)
            warnings.append(
                f"字体「{fname}」未在本机找到，libass 将使用系统回退字体渲染，边界结果仅供参考，请人工核对目标字体环境。"
            )
    if parsed.play_res_x != _CANVAS_W or parsed.play_res_y != _CANVAS_H:
        warnings.append(
            f"ASS 分辨率为 {parsed.play_res_x}×{parsed.play_res_y}，本次按 {_CANVAS_W}×{_CANVAS_H} 画布实测缩放后像素范围。"
        )

    samples, uncovered_count, uncovered_reason = _select_sample_times(parsed.dialogues, max_samples)

    findings: list[dict[str, Any]] = []
    sample_summaries: list[dict[str, Any]] = []
    sheet_items: list[tuple[dict[str, Any], np.ndarray, int, int]] = []

    with tempfile.TemporaryDirectory(prefix="utatsumugi_subpx_") as tmp:
        tmp_dir = Path(tmp)
        full_copy = tmp_dir / "full.ass"
        _write_subset_ass(parsed, parsed.dialogues, full_copy)

        for s_idx, (sec, active) in enumerate(samples):
            if progress:
                progress(s_idx, len(samples), f"渲染检查 {sec:.2f}s ({len(active)} 条事件)")

            combined_mask, black_frame = _render_dual_bg_mask("full.ass", tmp_dir, sec)
            combined_bbox = _mask_bbox(combined_mask)

            # Group active dialogues by role ('body', 'kana', 'romaji') and per individual body line
            role_groups: dict[str, list[AssDialogue]] = {}
            for d in active:
                role_groups.setdefault(d.role, []).append(d)

            role_masks: dict[str, np.ndarray] = {}
            role_bboxes: dict[str, dict[str, int] | None] = {}
            body_line_masks: list[tuple[AssDialogue, np.ndarray, dict[str, int] | None]] = []

            need_role_isolation = len(role_groups) > 1 or len(role_groups.get("body", [])) > 1
            if not need_role_isolation:
                only_role = next(iter(role_groups))
                role_masks[only_role] = combined_mask
                role_bboxes[only_role] = combined_bbox
                if only_role == "body":
                    body_line_masks.append((role_groups["body"][0], combined_mask, combined_bbox))
            else:
                for role_name, dlgs in role_groups.items():
                    if role_name == "body" and len(dlgs) > 1:
                        merged = np.zeros((_CANVAS_H, _CANVAS_W), dtype=bool)
                        for b_idx, d in enumerate(dlgs):
                            sub_name = f"sub_{s_idx}_b{b_idx}.ass"
                            _write_subset_ass(parsed, [d], tmp_dir / sub_name)
                            bm, _ = _render_dual_bg_mask(sub_name, tmp_dir, sec)
                            merged |= bm
                            body_line_masks.append((d, bm, _mask_bbox(bm)))
                        role_masks["body"] = merged
                        role_bboxes["body"] = _mask_bbox(merged)
                    else:
                        sub_name = f"sub_{s_idx}_{role_name}.ass"
                        _write_subset_ass(parsed, dlgs, tmp_dir / sub_name)
                        rm, _ = _render_dual_bg_mask(sub_name, tmp_dir, sec)
                        role_masks[role_name] = rm
                        role_bboxes[role_name] = _mask_bbox(rm)
                        if role_name == "body" and len(dlgs) == 1:
                            body_line_masks.append((dlgs[0], rm, role_bboxes[role_name]))

            sample_findings_here: list[dict[str, Any]] = []

            def _add_finding(
                code: str,
                role_name: str,
                dlgs: list[AssDialogue],
                bbox: dict[str, int] | None,
                message: str,
                suggestion: str,
            ) -> None:
                item = {
                    "code": code,
                    "role": role_name,
                    "seconds": sec,
                    "events": [d.event_index for d in dlgs],
                    "line_numbers": [d.line_number for d in dlgs],
                    "styles": sorted({d.style for d in dlgs}),
                    "text": " | ".join(d.plain_text.strip() for d in dlgs if d.plain_text.strip())[:80],
                    "bbox": bbox,
                    "message": message,
                    "suggestion": suggestion,
                }
                findings.append(item)
                sample_findings_here.append(item)

            # Check each active role (body / kana / romaji)
            for role_name, dlgs in role_groups.items():
                bbox = role_bboxes.get(role_name)
                has_non_empty_text = any(bool(d.plain_text.strip()) for d in dlgs)
                if bbox is None:
                    if has_non_empty_text:
                        _add_finding(
                            "no_visible_glyph",
                            role_name,
                            dlgs,
                            None,
                            f"{role_name} 存在非空文本但在 {_CANVAS_W}×{_CANVAS_H} 画布内无任何可见字形",
                            "检查字幕坐标是否完全移出画布、字体缺失、透明度全透明或时间区间异常。",
                        )
                    continue

                # Edge touch (touches 0 or W-1/H-1 -> off-canvas pixels invisible; never claim exact overflow!)
                touched_edges: list[str] = []
                if bbox["left"] <= 0:
                    touched_edges.append("左边缘")
                if bbox["right"] >= _CANVAS_W - 1:
                    touched_edges.append("右边缘")
                if bbox["top"] <= 0:
                    touched_edges.append("上边缘")
                if bbox["bottom"] >= _CANVAS_H - 1:
                    touched_edges.append("下边缘")

                if touched_edges:
                    _add_finding(
                        "edge_touch",
                        role_name,
                        dlgs,
                        bbox,
                        f"{role_name} 实际像素已触及画面{'、'.join(touched_edges)}（画面外像素不可见，无法给出精确溢出量）",
                        "请拆行、减小字号、启用超宽自动缩小或调整纵坐标后重新检查。",
                    )
                else:
                    # Safe-area check (inside canvas, so margins are exact)
                    exceeded: list[str] = []
                    if bbox["left"] < mx:
                        exceeded.append(f"左侧距边 {bbox['left']}px < {mx}px")
                    if bbox["right"] > _CANVAS_W - 1 - mx:
                        exceeded.append(f"右侧距边 {_CANVAS_W - 1 - bbox['right']}px < {mx}px")
                    if bbox["top"] < my:
                        exceeded.append(f"顶部距边 {bbox['top']}px < {my}px")
                    if bbox["bottom"] > _CANVAS_H - 1 - my:
                        exceeded.append(f"底部距边 {_CANVAS_H - 1 - bbox['bottom']}px < {my}px")
                    if exceeded:
                        _add_finding(
                            "safe_area_exceed",
                            role_name,
                            dlgs,
                            bbox,
                            f"{role_name} 超出安全区（{'；'.join(exceeded)}）",
                            "建议微调字号、边距或手动拆行以留足 16:9 安全区余量。",
                        )

            # Check suspected inter-line collision between distinct simultaneous body lines
            for i in range(len(body_line_masks)):
                for j in range(i + 1, len(body_line_masks)):
                    di, mi, bi = body_line_masks[i]
                    dj, mj, bj = body_line_masks[j]
                    if bi is None or bj is None:
                        continue
                    ov_px = int((mi & mj).sum())
                    if ov_px > 0:
                        union_bbox = _mask_bbox(mi | mj)
                        _add_finding(
                            "collision",
                            "body",
                            [di, dj],
                            union_bbox,
                            f"两条同时显示的正文行存在像素重叠（重叠 {ov_px} px），疑似行间碰撞",
                            "请检查双行纵坐标间距、字号或重唱行时间窗口。",
                        )

            # Check suspected collision between body and kana/romaji layers
            if "body" in role_masks:
                bm = role_masks["body"]
                for aux_role in ("kana", "romaji"):
                    if aux_role in role_masks:
                        am = role_masks[aux_role]
                        ov_px = int((bm & am).sum())
                        if ov_px > 0:
                            union_bbox = _mask_bbox(bm | am)
                            _add_finding(
                                "collision",
                                f"body+{aux_role}",
                                role_groups.get("body", []) + role_groups.get(aux_role, []),
                                union_bbox,
                                f"正文与 {aux_role} 层存在像素重叠（重叠 {ov_px} px），疑似注音碰撞",
                                "请检查字号、描边厚度与注音偏移量，并在主工作站目检预览。",
                            )

            if sheet is not None and sample_findings_here:
                sheet_items.append((sample_findings_here[0], black_frame, mx, my))

            sample_summaries.append(
                {
                    "seconds": sec,
                    "active_events": [d.event_index for d in active],
                    "combined_bbox": combined_bbox,
                    "role_bboxes": role_bboxes,
                }
            )

    sheet_written = ""
    if sheet is not None and sheet_items:
        sp = Path(sheet).resolve()
        _render_subtitle_sheet(sheet_items, sp)
        sheet_written = str(sp)

    return {
        "ass_path": str(ass_file),
        "canvas": {"width": _CANVAS_W, "height": _CANVAS_H},
        "safe_margin": {"x": mx, "y": my},
        "total_dialogues": len(parsed.dialogues),
        "total_candidates": len(samples) + uncovered_count,
        "checked_count": len(samples),
        "uncovered_count": uncovered_count,
        "uncovered_reason": uncovered_reason,
        "fonts": parsed.fonts,
        "missing_fonts": missing_fonts,
        "warnings": warnings,
        "finding_count": len(findings),
        "findings": findings,
        "samples": sample_summaries,
        "sheet": sheet_written,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="歌紡ぎ · ASS 字幕 1920×1080 实际像素越界与碰撞检查（只读，不修改原 ASS）"
    )
    parser.add_argument("ass_path", type=Path, help="工作站生成的 .ass 字幕文件路径")
    parser.add_argument("--margin", type=int, default=96, help="安全区水平边距像素（默认 96，对应 90%% 宽安全区）")
    parser.add_argument("--margin-y", type=int, default=None, help="安全区垂直边距像素（默认按 16:9 等比换算）")
    parser.add_argument("--max-samples", type=int, default=24, help="最大抽检时间点数（默认 24）")
    parser.add_argument("--sheet", type=Path, default=None, help="可选：疑点画面拼图 PNG 输出路径（新文件；无疑点不生成）")
    parser.add_argument("--output", type=Path, default=None, help="可选：将 JSON 报告另存至新文件")
    args = parser.parse_args(argv)

    try:
        if args.output is not None and args.output.exists():
            raise FileExistsError(f"报告输出路径已存在，拒绝覆盖：{args.output}")
        report = inspect_subtitles(
            args.ass_path,
            margin=args.margin,
            margin_y=args.margin_y,
            max_samples=args.max_samples,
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
