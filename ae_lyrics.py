"""After Effects editable karaoke subtitle layer exporter (Task H · ae_lyrics).

Generates a standalone ExtendScript (ES3) ``.jsx`` script that creates an independent
transparent 1920x1080 subtitle composition inside an undo group without clearing,
saving, closing, or rendering the user's AE project:
- Stage 1 (``build_ae_timeline``): pure data builder reusing ``karaoke.parse_lrc``,
  ``karaoke.windows``, ``ass_ruby.positions``, and ``dual_ruby.build_dual_ruby``.
  Computes proportional glyph prefix widths and centisecond-based keyframe times
  (holding progress across empty pause runs, never splitting lines uniformly by char
  count, preserving duplicate lines and explicit breaks, keeping seconds invariant
  across frame rates).
- Stage 2 (``render_ae_jsx``): serializes the timeline into strict ES3 ExtendScript
  with safe ``\\uXXXX``/quote/backslash escaping. Each lyric line produces editable
  unswept (before) and swept (after) TextLayers using a keyframed rectangular mask
  aligned to runtime ``sourceRectAtTime`` bounds, plus optional kanji-aligned kana
  and full-line romaji TextLayers.
- Output ``.jsx`` is written only to a caller-specified new file (refuses overwrite).
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ass_ruby
import hentaigana_font
import dual_ruby
import karaoke
import layout
import lyrics

_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
SUPPORTED_READINGS = ("none", "kana", "romaji", "both")
CANVAS_W = 1920
CANVAS_H = 1080


def _validate_hex(color: str, name: str) -> str:
    if not isinstance(color, str) or not _HEX_RE.fullmatch(color.strip()):
        raise ValueError(f"{name} 颜色必须为 #RRGGBB 格式：{color!r}")
    return color.strip().upper()


def _hex_to_ae_rgb(hex_color: str) -> list[float]:
    h = _validate_hex(hex_color, "颜色")
    return [
        round(int(h[1:3], 16) / 255.0, 4),
        round(int(h[3:5], 16) / 255.0, 4),
        round(int(h[5:7], 16) / 255.0, 4),
    ]


def _measure_prefix_width(text: str, font_obj: Any, font_height: float) -> float:
    """Measure proportional glyph width for ``text`` (falls back cleanly when font unavailable)."""
    if not text:
        return 0.0
    if font_obj is not None and font_height > 0:
        try:
            return float(font_obj.getlength(text)) / float(font_height)
        except Exception:
            pass
    # Proportional fallback distinguishing narrow ASCII/punctuation vs wide CJK
    total = 0.0
    for ch in text:
        if ch in ("i", "l", "I", "1", ".", ",", ":", ";", "!", "'", "|", " "):
            total += 0.32
        elif ch in ("m", "w", "M", "W"):
            total += 0.85
        elif ch.isascii():
            total += 0.56
        else:
            total += 1.0
    return total


def _resolve_singer_roles(
    singer_roles: dict[str, Any] | None,
    lines: list[karaoke.Line],
    warnings: list[str],
) -> tuple[dict[int, tuple[str, str]], tuple[str, str] | None]:
    """Validate and map ``Line.number -> (before_hex, after_hex)`` plus optional inline harmony colors."""
    if singer_roles is None:
        return {}, None
    if not isinstance(singer_roles, dict) or singer_roles.get("version") != 1:
        raise ValueError("声部配置需要 version 1")
    roles = singer_roles.get("roles")
    assignments = singer_roles.get("assignments")
    if not isinstance(roles, list) or not isinstance(assignments, dict):
        raise ValueError("声部配置需要 roles 列表和 assignments 对象")

    palette: dict[str, tuple[str, str]] = {}
    for role in roles:
        if not isinstance(role, dict):
            raise ValueError("声部条目格式无效")
        rid = role.get("id")
        if not isinstance(rid, str) or not rid.strip() or rid in palette:
            raise ValueError("声部 ID 为空或重复")
        b_hex = _validate_hex(role.get("before", ""), f"声部 {rid} before")
        a_hex = _validate_hex(role.get("after", ""), f"声部 {rid} after")
        palette[rid] = (b_hex, a_hex)

    inline_harmony: tuple[str, str] | None = None
    inline_id = singer_roles.get("inline_harmony_role")
    if inline_id is not None and inline_id != "":
        if not isinstance(inline_id, str) or inline_id not in palette:
            raise ValueError(f"局部括号和声引用了不存在的声部：{inline_id!r}")
        inline_harmony = palette[inline_id]

    known = {str(ln.number) for ln in lines}
    by_num: dict[int, tuple[str, str]] = {}
    for num_str, rid in assignments.items():
        if not isinstance(rid, str) or rid not in palette:
            raise ValueError(f"第 {num_str} 行引用了不存在的声部：{rid}")
        if str(num_str) not in known:
            warnings.append(f"声部配置中原行号 {num_str} 未对应有效歌词，已忽略")
            continue
        by_num[int(num_str)] = palette[rid]
    return by_num, inline_harmony


def _build_line_keyframes(
    line: karaoke.Line,
    begin_cs: int,
    end_cs: int,
    font_obj: Any,
    font_height: float,
) -> list[dict[str, float]]:
    """Build proportional width sweep keyframes in exact seconds from centisecond runs.

    Empty pause runs explicitly hold the previous sweep ratio instead of advancing.
    """
    full_text = line.text
    total_w = _measure_prefix_width(full_text, font_obj, font_height)
    if total_w <= 1e-9:
        total_w = 1.0

    raw_pts: list[tuple[float, float]] = []
    begin_s = round(begin_cs / 100.0, 4)
    line_start_s = round(line.start / 100.0, 4)
    line_end_s = round(line.end / 100.0, 4)
    end_s = round(end_cs / 100.0, 4)

    raw_pts.append((begin_s, 0.0))
    if line_start_s > begin_s:
        raw_pts.append((line_start_s, 0.0))

    prefix = ""
    cur_ratio = 0.0
    for a_cs, b_cs, word in line.runs:
        ta = round(a_cs / 100.0, 4)
        tb = round(b_cs / 100.0, 4)
        if not word:
            # Pause run: explicitly hold progress constant across [ta, tb]
            raw_pts.append((ta, cur_ratio))
            if tb > ta:
                raw_pts.append((tb, cur_ratio))
            continue

        start_ratio = round(min(1.0, max(0.0, _measure_prefix_width(prefix, font_obj, font_height) / total_w)), 6)
        prefix += word
        end_ratio = round(min(1.0, max(0.0, _measure_prefix_width(prefix, font_obj, font_height) / total_w)), 6)
        raw_pts.append((ta, start_ratio))
        raw_pts.append((tb, end_ratio))
        cur_ratio = end_ratio

    raw_pts.append((line_end_s, 1.0))
    if end_s > line_end_s:
        raw_pts.append((end_s, 1.0))

    # Collapse exact duplicate (time, ratio) pairs while keeping monotonic times and pause holds
    cleaned: list[dict[str, float]] = []
    for t, r in raw_pts:
        if cleaned and abs(cleaned[-1]["time"] - t) < 1e-6:
            # Same timestamp: keep the latest ratio if it's a jump, avoid duplicate identical keyframe
            if abs(cleaned[-1]["ratio"] - r) < 1e-6:
                continue
            cleaned[-1]["ratio"] = r
            continue
        if cleaned and t < cleaned[-1]["time"]:
            t = cleaned[-1]["time"]
        cleaned.append({"time": t, "ratio": r})
    return cleaned


def _extract_nico_visuals(nico_config: Any | None) -> dict[str, Any] | None:
    """Extract AE-compatible gradient, dual-outline, shadow, and cue-dot specs from NicoKaraConfig."""
    if nico_config is None:
        return None
    import n3_model

    if isinstance(nico_config, n3_model.NicoKaraConfig):
        cfg = nico_config
    elif isinstance(nico_config, dict):
        cfg = n3_model.NicoKaraConfig.from_dict(nico_config)
    else:
        return None

    p = cfg.active_preset

    def _grad_info(brush_key: str) -> dict[str, Any] | None:
        b = p.brush(brush_key)
        if b.mode == "gradient" and len(b.stops) >= 2:
            stops = sorted(b.stops, key=lambda s: s.position)
            return {
                "start_rgb": _hex_to_ae_rgb(stops[0].color),
                "end_rgb": _hex_to_ae_rgb(stops[-1].color),
                "angle": float(b.angle),
            }
        return None

    e2_w = int(p.main_font.edge2) if (p.main_font.use_edge2 and p.main_font.edge2 > 0) else 0
    return {
        "before_gradient": _grad_info("before_fill"),
        "after_gradient": _grad_info("after_fill"),
        "edge2_enabled": e2_w > 0,
        "edge2_width": e2_w,
        "edge2_before_rgb": _hex_to_ae_rgb(p.brush("before_edge2").representative_color()),
        "edge2_after_rgb": _hex_to_ae_rgb(p.brush("after_edge2").representative_color()),
        "decor_enabled": bool(p.decor_kind != 0 and p.decor_size > 0),
        "decor_size": int(p.decor_size),
        "decor_rgb": _hex_to_ae_rgb(p.brush("before_decor").representative_color()),
        "auto_cue_dots": bool(cfg.auto_cue_dots),
        "cue_gap_sec": float(cfg.cue_gap_sec),
        "cue_dot_count": max(1, min(6, int(cfg.cue_dot_count))),
        "cue_dot_char": str(cfg.cue_dot_char or "●")[0],
        "cue_lead_sec": max(0.6, min(float(cfg.cue_gap_sec), float(cfg.layout.preroll_sec) or 2.4)),
    }


def _build_ae_cue_dots(
    ae_lines: list[dict[str, Any]],
    nico: dict[str, Any] | None,
    before_rgb: list[float],
    after_rgb: list[float],
) -> list[dict[str, Any]]:
    """Generate interlude countdown cue dots (● ● ●) matching NicoKara auto_cue_dots."""
    if not nico or not nico.get("auto_cue_dots") or not ae_lines:
        return []
    min_gap = float(nico.get("cue_gap_sec", 4.0))
    dot_count = int(nico.get("cue_dot_count", 3))
    dot_char = str(nico.get("cue_dot_char") or "●")[0]
    lead_sec = float(nico.get("cue_lead_sec", 2.4))
    step = lead_sec / max(1, dot_count)

    cues: list[dict[str, Any]] = []
    prev_end = 0.0
    for idx, ln in enumerate(ae_lines):
        start_s = float(ln["start"])
        gap = start_s - prev_end
        if gap >= min_gap and start_s >= lead_sec:
            cue_begin = round(max(prev_end + 0.15, start_s - lead_sec), 4)
            cue_end = round(start_s, 4)
            if cue_end - cue_begin >= 0.35:
                for d_i in range(dot_count):
                    d_start = round(cue_begin + d_i * step, 4)
                    d_end = round(min(cue_end, cue_begin + (d_i + 1) * step), 4)
                    if d_end <= d_start:
                        continue
                    rem = dot_count - d_i
                    cues.append(
                        {
                            "id": f"Cue_{idx + 1:03d}_{d_i + 1}",
                            "text": " ".join([dot_char] * rem),
                            "x": float(ln["x"]),
                            "y": round(float(ln["y"]) - max(56.0, float(ln["size"]) * 0.92), 2),
                            "size": max(24, int(round(float(ln["size"]) * 0.58))),
                            "begin": d_start,
                            "end": d_end,
                            "color_rgb": after_rgb if rem == 1 else before_rgb,
                        }
                    )
        prev_end = max(prev_end, float(ln["line_end"]))
    return cues


def build_ae_timeline(
    lrc_text: str,
    *,
    fps: float = 60.0,
    font: str = karaoke.Style.font,
    size: int = karaoke.Style.size,
    outline: int = karaoke.Style.outline,
    before: str = karaoke.Style.before,
    after: str = karaoke.Style.after,
    edge: str = karaoke.Style.edge,
    fit: bool = True,
    reading: str = "none",
    singer_roles: dict[str, Any] | None = None,
    nico_config: Any | None = None,
    comp_name: str = "歌紡ぎ 字幕",
) -> dict[str, Any]:
    """Build a pure, JSON-serializable AE subtitle timeline model from timed LRC text.

    Raises ``ValueError`` on unsupported ``reading`` mode, invalid colors/parameters, or invalid LRC.
    """
    if not isinstance(fps, (int, float)) or not math.isfinite(fps) or not (1.0 <= float(fps) <= 240.0):
        raise ValueError(f"帧率 fps 必须在 1 到 240 之间：{fps!r}")
    if not (24 <= int(size) <= 128):
        raise ValueError("字号范围 24–128")
    if not (0 <= int(outline) <= 12):
        raise ValueError("描边范围 0–12")
    if not isinstance(font, str) or not font.strip():
        raise ValueError("字体名不能为空")
    if reading not in SUPPORTED_READINGS:
        raise ValueError(f"不支持的注音模式 {reading!r}，可用：{', '.join(SUPPORTED_READINGS)}")

    before_hex = _validate_hex(before, "before")
    after_hex = _validate_hex(after, "after")
    edge_hex = _validate_hex(edge, "edge")

    lines, notes = karaoke.parse_lrc(lrc_text)
    if any(hentaigana_font.contains(line.text) for line in lines):
        # The current JSX applies a single font to the layer. Using the
        # workstation's embedded font is not a portable AE project.
        raise ValueError("AE 原生文字层尚不支持变体假名混合字体；请用 Nico 渲染透明字幕轨 .mov 后导入 AE。")
    role_by_line, inline_harmony = _resolve_singer_roles(singer_roles, lines, notes)

    font_obj, font_height = ass_ruby._metrics(font)
    pil_font = layout._find_font(font, "Regular", int(size))
    if pil_font is None:
        notes.append(f"本机未找到字体「{font}」，前缀宽度与自动缩小按比例估算，请在 AE 中复核字体映射")

    guides: dict[int, Any] = {}
    if reading != "none":
        guides = {r.row: r for r in dual_ruby.build_dual_ruby(lrc_text)}

    safe_w = 1728 - 2 * int(outline)
    ae_lines: list[dict[str, Any]] = []
    max_end_sec = 0.0

    for idx, (line, (begin_cs, end_cs)) in enumerate(zip(lines, karaoke.windows(lines))):
        line_size = int(size)
        est_px = pil_font.getlength(line.text) if pil_font else _measure_prefix_width(line.text, font_obj, font_height) * line_size
        if est_px > safe_w:
            if fit:
                line_size = max(24, int(line_size * safe_w / est_px))
            notes.append(f"第 {line.number} 行 {line.start / 100:.2f}s · {'已缩至 ' + str(line_size) if fit else '可能超宽，请拆行'}")

        y = 795 + (idx % 2) * 155
        kana_items: list[dict[str, Any]] = []
        romaji_item: dict[str, Any] | None = None

        if line.number in guides:
            guide = guides[line.number]
            offset = round(line_size * 0.55) + 20
            y = 895 - (1 - idx % 2) * (2 * round(int(size) * 0.55) + 102)
            if reading in ("kana", "both"):
                for rx, dy, rfs, rscale, rtext in ass_ruby.positions(
                    guide, line.text, font, line_size, int(outline), karaoke._ESCAPE, notes
                ):
                    kana_items.append(
                        {
                            "text": rtext,
                            "x": round(float(rx), 2),
                            "y": round(float(y - dy), 2),
                            "size": int(rfs),
                            "scale_x": int(rscale),
                        }
                    )
            if reading in ("romaji", "both") and guide.full_romaji.strip():
                r_label = guide.full_romaji.strip()
                r_scale_ratio = (pil_font.getlength(r_label) / int(size)) if pil_font else _measure_prefix_width(r_label, font_obj, font_height)
                r_size = min(44, max(22, line_size // 2), int(safe_w / max(1.0, r_scale_ratio)))
                romaji_item = {
                    "text": r_label,
                    "x": 960.0,
                    "y": float(y + offset),
                    "size": max(16, int(r_size)),
                }

        b_hex, a_hex = role_by_line.get(line.number, (before_hex, after_hex))
        kfs = _build_line_keyframes(line, begin_cs, end_cs, font_obj, font_height)
        inline_spans: list[dict[str, Any]] = []
        if inline_harmony is not None and inline_harmony != (b_hex, a_hex):
            h_spans = karaoke.bracket_harmony_spans(line.text)
            if h_spans:
                total_w = max(1e-9, _measure_prefix_width(line.text, font_obj, font_height))
                hb_hex, ha_hex = inline_harmony
                for s0, s1 in h_spans:
                    lr = round(min(1.0, max(0.0, _measure_prefix_width(line.text[:s0], font_obj, font_height) / total_w)), 6)
                    rr = round(min(1.0, max(lr, _measure_prefix_width(line.text[:s1], font_obj, font_height) / total_w)), 6)
                    inline_spans.append(
                        {
                            "start": s0,
                            "end": s1,
                            "text": line.text[s0:s1],
                            "left_ratio": lr,
                            "right_ratio": rr,
                            "before": hb_hex,
                            "after": ha_hex,
                            "before_rgb": _hex_to_ae_rgb(hb_hex),
                            "after_rgb": _hex_to_ae_rgb(ha_hex),
                        }
                    )
        begin_s = round(begin_cs / 100.0, 4)
        end_s = round(end_cs / 100.0, 4)
        max_end_sec = max(max_end_sec, end_s)

        ae_lines.append(
            {
                "id": f"L{idx + 1:03d}",
                "line_number": line.number,
                "text": line.text,
                "begin": begin_s,
                "end": end_s,
                "start": round(line.start / 100.0, 4),
                "line_end": round(line.end / 100.0, 4),
                "x": 960.0,
                "y": float(y),
                "size": line_size,
                "before": b_hex,
                "after": a_hex,
                "before_rgb": _hex_to_ae_rgb(b_hex),
                "after_rgb": _hex_to_ae_rgb(a_hex),
                "inline_spans": inline_spans,
                "keyframes": kfs,
                "kana": kana_items,
                "romaji": romaji_item,
            }
        )

    duration = round(max(1.0, max_end_sec + 1.0), 4)
    nico_visuals = _extract_nico_visuals(nico_config)
    cue_dots = _build_ae_cue_dots(ae_lines, nico_visuals, _hex_to_ae_rgb(before_hex), _hex_to_ae_rgb(after_hex))
    plan: dict[str, Any] = {
        "schema": "utatsumugi.ae_lyrics.v1",
        "comp_name": str(comp_name or "歌紡ぎ 字幕"),
        "width": CANVAS_W,
        "height": CANVAS_H,
        "fps": float(fps),
        "duration": duration,
        "font": font.strip(),
        "size": int(size),
        "outline": int(outline),
        "before": before_hex,
        "after": after_hex,
        "edge": edge_hex,
        "edge_rgb": _hex_to_ae_rgb(edge_hex),
        "fit": bool(fit),
        "reading": reading,
        "lines": ae_lines,
        "warnings": notes,
    }
    if nico_visuals is not None:
        plan["nico"] = nico_visuals
        plan["cue_dots"] = cue_dots
    return plan


def es3_quote(text: str) -> str:
    """Safely quote a Python string as an ASCII-clean ExtendScript (ES3) string literal."""
    out = ['"']
    for ch in text:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\n":
            out.append("\\r")  # AE TextDocument uses \r for in-layer line breaks
        elif ch == "\t":
            out.append("\\t")
        elif 0x20 <= code <= 0x7E:
            out.append(ch)
        elif code <= 0xFFFF:
            out.append(f"\\u{code:04X}")
        else:
            # UTF-16 surrogate pair for non-BMP characters (ES3 safe)
            cp = code - 0x10000
            hi = 0xD800 + (cp >> 10)
            lo = 0xDC00 + (cp & 0x3FF)
            out.append(f"\\u{hi:04X}\\u{lo:04X}")
    out.append('"')
    return "".join(out)


def _es3_value(obj: Any) -> str:
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, (int, float)):
        return repr(obj)
    if isinstance(obj, str):
        return es3_quote(obj)
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_es3_value(x) for x in obj) + "]"
    if isinstance(obj, dict):
        pairs = [f"{es3_quote(str(k))}:{_es3_value(v)}" for k, v in obj.items()]
        return "{" + ",".join(pairs) + "}"
    raise TypeError(f"不支持序列化为 ExtendScript 的类型：{type(obj)!r}")


def render_ae_jsx(plan: dict[str, Any]) -> str:
    """Render an ExtendScript (ES3) ``.jsx`` script from a ``build_ae_timeline`` plan."""
    data_literal = _es3_value(plan)
    return f"""// Utatsumugi (歌紡ぎ) Editable Karaoke Subtitle Layers Script (.jsx)
