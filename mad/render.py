"""Stream one V1 edit to the bundled encoder. Frame counts use absolute cut times."""
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory, SpooledTemporaryFile

import numpy as np
from engine import FF, FLAGS
from project_ir import fps_of, load_shot_library
from transition_timing import safe_tail, tail_timing, transition_frames


def audio_args(tracks):
    solo = any(t.get('solo') for t in tracks)
    inputs, filters = [], []
    for track in tracks:
        if track.get('mute') or (solo and not track.get('solo')):
            continue
        path = Path(track['path']).resolve(strict=True)
        offset = float(track['offset_sec'])
        trim = float(track['source_in_sec']) + max(-offset, 0)
        duration = float(track.get('duration_sec', 0))
        if duration and duration <= trim:
            continue
        inputs.extend(['-i', str(path)])
        end = f':end={duration}' if duration else ''
        delay = round(max(0, offset)*48000)
        index = len(filters)+1
        gain = float(track['gain_db'])
        filters.append(f'[{index}:a:0]aresample=48000,atrim=start={trim}{end},'
                       f'asetpts=PTS-STARTPTS,volume={gain}dB,adelay={delay}S:all=1[a{index}]')
    if not filters:
        return ['-map','0:v','-an']
    count = len(filters)
    mix = ''.join(f'[a{i+1}]' for i in range(count))
    filters.append(mix + f'amix=inputs={count}:normalize=0,alimiter=limit=0.98:level=0:latency=1,apad[out]')
    return inputs + ['-filter_complex',';'.join(filters),'-map','0:v','-map','[out]',
                     '-c:a','aac','-ac','2','-b:a','256k','-shortest']


def preview_layers(clips, index, frame, fps, videos, library):
    """Yield outgoing and current source frames with independent transform clocks."""
    def overlap(i):
        if i < 0 or i + 1 >= len(clips):
            return 0
        left, right = clips[i:i+2]
        return transition_frames(left, right, fps, fps)

    blend = overlap(index - 1)
    offset = frame - clips[index]['start']
    for i in range(index - int(offset < blend), index + 1):
        clip = clips[i]
        if not 0 <= clip['source'] < len(videos):
            continue
        source = videos[clip['source']]
        rate = float(source.get('fps') or fps)
        tail = overlap(i)
        local = frame - clip['start']
        elapsed = local / fps
        if tail:
            handle = safe_tail(clip, library.get(clip.get('shot')), fps, rate, fps, tail)
            start, stretch = tail_timing(clip['length']/fps, fps, tail, handle)
            if elapsed > start:
                elapsed = start + (elapsed-start) / (1+stretch)
        pos = clip['frame'] + math.floor(elapsed * rate * clip['speed'] + 1e-7)
        alpha = (offset+1)/(blend+1) if i == index and offset < blend else 1.
        yield source['path'], pos, rate, dict(clip, length=clip['length']+tail), local, alpha


