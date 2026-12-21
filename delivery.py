"""Encode subtitles once, then share the video stream across song versions."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from imageio_ffmpeg import get_ffmpeg_exe
from atomic_files import publish_new_files

VERSIONS = {'on': 'On Vocal', 'off': 'Off Vocal', 'chorus': 'Backing Vocals'}
FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def stream_ends(path, kinds, cancelled=lambda:False):
    """Read mapped packet end times. The longest container track can hide a short one."""
    maps = []
    for kind in kinds:
        maps.extend(['-map', '0:'+{'Video':'v','Audio':'a'}[kind]+':0'])
    ends = [0.0]*len(kinds)
    time_bases = {}
    with TemporaryDirectory() as d:
        tmp = Path(d)
        _run(['-i', str(Path(path).resolve(strict=True)), *maps, '-c', 'copy',
              '-f', 'framecrc', 'streams.txt'], tmp, cancelled)
        with (tmp/'streams.txt').open(encoding='utf8',errors='replace') as packets:
            for row in packets:
                if row.startswith('#tb'):
                    m = re.match(r'#tb (\d+):\s*(\d+)/(\d+)',row)
                    if m:
                        time_bases[int(m[1])] = int(m[2])/int(m[3])
                elif row[:1].isdigit():
                    stream, _, pts, length, *_ = row.split(',',4)
                    index = int(stream)
                    if index in time_bases and pts.strip().lstrip('-').isdigit():
                        end = (int(pts)+max(0,int(length)))*time_bases[index]
                        ends[index] = max(ends[index],end)
    if not all(ends):
        raise ValueError(f'无法确定轨道结束时间：{path}')
    return ends


def duration(path, kind, cancelled=lambda:False):
    return stream_ends(path,[kind],cancelled)[0]


def _run(args, tmp, cancelled, on_time=None):
    progress_args = ['-progress', 'progress.txt', '-nostats'] if on_time else []
    with (tmp/'log.txt').open('w+b') as log:
        with subprocess.Popen([get_ffmpeg_exe(), '-nostdin', '-hide_banner', '-v', 'error', '-n', *progress_args, *args],
                              cwd=tmp, stdout=subprocess.DEVNULL, stderr=log, creationflags=FLAGS) as p:
            try:
                while True:
                    if cancelled():
                        raise InterruptedError('已取消交付')
                    try:
                        p.wait(timeout=.2)
                        break
                    except subprocess.TimeoutExpired:
                        if on_time and (tmp/'progress.txt').is_file():
                            values = re.findall(r'out_time_us=(\d+)',(tmp/'progress.txt').read_text(errors='ignore'))
                            if values:
                                on_time(int(values[-1])/1_000_000)
            finally:
                if p.poll() is None:
                    p.kill()
            if p.returncode:
                log.seek(0)
                raise RuntimeError(log.read().decode('utf8', 'replace')[-1000:] or 'FFmpeg 失败')


def deliver(video, tracks, folder, *, ass=None, fmt='mkv', sync=None, tolerance=0.5,
            nico_config=None, nico_lrc=None, nico_roles=None, encoder='libx264',
            progress=lambda text: None, cancelled=lambda: False):
    if not tracks or not tracks.keys() <= VERSIONS.keys():
        raise ValueError('请至少选择一个已有音频的版本')
    if fmt not in ('mp4', 'mkv') or not 0 <= tolerance <= 60:
        raise ValueError('格式或时长容差无效')
    if sync and fmt != 'mp4':
        raise ValueError('调整音频需要 MP4 转码模式')
    video = Path(video).resolve(strict=True)
    if not video.is_file():
        raise ValueError('请选择背景视频')
    if nico_config is not None and not (nico_lrc and Path(nico_lrc).is_file()):
        raise ValueError('使用 NicoKara 渐变双描边引擎需要有效的逐字时间轴 LRC 文件')
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    outputs = {k: folder/(VERSIONS[k]+'.'+fmt) for k in tracks}
    for p in outputs.values():
        if p.exists():
            raise FileExistsError(f'已存在 {p}，请更换输出目录')
    progress('正在检查各轨道时间…')
    seconds = duration(video, 'Video', cancelled)
    inputs = {}
    for key, filename in tracks.items():
        path = Path(filename).resolve(strict=True)
        length = duration(path, 'Audio', cancelled)
        delay = gain = 0.
        if sync and path == Path(sync['target_path']).resolve():
            delay, gain = float(sync['offset_sec']), float(sync['applied_gain_db'])
            if not -60 <= delay <= 60 or not -60 <= gain <= 60:
                raise ValueError('对齐或增益数据异常')
        if abs(length + delay - seconds) > tolerance:
            raise ValueError(f'{VERSIONS[key]} 对齐后 {length+delay:.2f}s，视频 {seconds:.2f}s，'
                             f'超过 {tolerance:g}s 容差，请先复核音轨和片尾')
        inputs[key] = path, delay, gain
    if sync and not any(p == Path(sync['target_path']).resolve() for p, _, _ in inputs.values()):
        raise ValueError('所选版本不包含第 2 步分析的目标音轨')
    with TemporaryDirectory(dir=folder, prefix='.karaoke-') as d:
        tmp = Path(d)
        if nico_config is not None and nico_lrc:
            import n3_model
            import nico_renderer

            cfg = (
                nico_config
                if isinstance(nico_config, n3_model.NicoKaraConfig)
                else n3_model.NicoKaraConfig.from_dict(nico_config)
            )
            progress('正在用 NicoKara 渐变双描边引擎合成字幕画面，各版本共用这次编码…')
            nico_renderer.render_video_subprocess(
                video,
                nico_lrc,
                tmp / 'picture.mp4',
                cfg,
                singer_roles=nico_roles,
                encoder=encoder,
                progress=progress,
                cancelled=cancelled,
            )
            video = tmp / 'picture.mp4'
        elif ass:
            import nico_renderer

            req_enc = (encoder or 'libx264').strip().lower()
            enc_name, enc_args = nico_renderer.h264_encode_args(req_enc, crf=16, preset='veryfast')
            enc_tag = f'（{enc_name}）' if enc_name != 'libx264' else ''
            progress(f'正在合成字幕画面{enc_tag}，各版本共用这次编码')
            shutil.copyfile(ass, tmp/'song.ass')
            try:
                _run(['-i', str(video), '-map', '0:v:0', '-an', '-vf', 'ass=song.ass',
                      *enc_args, 'picture.mp4'], tmp, cancelled,
                     lambda t: progress(f'正在合成字幕画面{enc_tag} · {min(99,int(100*t/seconds))}%'))
            except RuntimeError:
                if req_enc == 'auto' and enc_name != 'libx264' and not cancelled():
                    (tmp / 'picture.mp4').unlink(missing_ok=True)
                    progress(f'硬件编码器 {enc_name} 失败，自动回退 CPU (libx264)…')
                    _run(['-i', str(video), '-map', '0:v:0', '-an', '-vf', 'ass=song.ass',
                          '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '16', '-pix_fmt', 'yuv420p',
                          'picture.mp4'], tmp, cancelled,
                         lambda t: progress(f'正在合成字幕画面 · {min(99,int(100*t/seconds))}%'))
                else:
                    raise
            video = tmp/'picture.mp4'
        for key, (path, delay, gain) in inputs.items():
            progress('正在封装 '+VERSIONS[key])
            args = ['-i', str(video), '-i', str(path), '-map', '0:v:0', '-map', '1:a:0',
                    '-map_metadata', '-1', '-c:v', 'copy']
            if fmt == 'mkv':
                args += ['-c:a', 'copy']
            else:
                adjust = [f'volume={gain}dB']
                if delay > 0:
                    adjust.append(f'adelay={round(delay*1000)}:all=1')
                elif delay < 0:
                    adjust += [f'atrim=start={-delay}', 'asetpts=PTS-STARTPTS']
                adjust += ['apad', f'atrim=duration={seconds}']
                args += ['-af', ','.join(adjust), '-c:a', 'aac', '-b:a', '256k', '-movflags', '+faststart']
            target = tmp/outputs[key].name
            _run([*args, str(target)], tmp, cancelled)
            progress('正在核对音视频尾帧 · '+VERSIONS[key])
            video_end, audio_end = stream_ends(target, ['Video','Audio'], cancelled)
            if abs(video_end-seconds) > .1 or abs(video_end-audio_end) > tolerance+.05:
                raise ValueError(f'封装后时长异常，画面 {video_end:.3f}s，音频 {audio_end:.3f}s')
        if cancelled():
            raise InterruptedError('已取消交付')
        publish_new_files(tmp, folder, (p.name for p in outputs.values()))
    return {'karaoke_'+k: str(p) for k, p in outputs.items()}


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('video')
    ap.add_argument('folder')
    ap.add_argument('--ass')
    ap.add_argument('--nico-config', help='NicoKaraConfig JSON 或 .n3proj 路径（启用渐变双描边引擎）')
    ap.add_argument('--nico-lrc', help='逐字时间轴 LRC（配合 --nico-config 使用）')
    ap.add_argument('--nico-roles', help='声部分色 JSON（可选）')
    ap.add_argument('--fmt', choices=['mkv', 'mp4'], default='mkv')
    ap.add_argument('--encoder', default='libx264', help='视频编码器：libx264 / auto / h264_nvenc / h264_qsv / h264_amf')
    ap.add_argument('--tolerance', type=float, default=.5)
    for key in VERSIONS:
        ap.add_argument('--'+key)
    a = ap.parse_args()
    ncfg = None
    if a.nico_config:
        import n3_model
        p_cfg = Path(a.nico_config)
        ncfg = n3_model.load_n3proj(p_cfg) if p_cfg.suffix.lower() == '.n3proj' else n3_model.NicoKaraConfig.from_dict(json.loads(p_cfg.read_text(encoding='utf-8-sig')))
    nroles = json.loads(Path(a.nico_roles).read_text(encoding='utf-8-sig')) if a.nico_roles else None
    print(json.dumps(deliver(a.video, {k:vars(a)[k] for k in VERSIONS if vars(a)[k]},
                             a.folder, ass=a.ass, fmt=a.fmt, tolerance=a.tolerance,
                             nico_config=ncfg, nico_lrc=a.nico_lrc, nico_roles=nroles,
                             encoder=a.encoder), ensure_ascii=False))
