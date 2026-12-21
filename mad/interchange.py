"""Cross-NLE project interchange for Premiere Pro, After Effects, DaVinci Resolve, and Adobe Audition."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from tempfile import TemporaryDirectory
import os
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import quote, unquote, urlparse
import xml.etree.ElementTree as ET
from xml.dom import minidom

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import project_ir as ir
from atomic_files import publish_new_files, write_text_atomic
from transition_timing import safe_tail, tail_timing, transition_frames


@contextmanager
def staged_export(folder: Path, names, *, versioned=False):
    """Build on the destination volume and publish only complete, new files."""
    folder.mkdir(parents=True, exist_ok=True)
    names = tuple(names)
    conflict = next((n for n in names if os.path.lexists(folder / n)), None)
    if conflict:
        if not versioned:
            raise FileExistsError(f"已有 {conflict}，请另选空目录，原文件已保留。")
        from uuid import uuid4
        folder = folder / ("MAD_" + uuid4().hex[:10])
        folder.mkdir()
    with TemporaryDirectory(dir=folder, prefix=".export-") as tmp:
        stage = Path(tmp)
        yield stage, folder
        publish_new_files(stage, folder, names)


_EDIT_DEFAULTS = dict(transition_in=0, transition_out=0, scale=100.0, opacity=1.0, speed=1.0)


def _pr_audio_bounds(track, fps, fallback_duration):
    offset = float(track.get("offset_sec", 0.0))
    trim = float(track.get("source_in_sec", 0.0)) + max(0.0, -offset)
    end = float(track.get("duration_sec") or fallback_duration)
    first, last = round(trim * fps), max(1, round(end * fps))
    if trim >= end or first >= last:
        return None
    # Keep the source trim on the nearest frame. PR hears the difference
    # between start and in, so round that delay once, not both ends separately.
    delay = max(0.0, offset) - trim
    return max(0, first + round(delay * fps)), first, last


def _pr_dissolves(project, clips, fps):
    """Yield incoming clip index, requested frames, usable handle and XML length."""
    videos = project["media"]["videos"]
    library = None
    for i, (left, right) in enumerate(zip(clips, clips[1:]), 1):
        requested = transition_frames(left, right, fps, fps)
        if not requested:
            continue
        video = videos[left["source"]] if 0 <= left["source"] < len(videos) else None
        if not video or not _pr_retime_supported(left, video, fps):
            yield i, requested, None, requested
            continue
        limit = video.get("duration_frames")
        inside_file = False
        if left.get("shot"):
            if library is None:
                library = ir.load_shot_library(project)
            shot = library.get(left["shot"])
            if (shot and shot.get("source") == left["source"]
                    and shot["start"] <= left["frame"] < shot["end"]
                    and (not limit or shot["end"] < limit)):
                limit = shot["end"]
                inside_file = True
        available = None
        written = requested
        if limit:
            # Premiere holds at EOF, but samples straight through an internal
            # shot boundary. Use the same snapped in-point as _write_pr_retime.
            speed = float(left.get("speed", 1))
            start = round(left["frame"] / speed)
            available = max(0, math.floor(limit / speed + 1e-7) - start - left["length"])
            if inside_file and available < requested:
                written = available if available >= 2 else 0
        yield i, requested, available, written


def _pr_dissolve_warnings(project, fps):
    shortages = []
    has_transition = False
    for track in project["tracks"]["video"]:
        clips = track["clips"]
        for i, requested, available, written in _pr_dissolves(project, clips, fps):
            has_transition = True
            if available is None or available >= requested:
                continue
            left, right = clips[i - 1], clips[i]
            action = "保留原时长，文件末尾可能停帧"
            if written < requested:
                action = f"缩短至 {written} 帧" if written else "改为硬切"
            shortages.append(f'{left["id"]} → {right["id"]}（切点 F{right["start"]}，需 {requested} 帧，余 {available} 帧）{action}')
    if not has_transition:
        return []
    messages = ["PR 原生叠化从切点开始，需检查前镜尾部余量。PR 不会自动按镜头库放慢尾部。"]
    if shortages:
        messages.append(f"PR XML 有 {len(shortages)} 处前镜剩余画面不足，原工程不变。"
                        + "、".join(shortages[:5]) + ("等" if len(shortages) > 5 else ""))
    return messages


def export_warnings(project, targets):
    """Report limitations of external playback separately from IR round-trip data."""
    warnings = []
    clips = [c for track in project["tracks"]["video"] for c in track["clips"]]
    retimed = [c for c in clips if c.get("speed", 1) != 1]
    if "pr_jsx" in targets:
        if len(project["tracks"]["audio"]) > 1:
            warnings.append("PR JSX 只使用首条音轨，多轨请导入 XML。")
        if retimed:
            warnings.append("旧 PR JSX 脚本不会执行变速；请直接导入 Premiere FCP7 XML。")
    if "pr_xml" in targets:
        videos = project["media"]["videos"]
        fps = ir.fps_of(project)
        warnings.extend(_pr_dissolve_warnings(project, fps))
        if any(t.get("solo") for t in project["tracks"]["audio"]):
            warnings.append("PR XML 会将独听（Solo）转换为其他音轨静音。要继续调整独听状态，请保留原工程。")
        for track in project["tracks"]["audio"]:
            if _pr_audio_bounds(track, fps, project["duration_sec"]) is None:
                warnings.append(f'PR XML 跳过音轨 {track["id"]}，偏移和裁剪后没有可写入的音频帧。')
        if any(not 0 <= c["source"] < len(videos) or not _pr_retime_supported(c, videos[c["source"]], fps)
               for c in retimed):
            warnings.append("不支持原生写入跨帧率或非正向变速；这类片段仅在备注保留参数。请先统一素材帧率。")
    if {"pr_xml", "fcpxml"}.intersection(targets):
        if any(c.get("opacity", 1) != 1 or c.get("transition_out") or c.get("transition_in")
               or c.get("effect_params") for c in clips) or ("fcpxml" in targets and retimed):
            warnings.append("部分剪辑参数依赖 XML 备注回读，外部软件可能无法还原，请保留 JSON 母版。")
    return warnings


def _edit_tag(clip):
    # Preserve values the interchange formats cannot represent identically.
    edits = {k: clip[k] for k, default in _EDIT_DEFAULTS.items() if clip.get(k, default) != default}
    if clip.get("effect_params"):
        edits["effect_params"] = clip["effect_params"]
    if not edits:
        return ""
    return "|KM_EDIT=" + quote(json.dumps(edits, ensure_ascii=False, separators=(",", ":")), safe="")


def _read_edits(text, element):
    values = dict(_EDIT_DEFAULTS, effect_params={})
    tag = next((p[8:] for p in text.split("|") if p.startswith("KM_EDIT=")), "")
    if tag:
        try:
            data = json.loads(unquote(tag))
            if isinstance(data, dict):
                for k, default in _EDIT_DEFAULTS.items():
                    val = data.get(k)
                    if type(val) in (int, float) and math.isfinite(val) and val >= 0:
                        if (k in ("scale", "speed") and not val) or (k == "opacity" and val > 1):
                            continue
                        values[k] = type(default)(val)
                if isinstance(data.get("effect_params"), dict):
                    values["effect_params"] = data["effect_params"]
        except (ValueError, OverflowError, RecursionError):
            pass
    # Prefer native static scale when edited in another application.
    transform = element.find("adjust-transform")
    try:
        if transform is not None:
            scales = [float(v) for v in transform.get("scale", "").split()]
            if len(scales) == 2 and scales[0] == scales[1]:
                native = scales[0] * 100
                if math.isfinite(native) and native > 0 and abs(native - values["scale"]) > .050001:
                    values["scale"] = native
        else:
            raw = element.findtext("./filter/effect/parameter[parameterid='scale']/value")
            if raw and math.isfinite(float(raw)) and float(raw) > 0 and abs(float(raw) - values["scale"]) > .005001:
                values["scale"] = float(raw)
    except ValueError:
        pass
    return values


def _pretty_xml(elem: ET.Element, doctype: str | None = None) -> str:
    raw = ET.tostring(elem, encoding="utf-8")
    parsed = minidom.parseString(raw)
    body = parsed.toprettyxml(indent="  ", encoding="utf-8").decode("utf-8")
    if doctype:
        lines = body.splitlines()
        if lines and lines[0].startswith("<?xml"):
            lines.insert(1, doctype)
            return "\n".join(lines) + "\n"
    return body


def _path_to_file_url(path_str: str, localhost: bool = True) -> str:
    p = Path(path_str).resolve() if path_str else Path(".")
    posix = p.as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    encoded = quote(posix, safe="/:")
    return f"file://localhost{encoded}" if localhost else f"file://{encoded}"


def _file_url_to_path(url: str) -> str:
    if not url:
        return ""
    if not url.lower().startswith("file:"):
        return url
    parsed = urlparse(url)
    raw = unquote(parsed.path)
    # Strip leading slash before Windows drive letter: /D:/foo -> D:/foo
    if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
        raw = raw[1:]
    return str(Path(raw))


def _rational_time(frames: int, fps_num: int, fps_den: int) -> str:
    if frames == 0:
        return "0s"
    frac = Fraction(frames * fps_den, fps_num)
    if frac.denominator == 1:
        return f"{frac.numerator}s"
    return f"{frac.numerator}/{frac.denominator}s"


def _sec_to_rational(sec: float, fps_num: int, fps_den: int) -> str:
    frames = int(round(sec * fps_num / fps_den))
    return _rational_time(frames, fps_num, fps_den)


def _parse_fcpxml_time(raw: str | None) -> float:
    if not raw:
        return 0.0
    text = raw.strip().rstrip("s")
    if "/" in text:
        num, den = text.split("/", 1)
        d = float(den)
        return float(num) / d if d else 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def _db_to_linear(db: float) -> float:
    return float(10.0 ** (db / 20.0))


def _linear_to_db(val: float) -> float:
    if val <= 1e-6:
        return -96.0
    return round(20.0 * math.log10(val), 2)


def _frames_to_smpte(frames: int, timebase: int = 24) -> str:
    frames = max(0, int(frames))
    ff = frames % timebase
    total_s = frames // timebase
    ss = total_s % 60
    mm = (total_s // 60) % 60
    hh = total_s // 3600
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


# =============================================================================
# 1. Final Cut Pro 7 XML (xmeml v5)  <-->  Premiere Pro & DaVinci Resolve
# =============================================================================

def _pr_retime_supported(clip, video, fps):
    speed = float(clip.get("speed", 1))
    return math.isfinite(speed) and speed > 0 and math.isclose(
        float(video.get("fps") or fps), fps, rel_tol=0, abs_tol=.001
    )


def _write_pr_retime(ci, *, speed, source_in, length, source_length, fps_num, fps_den):
    """FCP7 clip in/out are in the retimed clock, not raw source frames."""
    # The four virtual points follow the Apple XMEML spec. Premiere 24 was
    # also verified by rendering frame motion; a scalar speed alone shifts
    # the source anchor even though Premiere reports the requested percentage.
    # Premiere normalizes fractional graph points. A shifted origin makes
    # that normalization change the speed, so use the nearest warped frame
    # on a line through zero. The IR keeps the unsnapped source in-point.
    tin = round(source_in / speed)
    tout = tin + length
    tend = max(tout, math.ceil(source_length / speed))
    for tag, value in (("in", tin), ("out", tout), ("duration", tend)):
        ci.find(tag).text = str(value)
    ticks = 254_016_000_000 * fps_den / fps_num
    ET.SubElement(ci, "pproTicksIn").text = str(round(tin * speed * ticks))
    ET.SubElement(ci, "pproTicksOut").text = str(round(tout * speed * ticks))

    effect = ET.SubElement(ET.SubElement(ci, "filter"), "effect")
    for key, value in (("name", "Time Remap"), ("effectid", "timeremap"),
                       ("effectcategory", "motion"), ("effecttype", "motion"), ("mediatype", "video")):
        ET.SubElement(effect, key).text = value

    def parameter(key, value=None):
        p = ET.SubElement(effect, "parameter", authoringApp="PremierePro")
        ET.SubElement(p, "parameterid").text = key
        ET.SubElement(p, "name").text = key
        if value is not None:
            ET.SubElement(p, "value").text = value
        return p

    for key, value in (("variablespeed", "0"), ("speed", f"{speed * 100:.9g}"),
                       ("reverse", "FALSE"), ("frameblending", "FALSE")):
        parameter(key, value)
    graph = parameter("graphdict")
    points = {}
    for frame, flag in ((0, "speedkfstart"), (tin, "speedkfin"),
                        (tout, "speedkfout"), (tend, "speedkfend")):
        points.setdefault(frame, []).append(flag)
    for frame, flags in points.items():
        point = ET.SubElement(graph, "keyframe")
        ET.SubElement(point, "when").text = str(frame)
        ET.SubElement(point, "value").text = f"{frame * speed:.10g}"
        ET.SubElement(point, "speedvirtualkf").text = "TRUE"
        for flag in flags:
            ET.SubElement(point, flag).text = "TRUE"
    return tin


def _read_pr_constant_retime(ci, preroll, length):
    """Recover the source in-point without mistaking warped in for media time."""
    effect = ci.find("./filter/effect[effectid='timeremap']")
    if effect is None:
        return None
    values = {p.findtext("parameterid"): p for p in effect.findall("parameter")}
    try:
        if values.get("variablespeed") is not None:
            if values["variablespeed"].findtext("value", "0").upper() not in ("0", "FALSE"):
                return None
        if values.get("reverse") is not None and values["reverse"].findtext("value") == "TRUE":
            return None
        speed = float(values["speed"].findtext("value")) / 100
        if not math.isfinite(speed) or speed <= 0:
            return None
        graph = values.get("graphdict")
        if graph is None:
            return None
        src_in = float(graph.findtext("./keyframe[speedkfin='TRUE']/value")) + preroll * speed
        # Premiere rounds the pre-cut handle in the retimed clock. If only
        # the incoming edge is extended, the clean out anchor avoids rounding
        # twice. Ignore inconsistent anchors from unrelated time maps.
        out = graph.findtext("./keyframe[speedkfout='TRUE']/value")
        if preroll and ci.findtext("end") != "-1" and out:
            from_end = float(out) - length * speed
            if from_end >= 0 and abs(from_end - src_in) <= 1 + 2 * speed:
                src_in = from_end
        if math.isfinite(src_in) and src_in >= 0:
            return src_in, speed
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def export_fcp7_xml(project: dict[str, Any], output_path: str | Path) -> Path:
    """Export standard FCP 7 XML (xmeml v5) natively importable by Premiere Pro and DaVinci Resolve."""
    proj = ir.normalize_project(project)
    fps_num = proj["fps"]["num"]
    fps_den = proj["fps"]["den"]
    fps = fps_num / fps_den
    timebase = int(round(fps))
    ntsc = "TRUE" if fps_den == 1001 else "FALSE"
    width = proj["resolution"]["width"]
    height = proj["resolution"]["height"]
    sr = proj["sample_rate"]

    xmeml = ET.Element("xmeml", version="5")
    seq = ET.SubElement(xmeml, "sequence", id="sequence-1")
    ET.SubElement(seq, "name").text = proj["name"]
    ET.SubElement(seq, "duration").text = str(proj["duration_frames"])

    rate = ET.SubElement(seq, "rate")
    ET.SubElement(rate, "timebase").text = str(timebase)
    ET.SubElement(rate, "ntsc").text = ntsc

    tc = ET.SubElement(seq, "timecode")
    tc_rate = ET.SubElement(tc, "rate")
    ET.SubElement(tc_rate, "timebase").text = str(timebase)
    ET.SubElement(tc_rate, "ntsc").text = ntsc
    ET.SubElement(tc, "string").text = "00:00:00:00"
    ET.SubElement(tc, "frame").text = "0"
    ET.SubElement(tc, "displayformat").text = "NDF"

    media = ET.SubElement(seq, "media")

    # Video track
    video_el = ET.SubElement(media, "video")
    fmt = ET.SubElement(video_el, "format")
    sc = ET.SubElement(fmt, "samplecharacteristics")
    sc_rate = ET.SubElement(sc, "rate")
    ET.SubElement(sc_rate, "timebase").text = str(timebase)
    ET.SubElement(sc_rate, "ntsc").text = ntsc
    ET.SubElement(sc, "width").text = str(width)
    ET.SubElement(sc, "height").text = str(height)
    ET.SubElement(sc, "anamorphic").text = "FALSE"
    ET.SubElement(sc, "pixelaspectratio").text = "square"
    ET.SubElement(sc, "fielddominance").text = "none"

    vtrack = ET.SubElement(video_el, "track")
    defined_files: set[str] = set()
    videos = proj["media"]["videos"]
    vclips = proj["tracks"]["video"][0]["clips"] if proj["tracks"]["video"] else []
    dissolves = {i: written for i, _, _, written in _pr_dissolves(proj, vclips, fps)}

    for idx, c in enumerate(vclips):
        src_idx = int(c.get("source", 0))
        vinfo = videos[src_idx] if 0 <= src_idx < len(videos) else {"id": "v1", "path": "", "duration_frames": 86400}
        file_id = f"file-v-{src_idx + 1}"

        # Optional cross-dissolve transition between previous clip and this clip
        trans_frames = dissolves.get(idx, 0)
        if trans_frames:
            ti = ET.SubElement(vtrack, "transitionitem")
            ET.SubElement(ti, "start").text = str(c["start"])
            ET.SubElement(ti, "end").text = str(c["start"] + trans_frames)
            ET.SubElement(ti, "alignment").text = "start"
            ET.SubElement(ti, "cutPointTicks").text = "0"
            t_rate = ET.SubElement(ti, "rate")
            ET.SubElement(t_rate, "timebase").text = str(timebase)
            ET.SubElement(t_rate, "ntsc").text = ntsc
            eff = ET.SubElement(ti, "effect")
            ET.SubElement(eff, "name").text = "Cross Dissolve"
            ET.SubElement(eff, "effectid").text = "Cross Dissolve"
            ET.SubElement(eff, "effectcategory").text = "Dissolve"
            ET.SubElement(eff, "effecttype").text = "transition"
            ET.SubElement(eff, "mediatype").text = "video"

        ci = ET.SubElement(vtrack, "clipitem", id=f"clipitem-{c['id']}")
        ET.SubElement(ci, "name").text = f"{c['id']} {c.get('shot', '')} {c.get('lyric', '')}".strip()
        ET.SubElement(ci, "enabled").text = "TRUE"
        media_length = int(vinfo.get("duration_frames") or 0) or int(c["frame"]) + int(c["length"]) + 240
        ET.SubElement(ci, "duration").text = str(media_length)
        c_rate = ET.SubElement(ci, "rate")
        ET.SubElement(c_rate, "timebase").text = str(timebase)
        ET.SubElement(c_rate, "ntsc").text = ntsc
        ET.SubElement(ci, "start").text = str(int(c["start"]))
        ET.SubElement(ci, "end").text = str(int(c["start"]) + int(c["length"]))
        motion_in = int(c["frame"])
        ET.SubElement(ci, "in").text = str(motion_in)
        ET.SubElement(ci, "out").text = str(motion_in + int(c["length"]))
        native_retime = c["speed"] != 1 and _pr_retime_supported(c, vinfo, fps)
        if native_retime:
            motion_in = _write_pr_retime(ci, speed=c["speed"], source_in=motion_in, length=c["length"],
                                         source_length=media_length, fps_num=fps_num, fps_den=fps_den)

        f_el = ET.SubElement(ci, "file", id=file_id)
        if file_id not in defined_files:
            defined_files.add(file_id)
            ET.SubElement(f_el, "name").text = Path(vinfo["path"]).name if vinfo.get("path") else f"video_{src_idx + 1}.mp4"
            ET.SubElement(f_el, "pathurl").text = _path_to_file_url(vinfo.get("path", ""), localhost=True)
            f_rate = ET.SubElement(f_el, "rate")
            ET.SubElement(f_rate, "timebase").text = str(timebase)
            ET.SubElement(f_rate, "ntsc").text = ntsc
            ET.SubElement(f_el, "duration").text = str(media_length)
            f_media = ET.SubElement(f_el, "media")
            f_vid = ET.SubElement(f_media, "video")
            f_sc = ET.SubElement(f_vid, "samplecharacteristics")
            ET.SubElement(f_sc, "width").text = str(vinfo.get("width", width))
            ET.SubElement(f_sc, "height").text = str(vinfo.get("height", height))

        # Encode KaraokeMAD metadata in comments for lossless round-trip
        comments = ET.SubElement(ci, "comments")
        keep_source = f"|KM_SOURCE_FRAME={c['frame']}" if native_retime else ""
        ET.SubElement(comments, "mastercomment1").text = (f"KM_SHOT={c.get('shot', '')}|KM_EFFECT={c.get('effect', 'cut')}|KM_LYRIC={c.get('lyric', '')}"
                                                      + _edit_tag(c) + keep_source)
        if c.get("note"):
            ET.SubElement(comments, "mastercomment2").text = c["note"]

        # Basic Motion Scale filter for 'push' or custom scale
        if c.get("effect") == "push" or abs(float(c.get("scale", 100.0)) - 100.0) > 0.01:
            flt = ET.SubElement(ci, "filter")
            eff = ET.SubElement(flt, "effect")
            ET.SubElement(eff, "name").text = "Basic Motion"
            ET.SubElement(eff, "effectid").text = "basic"
            ET.SubElement(eff, "effectcategory").text = "motion"
            ET.SubElement(eff, "effecttype").text = "motion"
            ET.SubElement(eff, "mediatype").text = "video"
            param = ET.SubElement(eff, "parameter")
            ET.SubElement(param, "parameterid").text = "scale"
            ET.SubElement(param, "name").text = "Scale"
            ET.SubElement(param, "value").text = f"{float(c.get('scale', 100.0)):.2f}"
            if c.get("effect") == "push":
                steps = 4
                for j in range(steps + 1):
                    kf = ET.SubElement(param, "keyframe")
                    kf_frame = motion_in + round((int(c["length"]) - 1) * j / steps)
                    scale_v = c["scale"] * (1.02 - .02 * math.cos(math.pi * j / steps))
                    ET.SubElement(kf, "when").text = str(kf_frame)
                    ET.SubElement(kf, "value").text = f"{scale_v:.3f}"

    # Audio tracks (with offset_sec and LUFS gain_db)
    audio_el = ET.SubElement(media, "audio")
    ET.SubElement(audio_el, "numOutputChannels").text = "2"
    afmt = ET.SubElement(audio_el, "format")
    asc = ET.SubElement(afmt, "samplecharacteristics")
    ET.SubElement(asc, "depth").text = "24"
    ET.SubElement(asc, "samplerate").text = str(sr)

    audio_meta = {a["path"]: a for a in proj["media"]["audios"]}
    audio_tracks = proj["tracks"]["audio"]
    # Match the monitor and AE even when the soloed track is muted or fully
    # trimmed. A missing solo must never turn the rest of the mix back on.
    has_solo = any(track.get("solo") for track in audio_tracks)
    for a_idx, at in enumerate(audio_tracks):
        info = audio_meta.get(at.get("path"), {})
        stereo = info.get("channels", 2) >= 2
        file_id = f"file-a-{a_idx + 1}"
        # Negative offsets can trim away the entire track. Do not invent a
        # frame past EOF or allocate empty stereo ports before the next track.
        bounds = _pr_audio_bounds(at, fps, proj["duration_sec"])
        if bounds is None:
            continue
        tl_start_frame, in_frame, dur_frames = bounds
        out_frame = dur_frames
        tl_end_frame = tl_start_frame + (out_frame - in_frame)

        track_number = len(audio_el.findall("track")) + 1
        atrack = ET.SubElement(audio_el, "track")
        muted = at.get("mute") or (has_solo and not at.get("solo"))
        enabled = "FALSE" if muted else "TRUE"
        ET.SubElement(atrack, "enabled").text = enabled
        aci = ET.SubElement(atrack, "clipitem", id=f"audioitem-{at['id']}")
        ET.SubElement(aci, "name").text = at.get("name") or at["id"]
        ET.SubElement(aci, "enabled").text = enabled
        ET.SubElement(aci, "duration").text = str(dur_frames)
        a_rate = ET.SubElement(aci, "rate")
        ET.SubElement(a_rate, "timebase").text = str(timebase)
        ET.SubElement(a_rate, "ntsc").text = ntsc
        ET.SubElement(aci, "start").text = str(tl_start_frame)
        ET.SubElement(aci, "end").text = str(tl_end_frame)
        ET.SubElement(aci, "in").text = str(in_frame)
        ET.SubElement(aci, "out").text = str(out_frame)

        af_el = ET.SubElement(aci, "file", id=file_id)
        ET.SubElement(af_el, "name").text = Path(at["path"]).name if at.get("path") else f"{at['id']}.wav"
        ET.SubElement(af_el, "pathurl").text = _path_to_file_url(at.get("path", ""), localhost=True)
        af_rate = ET.SubElement(af_el, "rate")
        ET.SubElement(af_rate, "timebase").text = str(timebase)
        ET.SubElement(af_rate, "ntsc").text = ntsc
        ET.SubElement(af_el, "duration").text = str(dur_frames)
        af_media = ET.SubElement(af_el, "media")
        for channel in range(1, 3 if stereo else 2):
            af_aud = ET.SubElement(af_media, "audio")
            ET.SubElement(af_aud, "channelcount").text = "1"
            if stereo:
                ET.SubElement(af_aud, "layout").text = "stereo"
                channel_el = ET.SubElement(af_aud, "audiochannel")
                ET.SubElement(channel_el, "sourcechannel").text = str(channel)
                ET.SubElement(channel_el, "channellabel").text = "left" if channel == 1 else "right"
            sample = ET.SubElement(af_aud, "samplecharacteristics")
            ET.SubElement(sample, "samplerate").text = str(info.get("sample_rate") or sr)

        st = ET.SubElement(aci, "sourcetrack")
        ET.SubElement(st, "mediatype").text = "audio"
        ET.SubElement(st, "trackindex").text = "1"

        # Audio gain level
        gain_db = float(at.get("gain_db", 0.0))
        flt = ET.SubElement(aci, "filter")
        eff = ET.SubElement(flt, "effect")
        ET.SubElement(eff, "name").text = "Audio Levels"
        ET.SubElement(eff, "effectid").text = "audiolevels"
        ET.SubElement(eff, "effectcategory").text = "audiolevels"
        ET.SubElement(eff, "effecttype").text = "audiolevels"
        ET.SubElement(eff, "mediatype").text = "audio"
        param = ET.SubElement(eff, "parameter")
        ET.SubElement(param, "parameterid").text = "level"
        ET.SubElement(param, "name").text = "Level"
        ET.SubElement(param, "value").text = f"{_db_to_linear(gain_db):.6f}"

        if stereo:
            # FCP XML stereo is a linked pair. Premiere 24 imports a lone
            # sourcetrack=1 as mono even when its file advertises two channels.
            right_track = deepcopy(atrack)
            audio_el.append(right_track)
            right = right_track.find("clipitem")
            right.set("id", aci.get("id") + "-right")
            right.find("./sourcetrack/trackindex").text = "2"
            right_file = right.find("file")
            right_file.clear()
            right_file.set("id", file_id)
            for channel, (track, member) in enumerate(((atrack, aci), (right_track, right)), 1):
                track.attrib.update(premiereTrackType="Stereo", totalExplodedTrackCount="2",
                                    currentExplodedTrackIndex=str(channel - 1))
                member.set("premiereChannelType", "stereo")
                ET.SubElement(track, "outputchannelindex").text = str(channel)
                for pair_channel, pair in enumerate((aci, right)):
                    link = ET.SubElement(member, "link")
                    ET.SubElement(link, "linkclipref").text = pair.get("id")
                    ET.SubElement(link, "mediatype").text = "audio"
                    ET.SubElement(link, "trackindex").text = str(track_number + pair_channel)
                    ET.SubElement(link, "clipindex").text = "1"
                    ET.SubElement(link, "groupindex").text = "1"

    # Sequence markers (lyrics / beats / cues)
    for m in proj["markers"]:
        mk = ET.SubElement(seq, "marker")
        ET.SubElement(mk, "name").text = m["name"]
        ET.SubElement(mk, "comment").text = f"kind={m.get('kind', 'cue')}"
        f_in = int(round(float(m["time"]) * fps))
        f_out = f_in + int(round(float(m.get("duration", 0.0)) * fps)) if m.get("duration") else -1
        ET.SubElement(mk, "in").text = str(f_in)
        ET.SubElement(mk, "out").text = str(f_out)

    out_path = Path(output_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(out_path, _pretty_xml(xmeml, doctype="<!DOCTYPE xmeml>"))
    return out_path


def _pr_video_items(track, fps):
    """Resolve Premiere's -1 bounds and exclude the incoming pre-cut handle."""
    items = [e for e in track if e.tag in ("clipitem", "transitionitem")]
    cuts = {}
    for i, item in enumerate(items):
        if item.tag != "transitionitem":
            continue
        first, last = (int(float(item.findtext(k))) for k in ("start", "end"))
        alignment = item.findtext("alignment", "center")
        ticks = item.findtext("cutPointTicks")
        if ticks is not None:
            cut = first + round(int(ticks) * fps / 254_016_000_000)
        elif alignment in ("start", "start-black"):
            cut = first
        elif alignment in ("end", "end-black"):
            cut = last
        else:
            cut = first + (last - first) // 2
        if not 0 <= first <= cut <= last:
            raise ValueError("XML 转场的切点超出范围，请核对原序列。")
        dissolve = item.findtext("effect/effectid", "").lower() == "cross dissolve"
        cuts[i] = (cut, cut - first, last - first if dissolve else 0)
    for i, item in enumerate(items):
        if item.tag != "clipitem":
            continue
        start, end = (int(float(item.findtext(k) or 0)) for k in ("start", "end"))
        preroll = blend = 0
        if start == -1 and i - 1 in cuts:
            start, preroll, blend = cuts[i - 1]
        if end == -1 and i + 1 in cuts:
            end = cuts[i + 1][0]
        if start == -1 or end == -1:
            raise ValueError("XML 剪辑缺少对应的转场边界，请核对原序列。")
        yield item, start, end, preroll, blend


