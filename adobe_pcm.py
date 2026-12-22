"""Create a verified Adobe copy-video / lossless-PCM MKV delivery."""
from pathlib import Path
from tempfile import TemporaryDirectory
import re

from atomic_files import publish_new_files
import delivery_audit as audit

VIDEO_SUFFIXES = {".mp4", ".m4v", ".mov", ".mkv", ".avi", ".mxf"}
MIX_SUFFIXES = {".wav", ".wave", ".aif", ".aiff", ".aifc"}
_ENCODER = re.compile(r"pcm_(s16|s24|s32|f32|f64)(?:le|be)$")


def _stamp(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def _streams(exe, path, label, cancel, progress):
    result = audit._inspect_media_streams(
        exe, path, cancelled=cancel, progress=progress, label=label)
    if not result["ok"]:
        raise ValueError(result["error_message"])
    return result


def _pcm_hash(exe, path, encoder, cancel):
    digest = None

    def collect(line):
        nonlocal digest
        match = audit._STREAMHASH_RE.fullmatch(line.strip())
        if match and match[2] == "a":
            digest = match[3].lower()

    code, errors = audit._run_ffmpeg_lines(
        exe, ["-v", "error", "-xerror", "-i", str(path), "-map", "0:a:0",
              "-c:a", encoder, "-f", "streamhash", "-hash", "sha256", "-"],
        cancelled=cancel, on_stdout_line=collect)
    if code or not digest:
        raise ValueError("无法逐样本核验 PCM：" + " ".join(errors[-2:])[-240:])
    return digest


def _video_matches(a, b):
    for key in ("codec", "width", "height", "decoded_frames", "packet_count", "fps", "stream_sha256"):
        if not a.get(key) or a[key] != b.get(key):
            raise ValueError(f"换封装后视频校验不一致（{key}），未保存。")
    for key in ("end_sec", "last_frame_pts_sec"):
        if a.get(key) is None or b.get(key) is None or abs(a[key] - b[key]) > .002:
            raise ValueError("换封装后视频尾帧时间变化超过 2 毫秒，未保存。")


def _new_output(folder, stem):
    for n in range(1, 1000):
        suffix = "" if n == 1 else f".r{n:03}"
        path = folder / f"{stem}.PCM{suffix}.mkv"
        if not path.exists() and not path.is_symlink():
            return path
    raise FileExistsError("该输出目录的同名版本过多，请换目录。")


def remux_adobe_pcm(video, mix, folder, *, cancelled=None, progress=None):
    """Copy the first picture stream, replacing audio with the given first PCM stream.

    The caller must choose a mix exported from the same sequence/range. Signal
    verification proves sample and video preservation, not editorial selection.
    """
    cancel = cancelled or (lambda: False)
    say = progress or (lambda message: None)
    audit._check_cancelled(cancel)
    video, mix, folder = (Path(value).resolve(strict=True) for value in (video, mix, folder))
    if not (video.is_file() and video.suffix.lower() in VIDEO_SUFFIXES):
        raise ValueError("请选择 Adobe 导出的普通视频文件（MP4／MOV／MKV／AVI／MXF）。")
    if not (mix.is_file() and mix.suffix.lower() in MIX_SUFFIXES):
        raise ValueError("请选择同时间范围导出的 PCM WAV 或 AIFF 混音。")
    if not folder.is_dir():
        raise ValueError("请选择已经存在的另存目录。")
    if video == mix:
        raise ValueError("视频和无损混音应为两个不同文件。")
    dest = _new_output(folder, video.stem)
    stamps = {path: _stamp(path) for path in (video, mix)}
    exe = audit._resolve_ffmpeg()
    if not exe:
        raise ValueError("未找到 FFmpeg，未生成交付文件。")

    source = _streams(exe, video, "原成片", cancel, say)
    audio = _streams(exe, mix, "无损混音", cancel, say)
    original, master = source["video"], audio["audio"]
    if not original or not original["decoded_frames"] or not original["end_sec"]:
        raise ValueError("原成片没有可核验的视频轨。")
    if not master or audio["has_video"] or not master["end_sec"] or not original["frame_duration_ms"]:
        raise ValueError("无法确认无损音轨及视频时长。")
    fmt = _ENCODER.fullmatch(master["codec"] or "")
    if not fmt:
        raise ValueError("该混音不是支持的 16／24／32 位整数或 32／64 位浮点 PCM。")
    encoder = f"pcm_{fmt[1]}le"
    # Keep the complete picture and audio; never trim/pad based on container
    # duration. A different In/Out is usually a mistaken master, not to fix here.
    tolerance = original["frame_duration_ms"] / 1000 + .002
    if abs(master["end_sec"] - original["end_sec"]) > tolerance:
        raise ValueError("混音与视频相差超过一帧。请在 Adobe 中用同一入点、出点重导。")
    say("正在核对无损混音样本…")
    pcm_hash = _pcm_hash(exe, mix, encoder, cancel)

    with TemporaryDirectory(prefix=".utatsumugi-pcm-", dir=folder) as workspace:
        stage = Path(workspace)
        pending = stage / dest.name
        say("正在直拷视频并封装 PCM（不重编码视频、不截尾）…")
        code, lines = audit._run_ffmpeg_lines(
            exe, ["-v", "error", "-xerror", "-n", "-i", str(video), "-i", str(mix),
                  "-map", "0:v:0", "-map", "1:a:0", "-map_chapters", "-1",
                  "-map_metadata", "-1", "-c:v", "copy", "-c:a", encoder,
                  "-f", "matroska", str(pending)], cancelled=cancel)
        if code or not pending.is_file():
            raise ValueError("PCM 封装失败：" + " ".join(lines[-3:])[-320:])

        finished = _streams(exe, pending, "新成片", cancel, say)
        if not finished["video"] or not finished["audio"]:
            raise ValueError("新成片缺少轨道，未保存。")
        _video_matches(original, finished["video"])
        baked = finished["audio"]
        if (baked["codec"] != encoder or not baked["sample_rate"]
                or master["sample_rate"] != baked["sample_rate"]
                or baked["end_sec"] is None
                or abs(master["end_sec"] - baked["end_sec"]) > .002
                or finished["av_start_offset_sec"] is None
                or abs(finished["av_start_offset_sec"]) > .002):
            raise ValueError("新成片的 PCM 编码、起点、采样率或时长不符合预期，未保存。")
        say("正在比对封装前后的 PCM 样本哈希…")
        if _pcm_hash(exe, pending, encoder, cancel) != pcm_hash:
            raise ValueError("新旧混音样本不一致，未保存。")
        if any(_stamp(path) != expected for path, expected in stamps.items()):
            raise ValueError("源文件在处理过程中有改动，请重试。")
        audit._check_cancelled(cancel)
        publish_new_files(stage, folder, (dest.name,))

    return {
        "schema": "utatsumugi.adobe_pcm.v1", "output": str(dest),
        "video": {**finished["video"]},
        "pcm": {**baked, "sample_sha256": pcm_hash,
                "av_start_offset_sec": finished["av_start_offset_sec"]},
        "note": ("已核对新旧压缩视频流、帧数、尾帧、PCM 样本和音轨起点。"
                 "请确认所选混音确实出自同一时间范围并实听；这不是 Adobe 原生 AAC 修复。"),
    }