def clip_filters(clip, count, rate, width, height, fps, tail=0, handle=0):
    speed = float(clip['speed'])
    size = float(clip['scale'])/100
    if not (0 < speed <= 100 and 0 < size <= 8):
        raise ValueError('无效的速度或缩放比例 '+clip['id'])
    effect = clip['effect']
    length = clip['length'] / fps
    duration = length + handle / rate
    filters = [f'trim=duration={duration*speed:.9f}', 'settb=AVTB', f'setpts=(PTS-STARTPTS)/{speed}']
    if handle < tail:
        # Without enough handles, slow only the end of the outgoing shot.
        # Keep the incoming clip, music and all subsequent edits at their original times.
        start, stretch = tail_timing(length, rate, tail, handle)
        filters.append(f"setpts='PTS+max(0,PTS-{start:.9f}/TB)*{stretch:.9f}'")
    count += tail
    filters += [f'fps={rate}:round=near', 'tpad=stop_mode=clone:stop_duration=0.25',
               f'scale={width}:{height}:force_original_aspect_ratio=decrease',
               f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2', 'setsar=1']
    if effect == 'push':
        # Evaluate at output cadence, avoiding pixel jumps from a rounded crop centre.
        factor = f'1+0.02*(1-cos(PI*on/{max(count-1,1)}))'
        filters.extend([f'scale={width*2}:{height*2}:flags=bilinear',
                        f"zoompan=z='{factor}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1:s={width}x{height}:fps={rate}"])
    if size != 1:
        filters.append(f'scale={max(2,round(width*size/2)*2)}:{max(2,round(height*size/2)*2)}')
        filters.append(f'crop={width}:{height}' if size>1 else f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2')
    opacity = float(clip['opacity'])
    if not 0 <= opacity <= 1:
        raise ValueError('不透明度超出范围')
    if opacity < 1:
        filters.append(f"lutyuv=y='16+(val-16)*{opacity}':u='128+(val-128)*{opacity}':v='128+(val-128)*{opacity}'")
    fade = max(1,min(count//2,round(rate*.32)))
    if effect in ('fade_in','flash'):
        filters.append(f'fade=in:0:{fade}' if effect=='fade_in' else f'fade=in:0:{max(1,fade//2)}:color=white')
    if effect == 'fade_out':
        filters.append(f'fade=out:{count-fade}:{max(1,fade-1)}')
    return ','.join(filters)


def render(project, destination, rate=60, progress=lambda current,total: None, cancelled=lambda: False):
    target = Path(destination).resolve()
    if target.suffix.lower() != '.mp4' or target.exists():
        raise ValueError('请选择一个新的 MP4 文件名')
    tracks = [v for v in project['tracks']['video'] if v['clips'] and not v.get('muted')]
    if len(tracks)!=1:
        raise ValueError('直接导出需要一条可见视频轨')
    clips = tracks[0]['clips']
    fps = fps_of(project)
    width,height = 1920,1080
    byte_count = width*height*3//2
    if rate not in (24,30,60):
        raise ValueError('请选择 24、30 或 60 fps')
    end = clips[-1]['start']+clips[-1]['length']
    duration = end/fps
    audio = project['tracks']['audio']
    if audio and abs(audio[0]['duration_sec']-duration)<0.5/fps:
        duration = audio[0]['duration_sec']
    total = round(duration*rate)
    blends = [0] + [transition_frames(a, b, fps, rate) for a, b in zip(clips, clips[1:])] + [0]
    library = load_shot_library(project) if any(blends) else {}
    target.parent.mkdir(parents=True,exist_ok=True)
    common = [FF,'-nostdin','-v','error']
    encoder = common + ['-f','rawvideo','-pix_fmt','yuv420p','-s',f'{width}x{height}',
                        '-r',str(rate),'-i','pipe:0'] + audio_args(audio)
    encoder += ['-c:v','libx264','-preset','veryfast','-crf','17','-pix_fmt','yuv420p',
                '-movflags','+faststart','-t',str(total/rate)]
    with TemporaryDirectory(dir=target.parent,prefix='.mad-') as tmp:
        partial = Path(tmp)/'video.mp4'
        log = Path(tmp)/'ffmpeg.log'
        with log.open('wb') as errors, SpooledTemporaryFile(max_size=24*1024*1024, dir=tmp) as overlap:
            enc = subprocess.Popen(encoder+[str(partial)],stdin=subprocess.PIPE,stderr=errors,creationflags=FLAGS)
            try:
                cursor = 0
                for index, clip in enumerate(clips):
                    if cancelled():
                        raise InterruptedError('已取消导出')
                    progress(index,len(clips))
                    if clip['start'] != cursor:
                        raise ValueError('请先处理时间轴空隙或重叠 '+clip['id'])
                    cursor += clip['length']
                    limit = total if index==len(clips)-1 else round(cursor*rate/fps)
                    count = limit-round(clip['start']*rate/fps)
                    if count<=0:
                        raise ValueError('片段过短 '+clip['id'])
                    src = project['media']['videos'][clip['source']]
                    source_rate = float(src.get('fps') or fps)
                    path = Path(src['path']).resolve(strict=True)
                    blend, tail = blends[index:index+2]
                    handle = safe_tail(clip, library.get(clip.get('shot')), fps, source_rate, rate, tail) if tail else 0
                    args = common + ['-ss',str(clip['frame']/source_rate),'-i',str(path),'-an',
                                     '-vf',clip_filters(clip,count,rate,width,height,fps,tail,handle),
                                     '-frames:v',str(count+tail),'-pix_fmt','yuv420p','-f','rawvideo','pipe:1']
                    dec = subprocess.Popen(args,stdout=subprocess.PIPE,stderr=errors,creationflags=FLAGS)
                    overlap.seek(0)
                    try:
                        for j in range(count + tail):
                            if cancelled():
                                raise InterruptedError('已取消导出')
                            frame = dec.stdout.read(byte_count)
                            if len(frame)!=byte_count:
                                raise RuntimeError(f'片段 {clip["id"]} 帧不足，请检查入点与素材。')
                            if j >= count:
                                if j == count:
                                    overlap.seek(0)
                                    overlap.truncate()
                                overlap.write(frame)
                                continue
                            if j < blend:
                                alpha = (j+1)/(blend+1)
                                old = np.frombuffer(overlap.read(byte_count),np.uint8)
                                new = np.frombuffer(frame,np.uint8)
                                frame = (old*np.float32(1-alpha)+new*np.float32(alpha)).astype(np.uint8).tobytes()
                            enc.stdin.write(frame)
                        if dec.wait():
                            raise RuntimeError('解码失败 '+path.name)
                    finally:
                        if dec.poll() is None:
                            dec.kill()
                        dec.stdout.close()
                        dec.wait()
                enc.stdin.close()
                if enc.wait():
                    raise RuntimeError('编码失败')
            except Exception as exc:
                enc.kill()
                enc.wait()
                if isinstance(exc,InterruptedError):
                    raise
                raise RuntimeError(str(exc)+' '+log.read_text(encoding='utf8',errors='replace')[-800:]) from exc
            finally:
                if not enc.stdin.closed:
                    try:
                        enc.stdin.close()
                    except OSError:
                        pass
        partial.rename(target)
    return target

