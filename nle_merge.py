"""PR / AE Auto-Merge: Automatically combine Step 6 MAD editing timelines with Step 5 karaoke subtitles.

- AE Auto-Merge (`export_merged_ae_jsx`):
  Generates a single ES3 ExtendScript (.jsx) that builds both the MAD editing comps
  (`CUT` + `MASTER 60fps` with all cuts, push/dissolve effects, audio tracks & markers)
  AND the editable karaoke subtitle comp (`歌紡ぎ 字幕`, with proportional sweep masks,
  inline harmony, kanji/hanja-aligned ruby, and romaji), then automatically stacks the
  subtitle comp as the top layer in `MASTER 60fps`.
- PR Auto-Merge (`export_merged_pr_bundle`):
  Generates a unified Premiere Pro package containing:
  1. FCP7 XML (`MAD_premiere_with_subtitles.xml`) with V1 MAD cuts, optional V2 transparent
     straight-alpha `.mov` karaoke subtitle track (`qtrle/argb`), A1..An aligned audio tracks,
     and all lyric lines merged as sequence timeline markers;
  2. Synchronized UTF-8 `.srt` captions sidecar;
  3. Merged `PR_with_Subtitles.jsx` (+ `PR_via_AE.jsx`) placing V1 cuts, V2 subtitle overlay,
     and SRT captions into the Premiere project bin;
  4. Companion `MAD_with_Subtitles_AE.jsx` for Adobe Dynamic Link editable subtitle comps.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
import sys
from typing import Any, Callable
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent
MAD_DIR = ROOT / "mad"
for _p in (str(ROOT), str(MAD_DIR), str(ROOT / "vendor"), str(ROOT / "audio_vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ae_lyrics
import dual_ruby
import interchange
import karaoke
import lyrics
import n3_model
import nico_renderer
import project_ir as ir


def style_kwargs_from_context(
    ctx: Any = None,
    *,
    nico_config: n3_model.NicoKaraConfig | dict[str, Any] | None = None,
    ass_style: dict[str, Any] | None = None,
    singer_roles: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve consistent AE subtitle style kwargs from Step 5 NicoKaraConfig or ass_style + context."""
    cfg_obj: n3_model.NicoKaraConfig | None = None
    if isinstance(nico_config, n3_model.NicoKaraConfig):
        cfg_obj = nico_config
    elif isinstance(nico_config, dict):
        cfg_obj = n3_model.NicoKaraConfig.from_dict(nico_config)
    elif ctx is not None:
        saved_nico = ctx.get_extra("nicokara_studio") if hasattr(ctx, "get_extra") else None
        if isinstance(saved_nico, dict):
            cfg_obj = n3_model.NicoKaraConfig.from_dict(saved_nico)

    style_d = dict(ass_style or {})
    if not style_d and ctx is not None and hasattr(ctx, "get_extra"):
        saved_ass = ctx.get_extra("ass_style")
        if isinstance(saved_ass, dict):
            style_d = dict(saved_ass)

    roles = singer_roles
    if roles is None and ctx is not None and hasattr(ctx, "get_extra"):
        sr = ctx.get_extra("singer_roles")
        if isinstance(sr, dict) and sr.get("version") == 1:
            roles = sr

    if cfg_obj is not None:
        preset = cfg_obj.active_preset
        before_hex = preset.brush("before_fill").primary_hex()
        after_hex = preset.brush("after_fill").primary_hex()
        edge_hex = preset.brush("before_edge1").primary_hex()
        font_name = preset.main_font.font_name or karaoke.Style.font
        size = max(24, min(128, int(round(preset.main_font.size))))
        outline = max(0, min(12, int(round(preset.main_font.edge1))))
        fit = bool(cfg_obj.layout.auto_fit)
        reading = cfg_obj.reading if cfg_obj.reading in ae_lyrics.SUPPORTED_READINGS else "none"
    else:
        font_name = str(style_d.get("font") or karaoke.Style.font)
        size = max(24, min(128, int(style_d.get("size", karaoke.Style.size))))
        outline = max(0, min(12, int(style_d.get("outline", karaoke.Style.outline))))
        before_hex = str(style_d.get("before") or karaoke.Style.before)
        after_hex = str(style_d.get("after") or karaoke.Style.after)
        edge_hex = str(style_d.get("edge") or karaoke.Style.edge)
        fit = bool(style_d.get("fit", True))
        reading = str(style_d.get("reading") or "none")
        if reading not in ae_lyrics.SUPPORTED_READINGS:
            reading = "none"

    return {
        "font": font_name,
        "size": size,
        "outline": outline,
        "before": before_hex,
        "after": after_hex,
        "edge": edge_hex,
        "fit": fit,
        "reading": reading,
        "singer_roles": roles,
    }