def _fcp7_audio_tracks(seq):
    tracks = seq.findall("./media/audio/track")
    skip = set()
    for i, left in enumerate(tracks):
        if i in skip:
            continue
        first = left.find("clipitem")
        if first is None:
            continue
        yield left, first
        if i + 1 == len(tracks):
            continue
        right = tracks[i + 1]
        second = right.find("clipitem")
        if (second is None or len(left.findall("clipitem")) != 1 or len(right.findall("clipitem")) != 1
                or left.get("totalExplodedTrackCount") != "2" or right.get("totalExplodedTrackCount") != "2"
                or left.get("currentExplodedTrackIndex") != "0" or right.get("currentExplodedTrackIndex") != "1"
                or first.findtext("sourcetrack/trackindex") != "1"
                or second.findtext("sourcetrack/trackindex") != "2"):
            continue
        ids = {first.get("id"), second.get("id")}
        left_file, right_file = first.find("file"), second.find("file")
        if (len(ids) != 2 or None in ids or left_file is None or right_file is None
                or not left_file.get("id") or left_file.get("id") != right_file.get("id")
                or {e.text for e in first.findall("link/linkclipref")} != ids
                or {e.text for e in second.findall("link/linkclipref")} != ids):
            continue
        compare = ("start", "end", "in", "out", "enabled", "pproTicksIn", "pproTicksOut",
                   ".//parameter[parameterid='level']/value")
        if (all(first.findtext(key) == second.findtext(key) for key in compare)
                and left.findtext("enabled") == right.findtext("enabled")):
            skip.add(i + 1)