// Compatible with Adobe After Effects ExtendScript (ES3).
// Non-destructive: creates a new transparent subtitle comp inside an undo group;
// does NOT clear, save, close, or render the active AE project.
(function () {{
    var DATA = {data_literal};

    function applyTextStyle(layer, textStr, fontName, fontSize, fillRgb, strokeRgb, strokeW, posX, posY, scaleX) {{
        var prop = layer.property("ADBE Text Properties").property("ADBE Text Document");
        var doc = prop.value;
        doc.resetCharStyle();
        doc.resetParagraphStyle();
        doc.text = textStr;
        doc.font = fontName;
        doc.fontSize = fontSize;
        doc.applyFill = true;
        doc.fillColor = fillRgb;
        if (strokeW > 0) {{
            doc.applyStroke = true;
            doc.strokeColor = strokeRgb;
            doc.strokeWidth = strokeW;
            doc.strokeOverFill = false;
        }} else {{
            doc.applyStroke = false;
        }}
        doc.justification = ParagraphJustification.CENTER_JUSTIFY;
        prop.setValue(doc);
        layer.property("ADBE Transform Group").property("ADBE Position").setValue([posX, posY]);
        if (scaleX && scaleX !== 100) {{
            layer.property("ADBE Transform Group").property("ADBE Scale").setValue([scaleX, 100]);
        }}
    }}

    function applyNicoLayerEffects(layer, nico, isAfter, sampleTime, posX, posY) {{
        if (!nico) {{ return; }}
        var effects = layer.property("ADBE Effect Parade");
        if (!effects) {{ return; }}
        var grad = isAfter ? nico["after_gradient"] : nico["before_gradient"];
        if (grad) {{
            try {{
                var ramp = effects.addProperty("ADBE Ramp");
                var rect = layer.sourceRectAtTime(sampleTime, false);
                var topY = posY + rect.top;
                var botY = posY + rect.top + (rect.height > 0 ? rect.height : 60);
                ramp.property("ADBE Ramp-0001").setValue([posX, topY]);
                ramp.property("ADBE Ramp-0002").setValue(grad["start_rgb"]);
                ramp.property("ADBE Ramp-0003").setValue([posX, botY]);
                ramp.property("ADBE Ramp-0004").setValue(grad["end_rgb"]);
            }} catch (_eRamp) {{}}
        }}
        if (!isAfter && nico["decor_enabled"] && nico["decor_size"] > 0) {{
            try {{
                var sh = effects.addProperty("ADBE Drop Shadow");
                sh.property("ADBE Drop Shadow-0001").setValue(nico["decor_rgb"]);
                sh.property("ADBE Drop Shadow-0002").setValue(180);
                sh.property("ADBE Drop Shadow-0003").setValue(135);
                sh.property("ADBE Drop Shadow-0004").setValue(nico["decor_size"]);
                sh.property("ADBE Drop Shadow-0005").setValue(nico["decor_size"] * 1.5);
            }} catch (_eSh) {{}}
        }}
    }}

    function makeRectShape(leftX, rightX, topY, bottomY) {{
        var s = new Shape();
        s.vertices = [
            [leftX, topY],
            [rightX, topY],
            [rightX, bottomY],
            [leftX, bottomY]
        ];
        s.inTangents = [[0, 0], [0, 0], [0, 0], [0, 0]];
        s.outTangents = [[0, 0], [0, 0], [0, 0], [0, 0]];
        s.closed = true;
        return s;
    }}

    function addSweepMask(layer, lineData, outlineW) {{
        var sampleTime = (lineData["begin"] + lineData["end"]) * 0.5;
        var rect = layer.sourceRectAtTime(sampleTime, false);
        var pad = Math.max(8, outlineW * 3);
        var baseLeft = rect.left;
        var baseWidth = rect.width > 0 ? rect.width : 1;
        var maskLeft = baseLeft - pad;
        var topY = rect.top - pad;
        var bottomY = rect.top + rect.height + pad;

        var masks = layer.property("ADBE Mask Parade");
        var mask = masks.addProperty("ADBE Mask Atom");
        mask.name = "KaraokeSweep";
        mask.maskMode = MaskMode.ADD;
        var shapeProp = mask.property("ADBE Mask Shape");
        var kfs = lineData["keyframes"];
        var i, kf, ratio, rightX;
        for (i = 0; i < kfs.length; i++) {{
            kf = kfs[i];
            ratio = kf["ratio"];
            if (ratio <= 0) {{
                rightX = maskLeft;
            }} else if (ratio >= 1) {{
                rightX = baseLeft + baseWidth + pad;
            }} else {{
                rightX = baseLeft + baseWidth * ratio;
            }}
            shapeProp.setValueAtTime(kf["time"], makeRectShape(maskLeft, rightX, topY, bottomY));
        }}
    }}

    function addSpanMasks(beforeSpanLayer, afterSpanLayer, lineData, spanData, outlineW) {{
        var sampleTime = (lineData["begin"] + lineData["end"]) * 0.5;
        var rect = beforeSpanLayer.sourceRectAtTime(sampleTime, false);
        var pad = Math.max(8, outlineW * 3);
        var baseLeft = rect.left;
        var baseWidth = rect.width > 0 ? rect.width : 1;
        var topY = rect.top - pad;
        var bottomY = rect.top + rect.height + pad;
        var spanLeft = spanData["left_ratio"] <= 0 ? (baseLeft - pad) : (baseLeft + baseWidth * spanData["left_ratio"]);
        var spanRight = spanData["right_ratio"] >= 1 ? (baseLeft + baseWidth + pad) : (baseLeft + baseWidth * spanData["right_ratio"]);

        var bMasks = beforeSpanLayer.property("ADBE Mask Parade");
        var bMask = bMasks.addProperty("ADBE Mask Atom");
        bMask.name = "HarmonyRegion";
        bMask.maskMode = MaskMode.ADD;
        bMask.property("ADBE Mask Shape").setValue(makeRectShape(spanLeft, spanRight, topY, bottomY));

        var aMasks = afterSpanLayer.property("ADBE Mask Parade");
        var aMask = aMasks.addProperty("ADBE Mask Atom");
        aMask.name = "HarmonySweep";
        aMask.maskMode = MaskMode.ADD;
        var shapeProp = aMask.property("ADBE Mask Shape");
        var kfs = lineData["keyframes"];
        var i, kf, ratio, rawX, clampedX;
        for (i = 0; i < kfs.length; i++) {{
            kf = kfs[i];
            ratio = kf["ratio"];
            rawX = ratio <= 0 ? (baseLeft - pad) : (ratio >= 1 ? (baseLeft + baseWidth + pad) : (baseLeft + baseWidth * ratio));
            clampedX = rawX < spanLeft ? spanLeft : (rawX > spanRight ? spanRight : rawX);
            shapeProp.setValueAtTime(kf["time"], makeRectShape(spanLeft, clampedX, topY, bottomY));
        }}
    }}

    var proj = app.project || app.newProject();
    app.beginUndoGroup("歌紡ぎ 字幕图层");
    try {{
        var comp = proj.items.addComp(
            DATA["comp_name"],
            DATA["width"],
            DATA["height"],
            1.0,
            DATA["duration"],
            DATA["fps"]
        );
        comp.bgColor = [0, 0, 0];

        var lines = DATA["lines"];
        var nico = DATA["nico"] || null;
        var i, j, ln, outerLayer, beforeLayer, afterLayer, kItem, kLayer, rItem, rLayer;
        for (i = lines.length - 1; i >= 0; i--) {{
            ln = lines[i];

            // Optional romaji layer (below body)
            rItem = ln["romaji"];
            if (rItem !== null) {{
                rLayer = comp.layers.addText(rItem["text"]);
                rLayer.name = ln["id"] + "_Romaji";
                applyTextStyle(
                    rLayer,
                    rItem["text"],
                    DATA["font"],
                    rItem["size"],
                    [1, 1, 1],
                    DATA["edge_rgb"],
                    Math.min(2, DATA["outline"]),
                    rItem["x"],
                    rItem["y"],
                    100
                );
                rLayer.inPoint = ln["begin"];
                rLayer.outPoint = ln["end"];
            }}

            // Optional NicoKara dual outer stroke backing layer (Edge 2)
            if (nico && nico["edge2_enabled"] && nico["edge2_width"] > 0) {{
                outerLayer = comp.layers.addText(ln["text"]);
                outerLayer.name = ln["id"] + "_OuterEdge";
                applyTextStyle(
                    outerLayer,
                    ln["text"],
                    DATA["font"],
                    ln["size"],
                    ln["before_rgb"],
                    nico["edge2_before_rgb"],
                    DATA["outline"] + nico["edge2_width"] * 2,
                    ln["x"],
                    ln["y"],
                    100
                );
                outerLayer.inPoint = ln["begin"];
                outerLayer.outPoint = ln["end"];
            }}

            // Unswept (before) editable text layer
            beforeLayer = comp.layers.addText(ln["text"]);
            beforeLayer.name = ln["id"] + "_Before";
            applyTextStyle(
                beforeLayer,
                ln["text"],
                DATA["font"],
                ln["size"],
                ln["before_rgb"],
                DATA["edge_rgb"],
                DATA["outline"],
                ln["x"],
                ln["y"],
                100
            );
            beforeLayer.inPoint = ln["begin"];
            beforeLayer.outPoint = ln["end"];
            applyNicoLayerEffects(beforeLayer, nico, false, (ln["begin"] + ln["end"]) * 0.5, ln["x"], ln["y"]);

            // Swept (after) editable text layer with proportional mask sweep
            afterLayer = comp.layers.addText(ln["text"]);
            afterLayer.name = ln["id"] + "_After";
            applyTextStyle(
                afterLayer,
                ln["text"],
                DATA["font"],
                ln["size"],
                ln["after_rgb"],
                DATA["edge_rgb"],
                DATA["outline"],
                ln["x"],
                ln["y"],
                100
            );
            afterLayer.inPoint = ln["begin"];
            afterLayer.outPoint = ln["end"];
            addSweepMask(afterLayer, ln, DATA["outline"]);
            applyNicoLayerEffects(afterLayer, nico, true, (ln["begin"] + ln["end"]) * 0.5, ln["x"], ln["y"]);

            // Optional inline bracketed harmony layers clipped to exact bracket prefix bounds
            var spans = ln["inline_spans"] || [];
            var sIdx, spItem, hbLayer, haLayer;
            for (sIdx = 0; sIdx < spans.length; sIdx++) {{
                spItem = spans[sIdx];
                hbLayer = comp.layers.addText(ln["text"]);
                hbLayer.name = ln["id"] + "_HarmonyBefore_" + (sIdx + 1);
                applyTextStyle(
                    hbLayer,
                    ln["text"],
                    DATA["font"],
                    ln["size"],
                    spItem["before_rgb"],
                    DATA["edge_rgb"],
                    DATA["outline"],
                    ln["x"],
                    ln["y"],
                    100
                );
                hbLayer.inPoint = ln["begin"];
                hbLayer.outPoint = ln["end"];

                haLayer = comp.layers.addText(ln["text"]);
                haLayer.name = ln["id"] + "_HarmonyAfter_" + (sIdx + 1);
                applyTextStyle(
                    haLayer,
                    ln["text"],
                    DATA["font"],
                    ln["size"],
                    spItem["after_rgb"],
                    DATA["edge_rgb"],
                    DATA["outline"],
                    ln["x"],
                    ln["y"],
                    100
                );
                haLayer.inPoint = ln["begin"];
                haLayer.outPoint = ln["end"];
                addSpanMasks(hbLayer, haLayer, ln, spItem, DATA["outline"]);
            }}

            // Optional kanji-aligned kana layers (above body)
            var kanas = ln["kana"];
            for (j = kanas.length - 1; j >= 0; j--) {{
                kItem = kanas[j];
                kLayer = comp.layers.addText(kItem["text"]);
                kLayer.name = ln["id"] + "_Kana_" + (j + 1);
                applyTextStyle(
                    kLayer,
                    kItem["text"],
                    DATA["font"],
                    kItem["size"],
                    [1, 1, 1],
                    DATA["edge_rgb"],
                    Math.min(2, DATA["outline"]),
                    kItem["x"],
                    kItem["y"],
                    kItem["scale_x"]
                );
                kLayer.inPoint = ln["begin"];
                kLayer.outPoint = ln["end"];
            }}
        }}

        // Optional interlude countdown cue dot layers (● ● ●)
        var cueDots = DATA["cue_dots"] || [];
        var cIdx, cItem, cLayer;
        for (cIdx = cueDots.length - 1; cIdx >= 0; cIdx--) {{
            cItem = cueDots[cIdx];
            cLayer = comp.layers.addText(cItem["text"]);
            cLayer.name = cItem["id"];
            applyTextStyle(
                cLayer,
                cItem["text"],
                DATA["font"],
                cItem["size"],
                cItem["color_rgb"],
                DATA["edge_rgb"],
                Math.min(4, DATA["outline"]),
                cItem["x"],
                cItem["y"],
                100
            );
            cLayer.inPoint = cItem["begin"];
            cLayer.outPoint = cItem["end"];
        }}

        comp.openInViewer();
    }} finally {{
        app.endUndoGroup();
    }}
}})();
"""


def write_ae_jsx(
    lrc_path: str | Path,
    output_jsx: str | Path,
    *,
    fps: float = 60.0,
    font: str = karaoke.Style.font,
    size: int = karaoke.Style.size,
    outline: int = karaoke.Style.outline,
    before: str = karaoke.Style.before,
    after: str = karaoke.Style.after,
    edge: str = karaoke.Style.edge,
    fit: bool = True,
    reading: str = "none",
    singer_roles: dict[str, Any] | None = None,
    nico_config: Any | None = None,
    comp_name: str = "歌紡ぎ 字幕",
) -> dict[str, Any]:
    """Read a timed LRC file and write a brand-new ExtendScript ``.jsx`` file (refuses overwrite)."""
    src = Path(lrc_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"找不到逐字 LRC 文件：{src}")
    out = Path(output_jsx).resolve()
    if out.suffix.lower() != ".jsx":
        raise ValueError("输出文件须为 .jsx 扩展名")
    if out.exists():
        raise FileExistsError(f"输出 .jsx 已存在，拒绝覆盖：{out}")

    text = lyrics.read_draft(src)[0]
    plan = build_ae_timeline(
        text,
        fps=fps,
        font=font,
        size=size,
        outline=outline,
        before=before,
        after=after,
        edge=edge,
        fit=fit,
        reading=reading,
        singer_roles=singer_roles,
        nico_config=nico_config,
        comp_name=comp_name,
    )
    script = render_ae_jsx(plan)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8-sig") as fh:
        fh.write(script)

    return {
        "output": str(out),
        "format": "ae_extendscript_jsx",
        "verified_in_ae": False,
        "comp_name": plan["comp_name"],
        "fps": plan["fps"],
        "duration": plan["duration"],
        "reading": plan["reading"],
        "line_count": len(plan["lines"]),
        "warnings": plan["warnings"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="歌紡ぎ · 导出可编辑 After Effects 字幕图层脚本（.jsx，非 .aep 工程）"
    )
    parser.add_argument("lrc", type=Path, help="逐字打轴 LRC 文件路径")
    parser.add_argument("output", type=Path, help="新建 .jsx 脚本输出路径（遇重名安全退出）")
    parser.add_argument("--fps", type=float, default=60.0, help="AE 字幕合成帧率（默认 60）")
    parser.add_argument("--font", default=karaoke.Style.font, help="字体名（默认 Meiryo）")
    parser.add_argument("--size", type=int, default=karaoke.Style.size, help="字号 24–128（默认 88）")
    parser.add_argument("--outline", type=int, default=karaoke.Style.outline, help="描边 0–12（默认 4）")
    parser.add_argument("--before", default=karaoke.Style.before, help="未唱色 #RRGGBB")
    parser.add_argument("--after", default=karaoke.Style.after, help="已唱色 #RRGGBB")
    parser.add_argument("--edge", default=karaoke.Style.edge, help="描边色 #RRGGBB")
    parser.add_argument("--reading", default="none", help="注音模式：none / kana / romaji / both")
    parser.add_argument("--no-fit", action="store_true", help="禁止超宽自动缩小")
    parser.add_argument("--singer-roles", type=Path, default=None, help="可选：声部分色 JSON（Task B v1 格式）")
    parser.add_argument("--comp-name", default="歌紡ぎ 字幕", help="新建 AE 合成名")
    args = parser.parse_args(argv)

    try:
        roles_data = None
        if args.singer_roles is not None:
            rp = args.singer_roles.resolve()
            if not rp.is_file():
                raise FileNotFoundError(f"找不到声部分色文件：{rp}")
            roles_data = json.loads(rp.read_text(encoding="utf-8-sig"))
        result = write_ae_jsx(
            args.lrc,
            args.output,
            fps=args.fps,
            font=args.font,
            size=args.size,
            outline=args.outline,
            before=args.before,
            after=args.after,
            edge=args.edge,
            fit=not args.no_fit,
            reading=args.reading,
            singer_roles=roles_data,
            comp_name=args.comp_name,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