def _build_minimal_project_from_video(
    video_path: str | Path,
    audio_paths: list[str | Path] | None = None,
    *,
    name: str = "歌紡ぎ 合并工程",
) -> dict[str, Any]:
    """Create a valid single-clip karaokemad.timeline.v1 IR when merging a single background video + LRC."""
    vp = Path(video_path).resolve(strict=True)
    info = nico_renderer.probe_video_stream(vp)
    w = int(info.get("width") or 1920)
    h = int(info.get("height") or 1080)
    fps_val = float(info.get("fps") or 60.0)
    dur = max(1.0, float(info.get("duration") or 10.0))
    fps_num = int(round(fps_val * 1001)) if abs(fps_val - round(fps_val)) > 0.01 else int(round(fps_val))
    fps_den = 1001 if abs(fps_val - round(fps_val)) > 0.01 else 1
    dur_frames = max(1, int(round(dur * fps_num / fps_den)))

    proj = ir.new_empty_project(name=name)
    proj["fps"] = {"num": fps_num, "den": fps_den}
    proj["resolution"] = {"width": w, "height": h}
    proj["duration_sec"] = round(dur, 4)
    proj["duration_frames"] = dur_frames
    proj["media"]["videos"] = [
        {
            "id": "v1",
            "path": str(vp),
            "original": str(vp),
            "width": w,
            "height": h,
            "duration_frames": dur_frames,
            "duration_sec": round(dur, 4),
        }
    ]
    proj["tracks"]["video"] = [
        {
            "id": "V1",
            "name": "主视频轨",
            "locked": False,
            "muted": False,
            "clips": [
                {
                    "id": "c001",
                    "source": 0,
                    "start": 0,
                    "frame": 0,
                    "length": dur_frames,
                    "shot": "BG",
                    "effect": "cut",
                    "scale": 100.0,
                    "opacity": 1.0,
                    "lyric": "",
                }
            ],
        }
    ]
    audios_media = []
    audio_tracks = []
    for i, ap in enumerate(audio_paths or [], 1):
        if not ap or not Path(ap).is_file():
            continue
        ap_p = Path(ap).resolve()
        aid = f"A{i}"
        audios_media.append(
            {
                "id": f"m_{aid.lower()}",
                "path": str(ap_p),
                "original": str(ap_p),
                "sample_rate": 48000,
                "channels": 2,
                "duration_sec": round(dur, 4),
            }
        )
        audio_tracks.append(
            {
                "id": aid,
                "name": ap_p.stem,
                "role": "main" if i == 1 else "aux",
                "path": str(ap_p),
                "original": str(ap_p),
                "offset_sec": 0.0,
                "source_in_sec": 0.0,
                "duration_sec": round(dur, 4),
                "gain_db": 0.0,
                "mute": i > 1,
                "solo": False,
            }
        )
    proj["media"]["audios"] = audios_media
    proj["tracks"]["audio"] = audio_tracks
    return ir.normalize_project(proj)