def import_fcp7_xml(xml_path: str | Path) -> dict[str, Any]:
    """Parse an FCP 7 XML (xmeml) exported from Premiere Pro / DaVinci Resolve into karaokemad.timeline.v1."""
    path = Path(xml_path).resolve(strict=True)
    root = ET.parse(path).getroot()
    seq = root.find(".//sequence")
    if seq is None:
        raise ValueError("XML 中找不到 <sequence> 节点。")

    name = (seq.findtext("name") or path.stem).strip()
    proj = ir.new_empty_project(name=name)

    tb = int(float(seq.findtext("./rate/timebase") or 24))
    ntsc = (seq.findtext("./rate/ntsc") or "TRUE").strip().upper() == "TRUE"
    if ntsc:
        proj["fps"] = {"num": tb * 1000, "den": 1001}
    else:
        proj["fps"] = {"num": tb, "den": 1}
    fps = ir.fps_of(proj)

    width = seq.findtext("./media/video/format/samplecharacteristics/width")
    height = seq.findtext("./media/video/format/samplecharacteristics/height")
    if width and height:
        proj["resolution"] = {"width": int(width), "height": int(height)}

    # Collect <file id="..."> definitions anywhere in XML
    file_registry: dict[str, str] = {}
    for f_el in root.findall(".//file"):
        fid = f_el.attrib.get("id")
        purl = f_el.findtext("pathurl")
        if fid and purl:
            file_registry[fid] = _file_url_to_path(purl)

    video_path_to_idx: dict[str, int] = {}
    videos: list[dict[str, Any]] = []
    clips: list[dict[str, Any]] = []

    vtracks = seq.findall("./media/video/track")
    if vtracks:
        master_comments = {}
        for i, (ci, start, end, preroll, blend) in enumerate(_pr_video_items(vtracks[0], fps), 1):
            src_in = int(float(ci.findtext("in") or 0)) + preroll
            length = max(1, end - start)
            f_el = ci.find("file")
            fpath = ""
            if f_el is not None:
                purl = f_el.findtext("pathurl")
                if purl:
                    fpath = _file_url_to_path(purl)
                elif f_el.attrib.get("id") in file_registry:
                    fpath = file_registry[f_el.attrib["id"]]
            if fpath not in video_path_to_idx:
                idx = len(videos)
                video_path_to_idx[fpath] = idx
                videos.append(
                    {
                        "id": f"v{idx + 1}",
                        "path": fpath,
                        "original": fpath,
                        "fps": fps,
                        "width": proj["resolution"]["width"],
                        "height": proj["resolution"]["height"],
                        "duration_frames": 0,
                        "shots_json": str(Path(fpath).with_suffix(".json")) if fpath and Path(fpath).with_suffix(".json").is_file() else "",
                    }
                )
            src_idx = video_path_to_idx[fpath]
            shot = "custom"
            effect = "cut"
            lyric = ""
            note = ci.findtext("./comments/mastercomment2") or ""
            mc1 = ci.findtext("./comments/mastercomment1") or ""
            # Premiere can copy the first instance's master comments onto
            # every use of a file, including unrelated cuts at normal speed.
            master = ci.findtext("masterclipid")
            if master and mc1 and "KM_SHOT=" in mc1:
                instance_name = ci.findtext("name")
                if master_comments.setdefault((master, mc1), instance_name) != instance_name:
                    mc1 = ""
            if "KM_SHOT=" in mc1:
                for part in mc1.split("|"):
                    k, _, v = part.partition("=")
                    if k == "KM_SHOT":
                        shot = v or "custom"
                    elif k == "KM_EFFECT":
                        effect = v or "cut"
                    elif k == "KM_LYRIC":
                        lyric = v
            else:
                lyric = (ci.findtext("name") or "").strip()

            edits = _read_edits(mc1, ci)
            if blend:
                edits["transition_in"] = blend
            retime = _read_pr_constant_retime(ci, preroll, length)
            if retime:
                mapped, edits["speed"] = retime
                saved_source = re.search(r"(?:^|\|)KM_SOURCE_FRAME=(\d+)(?:\||$)", mc1)
                src_in = round(mapped)
                if saved_source and abs(int(saved_source[1]) - mapped) <= edits["speed"] / 2 + 1e-6:
                    src_in = int(saved_source[1])
            clips.append(
                {
                    "id": f"c{i:03d}",
                    "shot": shot,
                    "source": src_idx,
                    "media_id": videos[src_idx]["id"],
                    "start": max(0, start),
                    "length": length,
                    "frame": max(0, src_in),
                    "effect": effect,
                    **edits,
                    "lyric": lyric,
                    "note": note,
                    "locked": False,
                }
            )

    audio_tracks: list[dict[str, Any]] = []
    audios_media: list[dict[str, Any]] = []
    for a_idx, (atrack, aci) in enumerate(_fcp7_audio_tracks(seq), 1):
        f_el = aci.find("file")
        apath = ""
        if f_el is not None:
            purl = f_el.findtext("pathurl")
            if purl:
                apath = _file_url_to_path(purl)
            elif f_el.attrib.get("id") in file_registry:
                apath = file_registry[f_el.attrib["id"]]
        a_start = int(float(aci.findtext("start") or 0))
        a_end = int(float(aci.findtext("end") or 0))
        a_in = int(float(aci.findtext("in") or 0))
        a_dur = max(0.0, (a_end - a_start) / fps)
        # The IR already trims source_in_sec when playing the clip.
        offset_sec = round(a_start / fps, 4)
        gain_db = 0.0
        for param in aci.findall(".//filter/effect/parameter"):
            if (param.findtext("parameterid") or "").lower() == "level":
                try:
                    gain_db = _linear_to_db(float(param.findtext("value") or 1.0))
                except ValueError:
                    pass
        mute = any((node.findtext("enabled") or "TRUE").strip().upper() == "FALSE"
                   for node in (atrack, aci))
        aid = f"A{a_idx}"
        audio_tracks.append(
            {
                "id": aid,
                "name": (aci.findtext("name") or Path(apath).stem or aid).strip(),
                "role": "main" if a_idx == 1 else "aux",
                "path": apath,
                "original": apath,
                "offset_sec": offset_sec,
                "source_in_sec": round(max(0.0, a_in / fps), 4),
                "duration_sec": round(a_dur + max(0.0, a_in / fps), 4),
                "gain_db": gain_db,
                "mute": mute,
                "solo": False,
                "lufs": None,
                "true_peak_dbtp": None,
                "sync_confidence": None,
            }
        )
        audios_media.append(
            {
                "id": f"m_{aid.lower()}",
                "path": apath,
                "original": apath,
                "sample_rate": proj["sample_rate"],
                "channels": 2,
                "duration_sec": round(a_dur, 4),
            }
        )

    markers: list[dict[str, Any]] = []
    for i, mk in enumerate(seq.findall("marker"), 1):
        m_in = int(float(mk.findtext("in") or 0))
        m_out = int(float(mk.findtext("out") or -1))
        comment = mk.findtext("comment") or ""
        kind = "lyric"
        m_kind = re.search(r"kind=(\w+)", comment)
        if m_kind:
            kind = m_kind.group(1)
        markers.append(
            {
                "id": f"m{i:03d}",
                "time": round(max(0.0, m_in / fps), 3),
                "duration": round(max(0.0, (m_out - m_in) / fps), 3) if m_out > m_in else 0.0,
                "name": (mk.findtext("name") or "").strip(),
                "kind": kind,
                "color": "blue",
            }
        )

    proj["media"] = {"videos": videos, "audios": audios_media}
    proj["tracks"] = {
        "video": [{"id": "V1", "name": "主视频轨", "locked": False, "muted": False, "clips": clips}],
        "audio": audio_tracks,
    }
    proj["markers"] = markers
    proj["metadata"]["source_format"] = "fcp7_xml"
    return ir.normalize_project(proj, base_dir=path.parent)