def _format_srt_time(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000)))
    hh = ms_total // 3600000
    mm = (ms_total // 60000) % 60
    ss = (ms_total // 1000) % 60
    ms = ms_total % 1000
    return f"{hh:02d}:{mm:02d}:{ss:02d},{ms:03d}"


def write_karaoke_srt(
    lrc_text: str,
    output_srt: str | Path,
    *,
    reading: str = "none",
    overwrite: bool = True,
) -> Path:
    """Export synchronized UTF-8 SRT captions sidecar from timed LRC (optional romaji second line)."""
    out = Path(output_srt).resolve()
    if out.exists() and not overwrite:
        raise FileExistsError(f"SRT 已存在：{out}")
    lines, _ = karaoke.parse_lrc(lrc_text)
    guides = {r.row: r for r in dual_ruby.build_dual_ruby(lrc_text)} if reading in ("romaji", "both") else {}
    blocks: list[str] = []
    for idx, ln in enumerate(lines, 1):
        t0 = _format_srt_time(ln.start / 100.0)
        t1 = _format_srt_time(max(ln.end / 100.0, ln.start / 100.0 + 0.1))
        body = ln.text.strip()
        if reading in ("romaji", "both"):
            g = guides.get(ln.number)
            if g is not None and g.full_romaji.strip():
                body = f"{body}\n{g.full_romaji.strip()}"
        blocks.append(f"{idx}\n{t0} --> {t1}\n{body}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8-sig")
    return out


# =============================================================================
# 1. After Effects Unified Merged Script (MAD CUT + MASTER 60fps + Editable Subtitles)
# =============================================================================

_MERGED_AE_TEMPLATE = r"""// Utatsumugi (歌紡ぎ) Merged After Effects Script (MAD Timeline + Editable Karaoke Subtitles)
// Safe ES3 ExtendScript; builds CUT, Subtitle Comp, and stacks them into MASTER 60fps in one undo group.
(function () {{
    var IR = {ir_json};
    var SUB_DATA = {sub_json};

    if (app.project && (app.project.numItems || app.project.file || app.project.dirty)) {{
        alert("请先保存当前工作并新建空白 AE 项目，再运行合并脚本。");
        return;
    }}

    var folder = File($.fileName).parent;
    var output = File(folder.fsName + "/MAD_Subtitled_" + new Date().getTime() + ".aep");
    var project = app.project || app.newProject();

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

    function applyTextStyle(layer, textStr, fontName, fontSize, fillRgb, strokeRgb, strokeW, posX, posY, scaleX) {{
        var textProp = layer.property("ADBE Text Properties").property("ADBE Text Document");
        var doc = textProp.value;
        doc.resetCharStyle();
        doc.text = textStr;
        doc.font = fontName;
        doc.fontSize = fontSize;
        doc.fillColor = fillRgb;
        doc.applyFill = true;
        doc.applyStroke = strokeW > 0;
        if (strokeW > 0) {{
            doc.strokeColor = strokeRgb;
            doc.strokeWidth = strokeW;
            doc.strokeOverFill = false;
        }}
        doc.justification = ParagraphJustification.CENTER_JUSTIFY;
        textProp.setValue(doc);
        var xform = layer.property("ADBE Transform Group");
        xform.property("ADBE Position").setValue([posX, posY]);
        if (scaleX !== 100) {{
            xform.property("ADBE Scale").setValue([scaleX, 100]);
        }}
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

    function buildSubtitleComp(proj, subFolder, data, compW, compH, compDur, compFps) {{
        var sx = compW / (data["width"] || 1920);
        var sy = compH / (data["height"] || 1080);
        var comp = proj.items.addComp(
            data["comp_name"] || "歌紡ぎ 字幕",
            compW,
            compH,
            1.0,
            Math.max(compDur, data["duration"] || 1.0),
            compFps
        );
        comp.bgColor = [0, 0, 0];
        comp.parentFolder = subFolder;

        var lines = data["lines"] || [];
        var i, j, ln, beforeLayer, afterLayer, kItem, kLayer, rItem, rLayer;
        for (i = lines.length - 1; i >= 0; i--) {{
            ln = lines[i];
            rItem = ln["romaji"];
            if (rItem !== null && rItem !== undefined) {{
                rLayer = comp.layers.addText(rItem["text"]);
                rLayer.name = ln["id"] + "_Romaji";
                applyTextStyle(
                    rLayer, rItem["text"], data["font"], Math.round(rItem["size"] * sy),
                    [1, 1, 1], data["edge_rgb"], Math.min(2, data["outline"]),
                    rItem["x"] * sx, rItem["y"] * sy, 100
                );
                rLayer.inPoint = ln["begin"];
                rLayer.outPoint = ln["end"];
            }}

            beforeLayer = comp.layers.addText(ln["text"]);
            beforeLayer.name = ln["id"] + "_Before";
            applyTextStyle(
                beforeLayer, ln["text"], data["font"], Math.round(ln["size"] * sy),
                ln["before_rgb"], data["edge_rgb"], Math.round(data["outline"] * sy),
                ln["x"] * sx, ln["y"] * sy, 100
            );
            beforeLayer.inPoint = ln["begin"];
            beforeLayer.outPoint = ln["end"];

            afterLayer = comp.layers.addText(ln["text"]);
            afterLayer.name = ln["id"] + "_After";
            applyTextStyle(
                afterLayer, ln["text"], data["font"], Math.round(ln["size"] * sy),
                ln["after_rgb"], data["edge_rgb"], Math.round(data["outline"] * sy),
                ln["x"] * sx, ln["y"] * sy, 100
            );
            afterLayer.inPoint = ln["begin"];
            afterLayer.outPoint = ln["end"];
            addSweepMask(afterLayer, ln, Math.round(data["outline"] * sy));

            var spans = ln["inline_spans"] || [];
            var sIdx, spItem, hbLayer, haLayer;
            for (sIdx = 0; sIdx < spans.length; sIdx++) {{
                spItem = spans[sIdx];
                hbLayer = comp.layers.addText(ln["text"]);
                hbLayer.name = ln["id"] + "_HarmonyBefore_" + (sIdx + 1);
                applyTextStyle(
                    hbLayer, ln["text"], data["font"], Math.round(ln["size"] * sy),
                    spItem["before_rgb"], data["edge_rgb"], Math.round(data["outline"] * sy),
                    ln["x"] * sx, ln["y"] * sy, 100
                );
                hbLayer.inPoint = ln["begin"];
                hbLayer.outPoint = ln["end"];

                haLayer = comp.layers.addText(ln["text"]);
                haLayer.name = ln["id"] + "_HarmonyAfter_" + (sIdx + 1);
                applyTextStyle(
                    haLayer, ln["text"], data["font"], Math.round(ln["size"] * sy),
                    spItem["after_rgb"], data["edge_rgb"], Math.round(data["outline"] * sy),
                    ln["x"] * sx, ln["y"] * sy, 100
                );
                haLayer.inPoint = ln["begin"];
                haLayer.outPoint = ln["end"];
                addSpanMasks(hbLayer, haLayer, ln, spItem, Math.round(data["outline"] * sy));
            }}

            var kanas = ln["kana"] || [];
            for (j = kanas.length - 1; j >= 0; j--) {{
                kItem = kanas[j];
                kLayer = comp.layers.addText(kItem["text"]);
                kLayer.name = ln["id"] + "_Ruby_" + (j + 1);
                applyTextStyle(
                    kLayer, kItem["text"], data["font"], Math.round(kItem["size"] * sy),
                    [1, 1, 1], data["edge_rgb"], Math.min(2, data["outline"]),
                    kItem["x"] * sx, kItem["y"] * sy, kItem["scale_x"]
                );
                kLayer.inPoint = ln["begin"];
                kLayer.outPoint = ln["end"];
            }}
        }}
        return comp;
    }}

    {ae_layer_timing}

    app.beginUndoGroup("歌紡ぎ MAD + 字幕合并");
    try {{
        var rate = (IR.fps && IR.fps.den) ? (IR.fps.num / IR.fps.den) : (24000 / 1001);
        var width = (IR.resolution && IR.resolution.width) ? IR.resolution.width : 1920;
        var height = (IR.resolution && IR.resolution.height) ? IR.resolution.height : 1080;
        var subDur = (SUB_DATA && SUB_DATA["duration"]) ? SUB_DATA["duration"] : 0;
        var duration = Math.max(0.5, Math.round(Math.max(IR.duration_sec || 0, subDur) * 60) / 60);
        var masterFps = 60;

        var bin = project.items.addFolder("Media");
        var subBin = project.items.addFolder("Subtitles");

        function loadMedia(path) {{
            var source = project.importFile(new ImportOptions(File(path)));
            source.parentFolder = bin;
            return source;
        }}

        var sources = [];
        var i, j;
        for (i = 0; i < IR.media.videos.length; i++) {{
            var video = IR.media.videos[i];
            var source = loadMedia(video.path);
            try {{ if (!source.mainSource.isStill) source.mainSource.conformFrameRate = video.fps || rate; }} catch (e) {{}}
            sources.push(source);
        }}

        var cut = project.items.addComp("CUT", width, height, 1, Math.ceil(duration * rate) / rate, rate);
        var master = project.items.addComp("MASTER 60fps", width, height, 1, duration, masterFps);
        cut.preserveNestedFrameRate = false;

        kmBuildVideo(cut, sources, IR, rate, {video_plan});

        var audioTracks = IR.tracks.audio || [];
        var hasSolo = false;
        for (i = 0; i < audioTracks.length; i++) if (audioTracks[i].solo) hasSolo = true;
        for (i = 0; i < audioTracks.length; i++) {{
            var at = audioTracks[i];
            if (at.path) kmAddAudioLayer(master, loadMedia(at.path), at, duration, hasSolo);
        }}

        var picture = kmAddPicture(master, cut, IR, rate);
        picture.name = "MAD_CUT";

        // Build editable karaoke subtitle comp and stack on top of MASTER 60fps
        var subComp = buildSubtitleComp(project, subBin, SUB_DATA, width, height, duration, masterFps);
        var subLayer = master.layers.add(subComp);
        subLayer.name = "歌紡ぎ_字幕图层";
        subLayer.startTime = 0;

        for (i = 0; i < IR.markers.length; i++) {{
            var m = IR.markers[i];
            var mv = new MarkerValue(m.name || m.id);
            mv.comment = "kind=" + (m.kind || "cue");
            master.markerProperty.setValueAtTime(m.time, mv);
        }}

        master.openInViewer();
        project.save(output);
    }} finally {{
        app.endUndoGroup();
    }}
}})();
"""


def export_merged_ae_jsx(
    lrc_path: str | Path,
    output_jsx: str | Path,
    *,
    mad_project: dict[str, Any] | None = None,
    background_video: str | Path | None = None,
    audio_paths: list[str | Path] | None = None,
    style_kwargs: dict[str, Any] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Generate a single unified After Effects .jsx merging MAD timeline + editable karaoke subtitle comp."""
    lp = Path(lrc_path).resolve(strict=True)
    out = Path(output_jsx).resolve()
    if out.suffix.lower() != ".jsx":
        raise ValueError("AE 合并输出文件须为 .jsx 扩展名")
    if out.exists() and not overwrite:
        raise FileExistsError(f"输出脚本已存在，拒绝覆盖：{out}")

    if mad_project is not None:
        proj = ir.normalize_project(deepcopy(mad_project))
    elif background_video is not None and Path(background_video).is_file():
        proj = _build_minimal_project_from_video(background_video, audio_paths=audio_paths)
    else:
        raise ValueError("需要提供 MAD 工程或背景视频路径以进行 AE 自动合并。")

    lrc_text = lyrics.read_draft(lp)[0]
    sk = dict(style_kwargs or {})
    sub_plan = ae_lyrics.build_ae_timeline(
        lrc_text,
        fps=60.0,
        font=str(sk.get("font") or karaoke.Style.font),
        size=int(sk.get("size", karaoke.Style.size)),
        outline=int(sk.get("outline", karaoke.Style.outline)),
        before=str(sk.get("before") or karaoke.Style.before),
        after=str(sk.get("after") or karaoke.Style.after),
        edge=str(sk.get("edge") or karaoke.Style.edge),
        fit=bool(sk.get("fit", True)),
        reading=str(sk.get("reading") or "none"),
        singer_roles=sk.get("singer_roles"),
        comp_name=str(sk.get("comp_name") or "歌紡ぎ 字幕"),
    )

    # Merge lyric cues into IR markers if not already present
    _merge_lyric_markers(proj, lrc_text)

    ir_json = json.dumps(proj, ensure_ascii=True, separators=(",", ":"))
    sub_json = json.dumps(sub_plan, ensure_ascii=True, separators=(",", ":"))
    script = _MERGED_AE_TEMPLATE.format(ir_json=ir_json, sub_json=sub_json,
                                       video_plan=json.dumps(interchange.ae_video_plan(proj)),
                                       ae_layer_timing=interchange.AE_LAYER_TIMING_JS.strip())

    out.parent.mkdir(parents=True, exist_ok=True)
    if overwrite:
        out.write_text(script, encoding="utf-8-sig")
    else:
        with out.open("x", encoding="utf-8-sig") as fh:
            fh.write(script)

    return {
        "ok": True,
        "output": str(out),
        "format": "ae_merged_jsx",
        "comp_name": "MASTER 60fps",
        "subtitle_comp": sub_plan["comp_name"],
        "line_count": len(sub_plan["lines"]),
        "warnings": list(sub_plan.get("warnings") or []),
    }


# =============================================================================
# 2. Premiere Pro Unified Merged Bundle (FCP7 XML V1+V2+Markers + SRT + PR.jsx + AE Link)
# =============================================================================

def _merge_lyric_markers(proj: dict[str, Any], lrc_text: str) -> int:
    """Append karaoke lyric line markers into proj['markers'] without duplicating existing ones."""
    lines, _ = karaoke.parse_lrc(lrc_text)
    existing = proj.setdefault("markers", [])
    existing_keys = {(round(float(m.get("time", 0.0)), 2), str(m.get("name", ""))) for m in existing}
    added = 0
    for idx, ln in enumerate(lines, 1):
        t_start = round(ln.start / 100.0, 3)
        t_dur = round(max(0.0, (ln.end - ln.start) / 100.0), 3)
        name = ln.text.strip()[:48]
        key = (round(t_start, 2), name)
        if key in existing_keys:
            continue
        existing_keys.add(key)
        existing.append(
            {
                "id": f"lyr{idx:03d}",
                "time": t_start,
                "duration": t_dur,
                "name": name,
                "kind": "lyric",
                "color": "cyan",
            }
        )
        added += 1
    existing.sort(key=lambda m: float(m.get("time", 0.0)))
    return added


def inject_subtitle_track_into_fcp7_xml(
    xml_path: str | Path,
    subtitle_video_path: str | Path,
    *,
    duration_frames: int,
    width: int,
    height: int,
    timebase: int,
    ntsc: str,
    published_path: Path | None = None,
) -> Path:
    """Append a V2 transparent subtitle overlay track onto an exported FCP7 XML sequence."""
    xp = Path(xml_path).resolve(strict=True)
    sp = Path(subtitle_video_path).resolve(strict=True)
    if published_path is not None:
        sp = published_path
    tree = ET.parse(xp)
    root = tree.getroot()
    video_el = root.find("./sequence/media/video")
    if video_el is None:
        raise ValueError("FCP7 XML 中找不到 <video> 节点。")

    v2 = ET.SubElement(video_el, "track")
    ET.SubElement(v2, "enabled").text = "TRUE"
    ET.SubElement(v2, "locked").text = "FALSE"

    ci = ET.SubElement(v2, "clipitem", id="clipitem-subtitles-v2")
    ET.SubElement(ci, "name").text = f"歌紡ぎ 字幕轨 ({sp.name})"
    ET.SubElement(ci, "enabled").text = "TRUE"
    ET.SubElement(ci, "duration").text = str(duration_frames)
    c_rate = ET.SubElement(ci, "rate")
    ET.SubElement(c_rate, "timebase").text = str(timebase)
    ET.SubElement(c_rate, "ntsc").text = ntsc
    ET.SubElement(ci, "start").text = "0"
    ET.SubElement(ci, "end").text = str(duration_frames)
    ET.SubElement(ci, "in").text = "0"
    ET.SubElement(ci, "out").text = str(duration_frames)
    ET.SubElement(ci, "alphatype").text = "straight"

    f_el = ET.SubElement(ci, "file", id="file-subtitles-v2")
    ET.SubElement(f_el, "name").text = sp.name
    ET.SubElement(f_el, "pathurl").text = interchange._path_to_file_url(str(sp), localhost=True)
    f_rate = ET.SubElement(f_el, "rate")
    ET.SubElement(f_rate, "timebase").text = str(timebase)
    ET.SubElement(f_rate, "ntsc").text = ntsc
    ET.SubElement(f_el, "duration").text = str(duration_frames)
    f_media = ET.SubElement(f_el, "media")
    f_vid = ET.SubElement(f_media, "video")
    f_sc = ET.SubElement(f_vid, "samplecharacteristics")
    ET.SubElement(f_sc, "width").text = str(width)
    ET.SubElement(f_sc, "height").text = str(height)

    xp.write_text(interchange._pretty_xml(root, doctype="<!DOCTYPE xmeml>"), encoding="utf-8")
    return xp


_MERGED_PR_JSX_EXTRA = r"""
// --- Utatsumugi Auto-Merged Subtitle Assets (V2 Alpha Track & SRT Captions) ---
var subBin = project.rootItem.createBin("Subtitles");
var subImports = [];
if (plan.subtitle_mov && File(plan.subtitle_mov).exists) subImports.push(File(plan.subtitle_mov).fsName);
if (plan.subtitle_srt && File(plan.subtitle_srt).exists) subImports.push(File(plan.subtitle_srt).fsName);
if (subImports.length > 0) {
    project.importFiles(subImports, true, subBin, false);
    if (plan.subtitle_mov) {
        var movName = File(plan.subtitle_mov).name;
        for (var si = 0; si < subBin.children.numItems; si++) {
            var sItem = subBin.children[si];
            if (sItem.name === movName && seq.videoTracks.numTracks > 1) {
                seq.videoTracks[1].overwriteClip(sItem, "0");
                break;
            }
        }
    }
}
project.save();
"""


def export_merged_pr_bundle(
    lrc_path: str | Path,
    output_dir: str | Path,
    *,
    mad_project: dict[str, Any] | None = None,
    background_video: str | Path | None = None,
    audio_paths: list[str | Path] | None = None,
    nico_config: n3_model.NicoKaraConfig | None = None,
    style_kwargs: dict[str, Any] | None = None,
    singer_roles: dict[str, Any] | None = None,
    render_alpha_mov: bool = False,
    alpha_mov_path: str | Path | None = None,
    progress: Callable[[str], None] = lambda _m: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    """Export a merged Premiere Pro bundle (FCP7 XML with lyric markers & optional V2 alpha subtitle track + SRT + PR.jsx + AE Dynamic Link script)."""
    lp = Path(lrc_path).resolve(strict=True)
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    if mad_project is not None:
        proj = ir.normalize_project(deepcopy(mad_project))
    elif background_video is not None and Path(background_video).is_file():
        proj = _build_minimal_project_from_video(background_video, audio_paths=audio_paths)
    else:
        raise ValueError("需要提供 MAD 工程或背景视频路径以进行 PR 自动合并。")

    lrc_text = lyrics.read_draft(lp)[0]
    added_markers = _merge_lyric_markers(proj, lrc_text)

    sk = dict(style_kwargs or {})
    reading = str(sk.get("reading") or (nico_config.reading if nico_config else "none"))
    if reading not in ae_lyrics.SUPPORTED_READINGS:
        reading = "none"

    reuse_mov = bool(alpha_mov_path and Path(alpha_mov_path).is_file())
    make_mov = render_alpha_mov and not reuse_mov
    names = ["MAD_premiere_with_subtitles.xml", "MAD_premiere_subtitles.srt",
             "PR_with_Subtitles.jsx", "PR_with_Subtitles_via_AE.jsx", "MAD_with_Subtitles_AE.jsx"]
    if make_mov:
        names.append("MAD_subtitles_alpha.mov")
    if cancelled():
        raise InterruptedError("已取消导出")
    with interchange.staged_export(out_dir, names) as (stage, _):
        progress("正在导出 Premiere 合并工程 XML 与 SRT 字幕…")
        xml_out = interchange.export_fcp7_xml(proj, stage / "MAD_premiere_with_subtitles.xml")
        srt_out = write_karaoke_srt(lrc_text, stage / "MAD_premiere_subtitles.srt", reading=reading, overwrite=False)

        # Optional transparent straight-alpha QuickTime (.mov) subtitle track injected onto PR V2
        resolved_mov: Path | None = None
        if reuse_mov:
            resolved_mov = Path(alpha_mov_path).resolve()
        elif make_mov:
            cfg = nico_config if nico_config is not None else n3_model.default_config()
            fps = ir.fps_of(proj)
            w = int(proj["resolution"]["width"])
            h = int(proj["resolution"]["height"])
            dur = float(proj["duration_sec"])
            mov_target = stage / "MAD_subtitles_alpha.mov"
            resolved_mov = nico_renderer.render_alpha_overlay_subprocess(
                lp,
                mov_target,
                cfg,
                width=w,
                height=h,
                fps=fps,
                duration_sec=dur,
                singer_roles=singer_roles or sk.get("singer_roles"),
                progress=progress,
                cancelled=cancelled,
            )

        final_mov = out_dir / mov_target.name if make_mov else resolved_mov
        if resolved_mov is not None and resolved_mov.is_file():
            fps_num = int(proj["fps"]["num"])
            fps_den = int(proj["fps"]["den"])
            timebase = int(round(fps_num / fps_den))
            ntsc = "TRUE" if fps_den == 1001 else "FALSE"
            inject_subtitle_track_into_fcp7_xml(
                xml_out,
                resolved_mov,
                duration_frames=int(proj["duration_frames"]),
                width=int(proj["resolution"]["width"]),
                height=int(proj["resolution"]["height"]),
                timebase=timebase,
                ntsc=ntsc,
                published_path=final_mov,
            )

        # Companion merged PR.jsx (+ PR_via_AE.jsx) that imports V2 alpha MOV + SRT sidecar
        legacy = ir.to_legacy_timeline(proj)
        legacy["requires_retime_xml"] = any(c["speed"] != 1 for t in proj["tracks"]["video"] for c in t["clips"])
        legacy["subtitle_mov"] = str(final_mov) if resolved_mov else ""
        legacy["subtitle_srt"] = str(out_dir / srt_out.name)
        pr_body = (MAD_DIR / "PR.jsx").read_text(encoding="utf-8-sig")
        bridge_body = (MAD_DIR / "bridge.jsx").read_text(encoding="utf-8-sig")
        pr_jsx_out = stage / "PR_with_Subtitles.jsx"
        pr_jsx_out.write_text(
            "(function(){\nvar plan=" + json.dumps(legacy, ensure_ascii=False) + ";\n" + pr_body.rstrip() + "\n" + _MERGED_PR_JSX_EXTRA.strip() + "\n})();\n",
            encoding="utf-8-sig",
        )
        pr_bridge_out = stage / "PR_with_Subtitles_via_AE.jsx"
        pr_bridge_out.write_text(
            bridge_body.replace("/PR.jsx", "/PR_with_Subtitles.jsx"),
            encoding="utf-8-sig",
        )

        # Also write companion merged AE script for Adobe Dynamic Link workflow
        ae_out = stage / "MAD_with_Subtitles_AE.jsx"
        ae_res = export_merged_ae_jsx(
            lp,
            ae_out,
            mad_project=proj,
            style_kwargs=sk,
            overwrite=False,
        )

        if cancelled():
            raise InterruptedError("已取消导出")
    resolved_mov = final_mov
    progress("PR / AE 合并工程导出完成")
    return {
        "ok": True,
        "pr_xml": str(out_dir / xml_out.name),
        "srt": str(out_dir / srt_out.name),
        "pr_jsx": str(out_dir / pr_jsx_out.name),
        "pr_via_ae_jsx": str(out_dir / pr_bridge_out.name),
        "ae_jsx": str(out_dir / ae_out.name),
        "alpha_mov": str(resolved_mov) if resolved_mov else "",
        "has_v2_subtitle_track": bool(resolved_mov and resolved_mov.is_file()),
        "lyric_markers_added": added_markers,
        "warnings": interchange.export_warnings(proj, ("pr_xml", "pr_jsx")) + list(ae_res.get("warnings") or []),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="歌紡ぎ · PR / AE 剪辑工程与卡拉OK字幕自动合并 CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ae = sub.add_parser("ae", help="合并 MAD 剪辑工程与可编辑 AE 字幕合成 (.jsx)")
    p_ae.add_argument("lrc", type=Path, help="逐字打轴 LRC 文件")
    p_ae.add_argument("output", type=Path, help="输出合并后的 AE .jsx 路径")
    p_ae.add_argument("--mad", type=Path, default=None, help="MAD 工程 (.json / .xml / .fcpxml)")
    p_ae.add_argument("--video", type=Path, default=None, help="无 MAD 工程时可直接传入单背景视频")
    p_ae.add_argument("--audio", type=Path, action="append", default=[], help="配套音频路径（可重复）")
    p_ae.add_argument("--reading", default="none", choices=ae_lyrics.SUPPORTED_READINGS)
    p_ae.add_argument("--overwrite", action="store_true")

    p_pr = sub.add_parser("pr", help="合并导出 Premiere Pro XML (V1剪辑+可选V2透明字幕轨+歌词标记) + SRT + AE Dynamic Link 脚本")
    p_pr.add_argument("lrc", type=Path, help="逐字打轴 LRC 文件")
    p_pr.add_argument("output_dir", type=Path, help="输出目录")
    p_pr.add_argument("--mad", type=Path, default=None, help="MAD 工程 (.json / .xml / .fcpxml)")
    p_pr.add_argument("--video", type=Path, default=None, help="无 MAD 工程时可直接传入单背景视频")
    p_pr.add_argument("--audio", type=Path, action="append", default=[], help="配套音频路径（可重复）")
    p_pr.add_argument("--reading", default="none", choices=ae_lyrics.SUPPORTED_READINGS)
    p_pr.add_argument("--render-alpha-mov", action="store_true", help="渲染透明 Alpha .mov 字幕轨并自动挂载到 PR V2")
    p_pr.add_argument("--alpha-mov", type=Path, default=None, help="复用已渲染的透明字幕 .mov 到 PR V2")

    args = parser.parse_args(argv)
    try:
        mad_proj = interchange.import_nle(args.mad) if args.mad else None
        if args.cmd == "ae":
            res = export_merged_ae_jsx(
                args.lrc,
                args.output,
                mad_project=mad_proj,
                background_video=args.video,
                audio_paths=args.audio,
                style_kwargs={"reading": args.reading},
                overwrite=args.overwrite,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "pr":
            res = export_merged_pr_bundle(
                args.lrc,
                args.output_dir,
                mad_project=mad_proj,
                background_video=args.video,
                audio_paths=args.audio,
                style_kwargs={"reading": args.reading},
                render_alpha_mov=args.render_alpha_mov,
                alpha_mov_path=args.alpha_mov,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