# =============================================================================
# 2. FCPXML 1.10  <-->  DaVinci Resolve (达芬奇)
# =============================================================================

def export_fcpxml(project: dict[str, Any], output_path: str | Path) -> Path:
    """Export FCPXML 1.10 natively importable by DaVinci Resolve and Final Cut Pro."""
    proj = ir.normalize_project(project)
    fps_num = proj["fps"]["num"]
    fps_den = proj["fps"]["den"]
    width = proj["resolution"]["width"]
    height = proj["resolution"]["height"]
    sr = proj["sample_rate"]

    fcpxml = ET.Element("fcpxml", version="1.10")
    resources = ET.SubElement(fcpxml, "resources")
    ET.SubElement(
        resources,
        "format",
        id="r1",
        name=f"FFVideoFormat{height}p{fps_num / fps_den:.2f}",
        frameDuration=f"{fps_den}/{fps_num}s",
        width=str(width),
        height=str(height),
    )

    video_ref_ids: dict[int, str] = {}
    rid = 2
    for idx, v in enumerate(proj["media"]["videos"]):
        ref = f"r{rid}"
        rid += 1
        video_ref_ids[idx] = ref
        dur_f = max(int(v.get("duration_frames") or 0), proj["duration_frames"] + 2400)
        asset = ET.SubElement(
            resources,
            "asset",
            id=ref,
            name=Path(v["path"]).name if v.get("path") else f"video_{idx + 1}",
            start="0s",
            duration=_rational_time(dur_f, fps_num, fps_den),
            hasVideo="1",
            format="r1",
        )
        ET.SubElement(asset, "media-rep", kind="original-media", src=_path_to_file_url(v.get("path", ""), localhost=False))

    audio_ref_ids: dict[str, str] = {}
    for at in proj["tracks"]["audio"]:
        ref = f"r{rid}"
        rid += 1
        audio_ref_ids[at["id"]] = ref
        a_dur_s = max(float(at.get("duration_sec") or 0.0), proj["duration_sec"])
        asset = ET.SubElement(
            resources,
            "asset",
            id=ref,
            name=at.get("name") or at["id"],
            start="0s",
            duration=_sec_to_rational(a_dur_s, fps_num, fps_den),
            hasAudio="1",
            audioSources="1",
            audioChannels="2",
            audioRate=str(sr),
        )
        ET.SubElement(asset, "media-rep", kind="original-media", src=_path_to_file_url(at.get("path", ""), localhost=False))

    lib = ET.SubElement(fcpxml, "library")
    event = ET.SubElement(lib, "event", name=proj["name"])
    prj = ET.SubElement(event, "project", name=proj["name"])
    seq = ET.SubElement(
        prj,
        "sequence",
        format="r1",
        duration=_rational_time(proj["duration_frames"], fps_num, fps_den),
        tcStart="0s",
        tcFormat="NDF",
        audioLayout="stereo",
        audioRate=f"{sr // 1000}k",
    )
    spine = ET.SubElement(seq, "spine")

    vclips = proj["tracks"]["video"][0]["clips"] if proj["tracks"]["video"] else []
    first_clip_el: ET.Element | None = None

    for idx, c in enumerate(vclips):
        ref = video_ref_ids.get(int(c.get("source", 0)), "r2")
        clip_el = ET.SubElement(
            spine,
            "asset-clip",
            ref=ref,
            offset=_rational_time(int(c["start"]), fps_num, fps_den),
            name=f"{c['id']} {c.get('shot', '')}".strip(),
            start=_rational_time(int(c["frame"]), fps_num, fps_den),
            duration=_rational_time(int(c["length"]), fps_num, fps_den),
            format="r1",
            tcFormat="NDF",
        )
        if first_clip_el is None:
            first_clip_el = clip_el

        note_payload = f"KM_SHOT={c.get('shot', '')}|KM_EFFECT={c.get('effect', 'cut')}|KM_LYRIC={c.get('lyric', '')}" + _edit_tag(c)
        if c.get("note"):
            note_payload += f"|KM_NOTE={c['note']}"
        ET.SubElement(clip_el, "note").text = note_payload

        if c.get("effect") == "push" or abs(float(c.get("scale", 100.0)) - 100.0) > 0.01:
            sc = float(c.get("scale", 100.0)) / 100.0
            ET.SubElement(clip_el, "adjust-transform", scale=f"{sc:.3f} {sc:.3f}")

        # Attach markers that fall inside this clip
        c_start_s = ir.frames_to_sec(int(c["start"]), proj)
        c_end_s = ir.frames_to_sec(int(c["start"]) + int(c["length"]), proj)
        for m in proj["markers"]:
            mt = float(m["time"])
            if c_start_s <= mt < c_end_s or (idx == len(vclips) - 1 and mt >= c_end_s):
                rel_frames = int(c["frame"]) + ir.sec_to_frames(mt - c_start_s, proj)
                ET.SubElement(
                    clip_el,
                    "marker",
                    start=_rational_time(max(0, rel_frames), fps_num, fps_den),
                    duration=_rational_time(max(1, ir.sec_to_frames(float(m.get("duration", 0.0)), proj)), fps_num, fps_den),
                    value=m["name"] or m["id"],
                    note=f"kind={m.get('kind', 'cue')}",
                )

    # Attach multi-track audio clips as negative lanes (-1, -2, ...) on first spine clip (or gap)
    anchor_el = first_clip_el
    anchor_start_frame = int(vclips[0]["frame"]) if vclips else 0
    if anchor_el is None:
        anchor_el = ET.SubElement(spine, "gap", name="Gap", offset="0s", start="0s", duration=_rational_time(proj["duration_frames"], fps_num, fps_den))
        anchor_start_frame = 0

    for lane_idx, at in enumerate(proj["tracks"]["audio"], 1):
        ref = audio_ref_ids.get(at["id"])
        if not ref:
            continue
        offset_sec = float(at.get("offset_sec", 0.0))
        src_in_sec = float(at.get("source_in_sec", 0.0))
        if offset_sec < 0:
            src_in_sec += -offset_sec
            tl_offset_frames = anchor_start_frame
        else:
            tl_offset_frames = anchor_start_frame + ir.sec_to_frames(offset_sec, proj)
        dur_s = max(0.1, float(at.get("duration_sec") or proj["duration_sec"]) - src_in_sec)
        ac = ET.SubElement(
            anchor_el,
            "asset-clip",
            ref=ref,
            lane=str(-lane_idx),
            offset=_rational_time(tl_offset_frames, fps_num, fps_den),
            name=at.get("name") or at["id"],
            start=_sec_to_rational(src_in_sec, fps_num, fps_den),
            duration=_sec_to_rational(dur_s, fps_num, fps_den),
            enabled="0" if at.get("mute") else "1",
        )
        gain_db = float(at.get("gain_db", 0.0))
        if abs(gain_db) > 0.01:
            ET.SubElement(ac, "adjust-volume", amount=f"{gain_db:.2f}dB")

    out_path = Path(output_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(out_path, _pretty_xml(fcpxml, doctype="<!DOCTYPE fcpxml>"))
    return out_path


def import_fcpxml(fcpxml_path: str | Path) -> dict[str, Any]:
    """Parse an FCPXML (DaVinci Resolve / FCP) into karaokemad.timeline.v1."""
    path = Path(fcpxml_path).resolve(strict=True)
    root = ET.parse(path).getroot()

    formats: dict[str, dict[str, Any]] = {}
    for fmt in root.findall("./resources/format"):
        fd = fmt.attrib.get("frameDuration", "1001/24000s").rstrip("s")
        num, den = (24000, 1001)
        if "/" in fd:
            d_s, n_s = fd.split("/", 1)
            num, den = int(n_s), int(d_s)
        formats[fmt.attrib.get("id", "r1")] = {
            "num": num,
            "den": den,
            "width": int(fmt.attrib.get("width", 1920)),
            "height": int(fmt.attrib.get("height", 1080)),
        }

    assets: dict[str, dict[str, Any]] = {}
    for asset in root.findall("./resources/asset"):
        aid = asset.attrib.get("id", "")
        rep = asset.find("media-rep")
        src = rep.attrib.get("src", "") if rep is not None else asset.attrib.get("src", "")
        assets[aid] = {
            "name": asset.attrib.get("name", ""),
            "path": _file_url_to_path(src),
            "hasVideo": asset.attrib.get("hasVideo") == "1",
            "hasAudio": asset.attrib.get("hasAudio") == "1",
            "duration_sec": _parse_fcpxml_time(asset.attrib.get("duration")),
        }

    prj = root.find(".//project")
    seq = root.find(".//sequence")
    if seq is None:
        raise ValueError("FCPXML 中找不到 <sequence> 节点。")

    name = (prj.attrib.get("name") if prj is not None else path.stem) or path.stem
    proj = ir.new_empty_project(name=name)
    fmt_info = formats.get(seq.attrib.get("format", "r1"))
    if fmt_info:
        proj["fps"] = {"num": fmt_info["num"], "den": fmt_info["den"]}
        proj["resolution"] = {"width": fmt_info["width"], "height": fmt_info["height"]}
    fps = ir.fps_of(proj)

    videos: list[dict[str, Any]] = []
    video_map: dict[str, int] = {}
    clips: list[dict[str, Any]] = []
    audio_tracks: list[dict[str, Any]] = []
    audios_media: list[dict[str, Any]] = []
    markers: list[dict[str, Any]] = []

    spine = seq.find("spine")
    if spine is not None:
        cursor = 0
        for idx, el in enumerate(spine.findall("asset-clip"), 1):
            ref = el.attrib.get("ref", "")
            ainfo = assets.get(ref, {"path": "", "name": ref})
            fpath = ainfo["path"]
            if fpath not in video_map:
                v_idx = len(videos)
                video_map[fpath] = v_idx
                videos.append(
                    {
                        "id": f"v{v_idx + 1}",
                        "path": fpath,
                        "original": fpath,
                        "fps": fps,
                        "width": proj["resolution"]["width"],
                        "height": proj["resolution"]["height"],
                        "duration_frames": int(round(ainfo.get("duration_sec", 0.0) * fps)),
                        "shots_json": str(Path(fpath).with_suffix(".json")) if fpath and Path(fpath).with_suffix(".json").is_file() else "",
                    }
                )
            src_idx = video_map[fpath]
            c_offset = int(round(_parse_fcpxml_time(el.attrib.get("offset")) * fps)) if "offset" in el.attrib else cursor
            c_start = int(round(_parse_fcpxml_time(el.attrib.get("start")) * fps))
            c_len = max(1, int(round(_parse_fcpxml_time(el.attrib.get("duration")) * fps)))
            cursor = c_offset + c_len

            shot = "custom"
            effect = "cut"
            lyric = ""
            note = ""
            raw_note = el.findtext("note") or ""
            if "KM_SHOT=" in raw_note:
                for part in raw_note.split("|"):
                    k, _, v = part.partition("=")
                    if k == "KM_SHOT":
                        shot = v or "custom"
                    elif k == "KM_EFFECT":
                        effect = v or "cut"
                    elif k == "KM_LYRIC":
                        lyric = v
                    elif k == "KM_NOTE":
                        note = v
            else:
                note = raw_note

            clips.append(
                {
                    "id": f"c{idx:03d}",
                    "shot": shot,
                    "source": src_idx,
                    "media_id": videos[src_idx]["id"],
                    "start": max(0, c_offset),
                    "length": c_len,
                    "frame": max(0, c_start),
                    "effect": effect,
                    **_read_edits(raw_note, el),
                    "lyric": lyric,
                    "note": note,
                    "locked": False,
                }
            )

            # Nested markers
            for mk in el.findall("marker"):
                m_local = _parse_fcpxml_time(mk.attrib.get("start"))
                tl_time = max(0.0, (c_offset / fps) + (m_local - (c_start / fps)))
                kind = "lyric"
                mnote = mk.attrib.get("note", "")
                mk_m = re.search(r"kind=(\w+)", mnote)
                if mk_m:
                    kind = mk_m.group(1)
                markers.append(
                    {
                        "id": f"m{len(markers) + 1:03d}",
                        "time": round(tl_time, 3),
                        "duration": round(_parse_fcpxml_time(mk.attrib.get("duration")), 3),
                        "name": mk.attrib.get("value", ""),
                        "kind": kind,
                        "color": "blue",
                    }
                )

            # Nested attached audio clips (negative lanes)
            for child in el.findall("asset-clip"):
                aref = child.attrib.get("ref", "")
                aa = assets.get(aref, {"path": "", "name": aref})
                a_off_s = _parse_fcpxml_time(child.attrib.get("offset")) - (c_start / fps) + (c_offset / fps)
                a_src_in = _parse_fcpxml_time(child.attrib.get("start"))
                a_dur = _parse_fcpxml_time(child.attrib.get("duration"))
                vol_el = child.find("adjust-volume")
                gain_db = 0.0
                if vol_el is not None:
                    amt = vol_el.attrib.get("amount", "0dB").replace("dB", "").strip()
                    try:
                        gain_db = float(amt)
                    except ValueError:
                        pass
                aid = f"A{len(audio_tracks) + 1}"
                audio_tracks.append(
                    {
                        "id": aid,
                        "name": child.attrib.get("name") or aa.get("name") or aid,
                        "role": "main" if not audio_tracks else "aux",
                        "path": aa["path"],
                        "original": aa["path"],
                        "offset_sec": round(a_off_s, 4),
                        "source_in_sec": round(max(0.0, a_src_in), 4),
                        "duration_sec": round(max(0.0, a_dur + a_src_in), 4),
                        "gain_db": round(gain_db, 2),
                        "mute": child.attrib.get("enabled") == "0",
                        "solo": False,
                        "lufs": None,
                        "true_peak_dbtp": None,
                        "sync_confidence": None,
                    }
                )
                audios_media.append(
                    {
                        "id": f"m_{aid.lower()}",
                        "path": aa["path"],
                        "original": aa["path"],
                        "sample_rate": proj["sample_rate"],
                        "channels": 2,
                        "duration_sec": round(max(0.0, a_dur), 4),
                    }
                )

    proj["media"] = {"videos": videos, "audios": audios_media}
    proj["tracks"] = {
        "video": [{"id": "V1", "name": "主视频轨", "locked": False, "muted": False, "clips": clips}],
        "audio": audio_tracks,
    }
    proj["markers"] = markers
    proj["metadata"]["source_format"] = "fcpxml"
    return ir.normalize_project(proj, base_dir=path.parent)


# =============================================================================
# 3. Adobe Audition Multitrack Session (.sesx)  <-->  AU & Waveform Bridge
# =============================================================================

def export_audition_sesx(project: dict[str, Any], output_path: str | Path) -> Path:
    """Export native Adobe Audition (.sesx) multitrack session with aligned tracks, LUFS gains, and lyric cues."""
    proj = ir.normalize_project(project)
    sr = int(proj.get("sample_rate", 48000))
    fps = ir.fps_of(proj)
    total_samples = max(1, int(round(float(proj["duration_sec"]) * sr)))

    sesx = ET.Element("sesx", version="1.9")
    session = ET.SubElement(
        sesx,
        "session",
        appVersion="24.0",
        audioChannelType="stereo",
        bitDepth="24",
        duration=str(total_samples),
        sampleRate=str(sr),
    )
    ET.SubElement(session, "name").text = proj["name"]

    tracks_el = ET.SubElement(session, "tracks")
    files_el = ET.SubElement(sesx, "files")

    file_id_map: dict[str, str] = {}
    next_fid = 1

    for idx, at in enumerate(proj["tracks"]["audio"], 1):
        apath = at.get("path", "")
        if apath not in file_id_map:
            file_id_map[apath] = str(next_fid)
            next_fid += 1
            f_attrs = {
                "absolutePath": str(Path(apath).resolve()) if apath else "",
                "id": file_id_map[apath],
                "mediaHandler": "AmioWav" if apath.lower().endswith(".wav") else "AmioFFmpeg",
            }
            ET.SubElement(files_el, "file", **f_attrs)
        fid = file_id_map[apath]

        tr = ET.SubElement(
            tracks_el,
            "audioTrack",
            id=str(10000 + idx),
            index=str(idx),
            audioChannelType="stereo",
            automationLaneOpenState="false",
            select="false",
            visible="true",
        )
        tparams = ET.SubElement(tr, "trackParameters")
        ET.SubElement(tparams, "name").text = at.get("name") or at["id"]
        tap = ET.SubElement(
            tr,
            "trackAudioParameters",
            audioChannelType="stereo",
            automationMode="1",
            monitoring="false",
            recordArmed="false",
            solo="true" if at.get("solo") else "false",
        )
        # Track mute & volume component (Audition stores volume as linear amplitude)
        gain_lin = _db_to_linear(float(at.get("gain_db", 0.0)))
        comp = ET.SubElement(tap, "component", componentID="Audition.Fader", name="volume", powered="true")
        ET.SubElement(comp, "parameter", index="0", name="volume", parameterValue=f"{gain_lin:.6f}")
        ET.SubElement(comp, "parameter", index="1", name="static gain", parameterValue="1")
        ET.SubElement(
            tap,
            "component",
            componentID="Audition.Mute",
            name="Mute",
            powered="true",
        ).append(ET.Element("parameter", index="0", name="Mute", parameterValue="1" if at.get("mute") else "0"))

        offset_sec = float(at.get("offset_sec", 0.0))
        src_in_sec = float(at.get("source_in_sec", 0.0))
        if offset_sec < 0:
            src_in_sec += -offset_sec
            start_pt = 0
        else:
            start_pt = int(round(offset_sec * sr))
        src_in_pt = int(round(src_in_sec * sr))
        dur_s = max(0.1, float(at.get("duration_sec") or proj["duration_sec"]))
        src_out_pt = max(src_in_pt + 1, int(round(dur_s * sr)))
        end_pt = start_pt + (src_out_pt - src_in_pt)

        clip_el = ET.SubElement(
            tr,
            "audioClip",
            clipAutoCrossfade="true",
            crossFadeHeadClipID="-1",
            crossFadeTailClipID="-1",
            endPoint=str(end_pt),
            fileID=fid,
            hue="205",
            id=str(idx),
            lockedInTime="false",
            looped="false",
            name=at.get("name") or at["id"],
            offline="false",
            select="false",
            sourceInPoint=str(src_in_pt),
            sourceOutPoint=str(src_out_pt),
            startPoint=str(start_pt),
            zOrder="0",
        )
        ET.SubElement(clip_el, "fadeIn", crossFadeLinkType="linkedAsymmetric", endPoint="0", shape="0", startPoint="0", type="cosine")
        ET.SubElement(clip_el, "fadeOut", crossFadeLinkType="linkedAsymmetric", endPoint="0", shape="0", startPoint="0", type="cosine")
        meta_note = f"KM_TRACK_ID={at['id']}|KM_ROLE={at.get('role', 'aux')}|KM_LUFS={at.get('lufs')}|KM_PEAK={at.get('true_peak_dbtp')}"
        ET.SubElement(clip_el, "clipNote").text = meta_note

    # Master track
    master = ET.SubElement(tracks_el, "masterTrack", id="10000", index="0", audioChannelType="stereo", visible="true")
    ET.SubElement(ET.SubElement(master, "trackParameters"), "name").text = "Master"

    # Optional video reference track (first video source)
    if proj["media"]["videos"] and proj["media"]["videos"][0].get("path"):
        vpath = proj["media"]["videos"][0]["path"]
        vfid = str(next_fid)
        next_fid += 1
        ET.SubElement(files_el, "file", absolutePath=str(Path(vpath).resolve()), id=vfid, mediaHandler="AmioFFmpeg")
        vref = ET.SubElement(tracks_el, "videoReferenceTrack", id="20000", index="0", visible="true")
        ET.SubElement(ET.SubElement(vref, "trackParameters"), "name").text = "Video Reference"
        ET.SubElement(
            vref,
            "videoClip",
            endPoint=str(total_samples),
            fileID=vfid,
            id="1",
            name=Path(vpath).name,
            sourceInPoint="0",
            sourceOutPoint=str(total_samples),
            startPoint="0",
        )

    # Cue markers (lyrics, beats, and MAD cut points) in sample units
    cues_el = ET.SubElement(session, "cues")
    for m in proj["markers"]:
        sample_pos = int(round(float(m["time"]) * sr))
        sample_dur = int(round(float(m.get("duration", 0.0)) * sr))
        ET.SubElement(
            cues_el,
            "cue",
            id=m["id"],
            name=m["name"] or m["id"],
            startPoint=str(sample_pos),
            duration=str(sample_dur),
            type="Cue",
            description=f"kind={m.get('kind', 'cue')}",
        )

    # Also embed lightweight tempo/session metadata for clean round-trip
    props = ET.SubElement(session, "sessionProperties")
    ET.SubElement(props, "tempo").text = f"{float(proj.get('bpm', 120.0)):.2f}"
    ET.SubElement(props, "frameRate").text = f"{fps:.4f}"

    out_path = Path(output_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(out_path, _pretty_xml(sesx, doctype="<!DOCTYPE sesx>"))
    return out_path


def import_audition_sesx(sesx_path: str | Path, base_project: dict[str, Any] | None = None) -> dict[str, Any]:
    """Import an Adobe Audition (.sesx) multitrack session into karaokemad.timeline.v1 (optionally merging into existing video cuts)."""
    path = Path(sesx_path).resolve(strict=True)
    root = ET.parse(path).getroot()
    session = root.find("session")
    if session is None:
        raise ValueError("SESX 中找不到 <session> 节点。")

    sr = int(float(session.attrib.get("sampleRate", 48000)))
    proj = ir.normalize_project(base_project) if base_project else ir.new_empty_project(name=(session.findtext("name") or path.stem))
    proj["sample_rate"] = sr

    tempo = session.findtext("./sessionProperties/tempo")
    if tempo:
        try:
            proj["bpm"] = float(tempo)
        except ValueError:
            pass

    file_map: dict[str, str] = {}
    for f_el in root.findall("./files/file"):
        fid = f_el.attrib.get("id", "")
        abs_p = f_el.attrib.get("absolutePath", "")
        rel_p = f_el.attrib.get("relativePath", "")
        resolved = abs_p or (str((path.parent / rel_p).resolve()) if rel_p else "")
        if fid:
            file_map[fid] = resolved

    audio_tracks: list[dict[str, Any]] = []
    audios_media: list[dict[str, Any]] = []
    for idx, tr in enumerate(session.findall("./tracks/audioTrack"), 1):
        tname = (tr.findtext("./trackParameters/name") or f"音轨 {idx}").strip()
        tap = tr.find("trackAudioParameters")
        solo = bool(tap is not None and tap.attrib.get("solo", "false").lower() == "true")
        gain_db = 0.0
        mute = False
        if tap is not None:
            for comp in tap.findall("component"):
                cid = comp.attrib.get("componentID", "")
                if cid == "Audition.Fader":
                    p0 = comp.find("./parameter[@name='volume']")
                    if p0 is None:
                        p0 = comp.find("./parameter[@index='0']")
                    if p0 is not None:
                        try:
                            gain_db = _linear_to_db(float(p0.attrib.get("parameterValue", "1.0")))
                        except ValueError:
                            pass
                elif cid == "Audition.Mute":
                    p0 = comp.find("./parameter[@index='0']")
                    if p0 is not None:
                        mute = p0.attrib.get("parameterValue", "0") in ("1", "true", "True")

        clip = tr.find("audioClip")
        if clip is None:
            continue
        fid = clip.attrib.get("fileID", "")
        apath = file_map.get(fid, "")
        start_pt = int(float(clip.attrib.get("startPoint", 0)))
        end_pt = int(float(clip.attrib.get("endPoint", 0)))
        src_in_pt = int(float(clip.attrib.get("sourceInPoint", 0)))
        src_out_pt = int(float(clip.attrib.get("sourceOutPoint", end_pt - start_pt)))

        offset_sec = round((start_pt - src_in_pt) / sr, 4) if start_pt == 0 and src_in_pt > 0 else round(start_pt / sr, 4)
        src_in_sec = round(src_in_pt / sr, 4) if start_pt > 0 else 0.0
        dur_sec = round(max(0.0, src_out_pt / sr), 4)

        track_id = f"A{idx}"
        role = "main" if idx == 1 else "aux"
        lufs = None
        peak = None
        note = clip.findtext("clipNote") or ""
        if "KM_TRACK_ID=" in note:
            for part in note.split("|"):
                k, _, v = part.partition("=")
                if k == "KM_TRACK_ID" and v:
                    track_id = v
                elif k == "KM_ROLE" and v:
                    role = v
                elif k == "KM_LUFS" and v not in ("", "None"):
                    try:
                        lufs = float(v)
                    except ValueError:
                        pass
                elif k == "KM_PEAK" and v not in ("", "None"):
                    try:
                        peak = float(v)
                    except ValueError:
                        pass

        audio_tracks.append(
            {
                "id": track_id,
                "name": tname,
                "role": role,
                "path": apath,
                "original": apath,
                "offset_sec": offset_sec,
                "source_in_sec": src_in_sec,
                "duration_sec": dur_sec,
                "gain_db": gain_db,
                "mute": mute,
                "solo": solo,
                "lufs": lufs,
                "true_peak_dbtp": peak,
                "sync_confidence": None,
            }
        )
        audios_media.append(
            {
                "id": f"m_{track_id.lower()}",
                "path": apath,
                "original": apath,
                "sample_rate": sr,
                "channels": 2,
                "duration_sec": dur_sec,
            }
        )

    cues: list[dict[str, Any]] = []
    for i, cue in enumerate(session.findall("./cues/cue"), 1):
        pos = int(float(cue.attrib.get("startPoint", 0)))
        cdur = int(float(cue.attrib.get("duration", 0)))
        desc = cue.attrib.get("description", "")
        kind = "cue"
        mk = re.search(r"kind=(\w+)", desc)
        if mk:
            kind = mk.group(1)
        cues.append(
            {
                "id": cue.attrib.get("id") or f"m{i:03d}",
                "time": round(max(0.0, pos / sr), 3),
                "duration": round(max(0.0, cdur / sr), 3),
                "name": cue.attrib.get("name", ""),
                "kind": kind,
                "color": "blue",
            }
        )

    proj["tracks"]["audio"] = audio_tracks
    proj["media"]["audios"] = audios_media
    if cues:
        proj["markers"] = cues
    if not base_project:
        proj["metadata"]["source_format"] = "audition_sesx"
    return ir.normalize_project(proj, base_dir=path.parent)


# =============================================================================
# 4. After Effects (AE.jsx) & Premiere Pro (PR.jsx / PR_via_AE.jsx) & EDL
# =============================================================================

def ae_video_plan(proj):
    """Attach export-only overlap clocks without changing the editable IR."""
    clips = proj["tracks"]["video"][0]["clips"]
    videos = proj["media"]["videos"]
    fps = ir.fps_of(proj)
    plan = [{} for _ in clips]
    library = None
    for i, (left, right) in enumerate(zip(clips, clips[1:])):
        tail = transition_frames(left, right, fps, fps)
        if not tail or not all(0 <= c["source"] < len(videos) for c in (left, right)):
            continue
        if library is None:
            library = ir.load_shot_library(proj)
        source_rate = videos[left["source"]]["fps"] or fps
        handle = safe_tail(left, library.get(left["shot"]), fps, source_rate, fps, tail)
        plan[i]["tail"] = plan[i + 1]["blend"] = tail
        if handle < tail:
            start, _ = tail_timing(left["length"] / fps, fps, tail, handle)
            plan[i].update(ramp=start, handle=handle)
    return plan


# Shared by standalone and subtitle-merged After Effects exports (ES3).
AE_LAYER_TIMING_JS = r"""
function kmPlaceVideoLayer(layer, clip, timelineRate, sourceRate, timelineOut, timing) {
    var speed = Number(clip.speed) || 1;
    var at = clip.start / timelineRate;
    if (timing.ramp !== undefined && !layer.source.mainSource.isStill) {
        // Use absolute source seconds. Keep the normal speed up to the ramp,
        // then spread only the remaining safe source span over the overlap.
        var src = clip.frame / sourceRate;
        layer.startTime = at;
        layer.timeRemapEnabled = true;
        var map = layer.property("ADBE Time Remapping");
        while (map.numKeys > 1) map.removeKey(map.numKeys);
        map.setValueAtTime(at, src);
        map.setValueAtTime(at + timing.ramp, src + timing.ramp * speed);
        map.setValueAtTime(timelineOut, src + (clip.length + timing.handle) * speed / timelineRate);
        for (var k = 1; k <= map.numKeys; k++)
            map.setInterpolationTypeAtKey(k, KeyframeInterpolationType.LINEAR);
    } else {
        if (Math.abs(speed - 1) > 0.000001) layer.stretch = 100 / speed;
        layer.startTime = at - (clip.frame / sourceRate) / speed;
    }
    layer.inPoint = at;
    layer.outPoint = timelineOut;
    if (layer.hasAudio) layer.audioEnabled = false;
}
function kmBuildVideo(cut, sources, ir, rate, plan) {
    var clips = ir.tracks.video[0].clips;
    // AE adds new layers at the top. The incoming shot must cover the tail.
    for (var i = 0; i < clips.length; i++) {
        var c = clips[i], source = sources[c.source], timing = plan[i];
        if (!source) continue;
        var tail = timing.tail || 0, blend = timing.blend || 0;
        var count = c.length + tail;
        var first = c.start / rate, last = (c.start + count) / rate;
        var scale = c.scale * Math.min(cut.width / source.width, cut.height / source.height);
        var alpha = c.opacity * 100;
        var target = cut;
        // Blend the finished shot (including black margins) as one image.
        if (blend && (alpha < 100 || c.effect === "fade_in" || c.effect === "fade_out" ||
                source.width * scale < cut.width * 100 - 0.01 ||
                source.height * scale < cut.height * 100 - 0.01)) {
            target = app.project.items.addComp("KM shot " + c.id, cut.width, cut.height,
                1, cut.duration, rate);
            target.layers.addSolid([0, 0, 0], "Black", cut.width, cut.height, 1, cut.duration);
        }
        var layer = target.layers.add(source);
        layer.name = c.id + "  " + (c.shot || "") + "  " + (c.lyric || "");
        kmPlaceVideoLayer(layer, c, rate, ir.media.videos[c.source].fps || rate, last, timing);
        if (c.effect === "push") {
            for (var j = 0; j <= 12; j++) {
                var sc = scale * (1.02 - 0.02 * Math.cos(Math.PI * j / 12));
                layer.scale.setValueAtTime(first + (count - 1) * j / (12 * rate), [sc, sc]);
            }
        } else {
            layer.scale.setValue([scale, scale]);
        }
        var fade = Math.max(1, Math.min(Math.floor(count / 2), Math.round(rate * 0.32)));
        if (c.effect === "fade_in") {
            layer.opacity.setValueAtTime(first, 0);
            layer.opacity.setValueAtTime(first + fade / rate, alpha);
        } else if (c.effect === "fade_out") {
            layer.opacity.setValueAtTime(last - fade / rate, alpha);
            layer.opacity.setValueAtTime(last - 1 / rate, 0);
        } else if (alpha < 100) {
            layer.opacity.setValue(alpha);
        }
        if (target !== cut) {
            var wrapper = cut.layers.add(target);
            wrapper.name = layer.name;
            wrapper.inPoint = first;
            wrapper.outPoint = last;
            layer = wrapper;
        }
        if (blend) {
            layer.opacity.setValueAtTime(first, 100 / (blend + 1));
            layer.opacity.setValueAtTime(first + blend / rate, 100);
        }
        if (tail || blend) {
            layer.comment = ["KM_DISSOLVE", c.start, c.length, tail, c.transition_in,
                c.transition_out, c.effect, c.scale, c.opacity].join("|");
        }
    }
}
function kmAddPicture(master, cut, ir, rate) {
    var picture = master.layers.add(cut);
    var clips = ir.tracks.video[0].clips;
    var endFrame = 0;
    for (var i = 0; i < clips.length; i++)
        endFrame = Math.max(endFrame, clips[i].start + clips[i].length);
    // A rounded CUT can end just before the final MASTER sample. Hold the
    // previous displayed sample without reading beyond the shot or changing
    // editable CUT boundaries. Preserve longer gaps and subtitle-only tails.
    var end = endFrame / rate;
    var fps = master.frameRate;
    var last = (Math.round(master.duration * fps) - 1) / fps;
    if (endFrame && last >= end - 0.000001 && ir.duration_sec - end <= 0.5 / rate + 0.00005 &&
            Math.round(ir.duration_sec * fps) === Math.round(master.duration * fps)) {
        var hold = (Math.ceil(end * fps - 0.000001) - 1) / fps;
        picture.timeRemapEnabled = true;
        var map = picture.property("ADBE Time Remapping");
        while (map.numKeys > 1) map.removeKey(map.numKeys);
        map.setValueAtTime(hold, hold);
        picture.outPoint = master.duration;
    }
    return picture;
}
function kmAddAudioLayer(comp, source, track, length, hasSolo) {
    var offset = Number(track.offset_sec) || 0;
    var sourceIn = Math.max(0, Number(track.source_in_sec) || 0);
    var sourceEnd = Math.min(source.duration, Number(track.duration_sec) || source.duration);
    var first = Math.max(0, offset);
    var last = Math.min(length, offset + sourceEnd - sourceIn);
    if (last <= first) return;
    var layer = comp.layers.add(source);
    layer.name = track.id + "  " + (track.name || "");
    layer.startTime = offset - sourceIn;
    layer.inPoint = first;
    layer.outPoint = last;
    layer.audioEnabled = !track.mute && (!hasSolo || !!track.solo);
    if (track.gain_db !== undefined) layer.audio.audioLevels.setValue([track.gain_db, track.gain_db]);
}
"""


_AE_TEMPLATE = r"""
var folder = File($.fileName).parent;
var output = File(folder.fsName + "/MAD_" + new Date().getTime() + ".aep");
if (app.project && (app.project.numItems || app.project.file || app.project.dirty)) {
    alert("请先保存当前工作并新建空白 AE 项目，再运行本脚本。");
    return;
}
var project = app.project || app.newProject();
var rate = (ir.fps && ir.fps.den) ? (ir.fps.num / ir.fps.den) : (24000 / 1001);
var width = (ir.resolution && ir.resolution.width) ? ir.resolution.width : 1920;
var height = (ir.resolution && ir.resolution.height) ? ir.resolution.height : 1080;
var duration = Math.max(0.5, Math.round(ir.duration_sec * 60) / 60);
var bin = project.items.addFolder("Media");
function loadMedia(path) {
    var source = project.importFile(new ImportOptions(File(path)));
    source.parentFolder = bin;
    return source;
}
var sources = [];
for (var i = 0; i < ir.media.videos.length; i++) {
    var video = ir.media.videos[i];
    var source = loadMedia(video.path);
    try { if (!source.mainSource.isStill) source.mainSource.conformFrameRate = video.fps || rate; } catch (e) {}
    sources.push(source);
}
var cut = project.items.addComp("CUT", width, height, 1, Math.ceil(duration * rate) / rate, rate);
var master = project.items.addComp("MASTER 60fps", width, height, 1, duration, 60);
cut.preserveNestedFrameRate = false;
kmBuildVideo(cut, sources, ir, rate, videoPlan);
var audioTracks = ir.tracks.audio || [];
var hasSolo = false;
for (i = 0; i < audioTracks.length; i++) if (audioTracks[i].solo) hasSolo = true;
for (i = 0; i < audioTracks.length; i++) {
    var at = audioTracks[i];
    if (at.path) kmAddAudioLayer(master, loadMedia(at.path), at, duration, hasSolo);
}
kmAddPicture(master, cut, ir, rate);
for (i = 0; i < ir.markers.length; i++) {
    var m = ir.markers[i];
    var mv = new MarkerValue(m.name || m.id);
    mv.comment = "kind=" + (m.kind || "cue");
    master.markerProperty.setValueAtTime(m.time, mv);
}
master.openInViewer();
project.save(output);
"""


def export_ae_jsx(project: dict[str, Any], output_path: str | Path) -> Path:
    """Export standalone After Effects ExtendScript embedding full karaokemad.timeline.v1 IR."""
    proj = ir.normalize_project(project)
    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    script = ("(function(){\nvar ir = " + json.dumps(proj, ensure_ascii=False) + ";\n"
              + "var videoPlan = " + json.dumps(ae_video_plan(proj)) + ";\n"
              + AE_LAYER_TIMING_JS.strip() + "\n" + _AE_TEMPLATE.strip() + "\n})();\n")
    out.write_text(script, encoding="utf-8-sig")
    return out


def export_pr_jsx(project: dict[str, Any], output_path: str | Path) -> tuple[Path, Path]:
    """Export Premiere Pro ExtendScript (PR.jsx + PR_via_AE.jsx bridge) from IR."""
    proj = ir.normalize_project(project)
    legacy = ir.to_legacy_timeline(proj)
    legacy["requires_retime_xml"] = any(c["speed"] != 1 for t in proj["tracks"]["video"] for c in t["clips"])
    pr_body = (ROOT / "PR.jsx").read_text(encoding="utf-8-sig")
    bridge_body = (ROOT / "bridge.jsx").read_text(encoding="utf-8-sig")
    out_pr = Path(output_path).resolve()
    out_pr.parent.mkdir(parents=True, exist_ok=True)
    out_pr.write_text(
        "(function(){\nvar plan=" + json.dumps(legacy, ensure_ascii=False) + ";\n" + pr_body + "\n})();",
        encoding="utf-8-sig",
    )
    out_bridge = out_pr.with_name("PR_via_AE.jsx")
    out_bridge.write_text(bridge_body, encoding="utf-8-sig")
    return out_pr, out_bridge


def export_edl(project: dict[str, Any], output_path: str | Path) -> Path:
    """Export CMX 3600 EDL for universal NLE fallback (DaVinci Resolve / PR / Avid / Vegas)."""
    proj = ir.normalize_project(project)
    tb = int(round(ir.fps_of(proj)))
    lines = [
        f"TITLE: {proj['name']}",
        "FCM: NON-DROP FRAME",
        "",
    ]
    videos = proj["media"]["videos"]
    vclips = proj["tracks"]["video"][0]["clips"] if proj["tracks"]["video"] else []
    for idx, c in enumerate(vclips, 1):
        src_idx = int(c.get("source", 0))
        vpath = videos[src_idx]["path"] if 0 <= src_idx < len(videos) else ""
        reel = f"V{src_idx + 1:03d}"
        s_in = _frames_to_smpte(int(c["frame"]), tb)
        s_out = _frames_to_smpte(int(c["frame"]) + int(c["length"]), tb)
        r_in = _frames_to_smpte(int(c["start"]), tb)
        r_out = _frames_to_smpte(int(c["start"]) + int(c["length"]), tb)
        lines.append(f"{idx:03d}  {reel:<8} V     C        {s_in} {s_out} {r_in} {r_out}")
        if vpath:
            lines.append(f"* FROM CLIP NAME: {Path(vpath).name}")
        meta = f"KM_SHOT={c.get('shot', '')} EFFECT={c.get('effect', 'cut')} {c.get('lyric', '')}".strip()
        lines.append(f"* COMMENT: {meta}")
        lines.append("")

    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


# =============================================================================
# 5. Unified Dispatcher (Export / Import)
# =============================================================================

EXPORT_TARGETS: dict[str, tuple[str, str]] = {
    "pr_xml": ("Premiere / 达芬奇 FCP7 XML (.xml)", "MAD_premiere.xml"),
    "fcpxml": ("达芬奇 FCPXML 1.10 (.fcpxml)", "MAD_resolve.fcpxml"),
    "au_sesx": ("Adobe Audition 多轨工程 (.sesx)", "MAD_audition.sesx"),
    "ae_jsx": ("After Effects 脚本 (.jsx)", "AE.jsx"),
    "pr_jsx": ("Premiere Bridge 脚本 (PR.jsx)", "PR.jsx"),
    "edl": ("通用 CMX 3600 EDL (.edl)", "MAD_timeline.edl"),
}


def export_targets(
    project: dict[str, Any],
    output_dir: str | Path,
    targets: list[str] | tuple[str, ...],
) -> dict[str, str]:
    """Batch-export project IR into multiple NLE formats cleanly."""
    folder = Path(output_dir).resolve()
    requested = list(dict.fromkeys(t.strip().lower() for t in targets))
    names = []
    for t in requested:
        if t not in EXPORT_TARGETS:
            raise ValueError(f"不支持的导出格式：{t}")
        names.append(EXPORT_TARGETS[t][1])
        if t == "pr_jsx":
            names.append("PR_via_AE.jsx")
    writers = {"pr_xml": export_fcp7_xml, "fcpxml": export_fcpxml,
               "au_sesx": export_audition_sesx, "ae_jsx": export_ae_jsx, "edl": export_edl}
    outputs = {}
    with staged_export(folder, names, versioned=True) as (stage, final):
        for t in requested:
            path = stage / EXPORT_TARGETS[t][1]
            if t == "pr_jsx":
                _, bridge = export_pr_jsx(project, path)
                outputs["pr_via_ae_jsx"] = str(final / bridge.name)
            else:
                writers[t](project, path)
            outputs[t] = str(final / path.name)
    return outputs


def import_nle(path: str | Path, base_project: dict[str, Any] | None = None) -> dict[str, Any]:
    """Auto-detect and import .json / .xml (FCP7) / .fcpxml (Resolve) / .sesx (Audition) into IR."""
    p = Path(path).resolve(strict=True)
    suf = p.suffix.lower()
    if suf == ".json":
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
        return ir.normalize_project(raw, base_dir=p.parent)
    if suf == ".xml":
        return import_fcp7_xml(p)
    if suf == ".fcpxml":
        return import_fcpxml(p)
    if suf == ".sesx":
        return import_audition_sesx(p, base_project=base_project)
    raise ValueError(f"暂不支持导入此工程格式：{suf}（支持 .json / .xml / .fcpxml / .sesx）")
