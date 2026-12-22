"""Local MAD preparation and editable cut planning."""
import sys, json, re, subprocess, hashlib, math, bisect
from pathlib import Path
ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT.parent), str(ROOT.parent/'audio_vendor'), str(ROOT.parent/'vendor')]
from assets import IMAGES
from atomic_files import write_json_atomic
from uuid import uuid4
import numpy as np
from PIL import Image, ImageDraw
from imageio_ffmpeg import get_ffmpeg_exe
from scipy.signal import correlate

FF = get_ffmpeg_exe()
FPS = 24000/1001
FLAGS = getattr(subprocess,'CREATE_NO_WINDOW',0)

def save(path, data):
    write_json_atomic(Path(path), data)


class InvalidMedia(ValueError):
    """An individual input cannot be decoded. Storage and encoder errors stay fatal."""

def read(path):
    return Path(path).read_text(encoding='utf-8-sig')

def media(args):
    return subprocess.check_output([FF,'-nostdin','-loglevel','error',*map(str,args)],creationflags=FLAGS)

def check_cancel(cancelled):
    if cancelled and cancelled():
        raise InterruptedError('已停止初剪')


def _transcode(args, cancelled):
    check_cancel(cancelled)
    cmd = [FF, '-nostdin', '-loglevel', 'error', *map(str, args)]
    with subprocess.Popen(cmd, stderr=subprocess.PIPE, creationflags=FLAGS) as proc:
        try:
            while True:
                try:
                    _, errors = proc.communicate(timeout=.25)
                    break
                except subprocess.TimeoutExpired:
                    check_cancel(cancelled)
            if proc.returncode:
                message = errors.decode(errors='replace')
                if re.search(r'invalid data found|error while decoding|error submitting packet|'
                             r'error decoding|matches no streams|moov atom not found|'
                             r'no packets were passed|invalid png signature|no jpeg data', message, re.I):
                    raise InvalidMedia("无法解码画面，请检查文件是否损坏或下载完整")
                raise ValueError(message[-480:] or '素材转码失败')
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()


def proxy_path(path, folder, audio=False):
    path=Path(path).resolve(strict=True)
    stat=path.stat()
    # Old video proxies permanently cropped the sides or top and bottom.
    revision = '' if audio or path.suffix.lower() in IMAGES else ':fit-v2'
    key=hashlib.sha256(f'{path}:{stat.st_size}:{stat.st_mtime_ns}{revision}'.encode()).hexdigest()[:16]
    return folder/(key+('.wav' if audio else '.mp4'))


def prepare(path, folder, audio=False, cancelled=None):
    check_cancel(cancelled)
    path=Path(path).resolve(strict=True)
    dest=proxy_path(path,folder,audio)
    if dest.is_file() and dest.stat().st_size:
        return dest
    tmp=dest.with_name('tmp_'+uuid4().hex+dest.name)
    try:
        _encode_proxy(path, tmp, audio, cancelled)
        check_cancel(cancelled)
        if not audio and path.suffix.lower() in IMAGES:
            dest.with_suffix('.still').touch()
        tmp.replace(dest)
        return dest
    finally:
        tmp.unlink(missing_ok=True)


def _encode_proxy(path, tmp, audio, cancelled):
    args=['-y','-abort_on','empty_output','-i',path]
    if audio:
        _transcode(args+['-map','0:a:0','-ar',48000,'-ac',2,'-c:a','pcm_s24le',tmp], cancelled)
    elif path.suffix.lower() in IMAGES:
        # Normalize stills to a short editable source, retaining the entire composition.
        filters = ('scale=1920:1080:force_original_aspect_ratio=decrease,'
                   'pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,'
                   'tpad=stop_mode=clone:stop_duration=5,fps=24000/1001')
        _transcode(args+['-an','-vf',filters,'-frames:v',96,'-c:v','libx264','-crf',16,
                    '-tune','stillimage','-preset','veryfast','-pix_fmt','yuv420p',tmp], cancelled)
    else:
        meta=subprocess.run([FF,'-hide_banner','-i',str(path)],capture_output=True,creationflags=FLAGS).stderr.decode(errors='replace')
        line=next((x for x in meta.splitlines() if 'Video:' in x and 'attached pic' not in x),'')
        args+=['-map','0:V:0','-an']
        if (('hevc' in line or 'h264' in line) and '23.98 fps' in line and '1920x1080' in line
                and 'rotation of' not in meta and ('SAR ' not in line or 'SAR 1:1 ' in line)):
            _transcode(args+['-c:v','copy','-tag:v','hvc1' if 'hevc' in line else 'avc1','-video_track_timescale',24000,tmp], cancelled)
        else:
            filters = ('fps=24000/1001,scale=1920:1080:force_original_aspect_ratio=decrease:'
                       'force_divisible_by=2:reset_sar=1,pad=1920:1080:(ow-iw)/2:(oh-ih)/2')
            _transcode(args+['-vf',filters,'-c:v','libx264','-preset','veryfast','-crf',17,'-pix_fmt','yuv420p',tmp], cancelled)

def black_ranges(mask):
    """Half-open runs of at least three near-black proxy frames."""
    changes = np.flatnonzero(np.diff(np.asarray([False, *mask, False], dtype=np.int8)))
    return [[int(a), int(b)] for a, b in changes.reshape(-1, 2) if b-a >= 3]


def mark_black_ranges(shots, ranges):
    """Keep numbering and lock bounds, but limit automatic picks to one clean span."""
    if not ranges:
        return shots
    result = []
    cursor = 0
    for shot in shots:
        start, end = shot['start'], shot['end']
        while cursor < len(ranges) and ranges[cursor][1] <= start:
            cursor += 1
        if cursor == len(ranges) or ranges[cursor][0] >= end:
            result.append(shot)
            continue
        spans = []
        left = start
        for i in range(cursor, len(ranges)):
            a, b = ranges[i]
            if a >= end:
                break
            # Match the four-frame cut margin used by the scene detector.
            if left < a - 4:
                spans.append((left, a - 4))
            left = b + 4
        if left < end:
            spans.append((left, end))
        clean = max(spans, key=lambda pair: pair[1]-pair[0], default=None)
        result.append(dict(shot, clean_span=clean))
    return result


def scan(video, cancelled=None):
    check_cancel(cancelled)
    cache=video.with_suffix('.json')
    cached = json.loads(read(cache)) if cache.exists() else None
    still = len(video.stem)==16 and video.with_suffix('.still').exists()
    # Sidecar for existing proxies: old numbered shot sheets must stay intact.
    black_cache = video.with_suffix('.black-v1.json')
    if cached is not None:
        if still or not cached:
            return cached
        if black_cache.exists():
            return mark_black_ranges(cached, json.loads(read(black_cache)))
    if still:
        thumb=media(['-i',video,'-vf','scale=128:72','-frames:v',1,'-f','rawvideo','-pix_fmt','rgb24','-'])
        board=Image.new('RGB',(128,88))
        board.paste(Image.frombytes('RGB',(128,72),thumb))
        board.save(video.with_name(video.stem+'_1.jpg'),quality=92)
        shots=[dict(start=4,end=92,motion=0)]
        save(cache,shots)
        return shots
    cmd=[FF,'-nostdin','-loglevel','error','-i',str(video),'-vf','scale=128:72:flags=fast_bilinear','-pix_fmt','rgb24','-f','rawvideo','-']
    diff,light,thumbs,black=[],[],[],[]
    prev=None
    with subprocess.Popen(cmd,stdout=subprocess.PIPE,creationflags=FLAGS) as proc:
        while True:
            if cancelled and cancelled():
                proc.kill()
                raise InterruptedError('已停止镜头扫描')
            chunk=proc.stdout.read(128*72*3*48)
            if not chunk:
                break
            frames=np.frombuffer(chunk,np.uint8).reshape(-1,72,128,3)
            dark = np.all(frames[:, ::3, ::3] <= 24, axis=3)
            black.extend(dark.mean(axis=(1, 2)) >= .98)
            if cached is not None:
                continue
            thumbs.extend(Image.fromarray(x) for x in frames[::8])
            small=frames[:,::3,::3].astype(np.int16)
            light.extend(small.mean((1,2,3)))
            if prev is None:
                prev=small[:1]
            diff.extend(np.abs(np.diff(np.concatenate((prev,small)),axis=0)).mean((1,2,3)))
            prev=small[-1:]
        if proc.wait() or not black:
            raise InvalidMedia('视频解码失败 '+str(video))
    check_cancel(cancelled)
    ranges = black_ranges(black)
    save(black_cache, ranges)
    if cached is not None:
        return mark_black_ranges(cached, ranges)
    d=np.array(diff)
    edges=[0,*np.where((d>14)&(d>np.roll(d,1)*1.6)&(d>np.roll(d,-1)*1.6))[0].tolist(),len(d)]
    shots=[]
    for a,b in zip(edges,edges[1:]):
        if b-a<27 or not 18<np.mean(light[a:b])<239:
            continue
        # Give long uncut takes several distinct candidate windows.
        blocks=max(1,(b-a)//round(FPS*5))
        for j in range(blocks):
            left=a+(b-a)*j//blocks
            right=a+(b-a)*(j+1)//blocks
            shots.append(dict(start=left+4,end=right-4,motion=round(float(np.mean(d[left+2:right-1])),3)))
    for page in range(0,len(shots),80):
        board=Image.new('RGB',(1280,8*88))
        draw=ImageDraw.Draw(board)
        for i,s in enumerate(shots[page:page+80]):
            x,y=i%10*128,i//10*88
            mid=(s['start']+s['end'])//2
            board.paste(thumbs[mid//8],(x,y))
            draw.text((x,y+72),f'#{page+i+1}   {mid/FPS:.1f}s')
        board.save(video.with_name(f'{video.stem}_{page//80+1}.jpg'),quality=90)
    save(cache,shots)
    return mark_black_ranges(shots, ranges)

def quiet_tail(stereo):
    """First quiet 10 ms block of a sustained trailing silence at 12 kHz."""
    # Measure both channels before downmixing so phase cancellation cannot
    # silence a stereo outro. Include the partial final block.
    blocks = np.pad(stereo, ((0, -len(stereo) % 120), (0, 0))).reshape(-1, 120, 2)
    power = np.max(np.mean(blocks ** 2, axis=1), axis=1)
    if not len(power) or power.max() < 1e-4:
        return None
    last = np.flatnonzero(power > 1e-6)[-1]
    start = int(last + 1) / 100
    return start if len(stereo) / 12000 - start >= 1.5 else None


def timing(audio, *, detect_tail=False):
    stereo=np.frombuffer(media(['-i',audio,'-ac',2,'-ar',12000,'-f','f32le','-']),'<f4').reshape(-1,2)
    x=stereo.mean(axis=1)
    if len(x)<36000:
        raise ValueError('歌曲需要至少 3 秒')
    spectrum=np.abs(np.fft.rfft(x[:len(x)//120*120].reshape(-1,120)*np.hanning(120)))
    flux=np.maximum(0,np.diff(np.log1p(spectrum),axis=0)).sum(1)
    corr=correlate(flux-flux.mean(),flux-flux.mean(),method='fft')[len(flux)-1:]
    period=int(np.argmax(corr[32:91])+32)
    phase=np.argmax(np.bincount(np.arange(len(flux))%period,weights=flux))
    result = len(x)/12000,period/100,float(phase)/100,flux
    return (*result, quiet_tail(stereo)) if detect_tail else result

def lyric_lines(path):
    """Keep each displayed character's onset so a cut can follow a word within a line."""
    if not path:
        return []
    import lyrics as lrc
    data=lrc.read_text(path)[0]
    offset=re.search(r'\[offset:([+-]?\d+)\]',data,re.I)
    shift=-int(offset[1])/1000 if offset else 0
    result=[]
    for line in data.splitlines():
        line=lrc.normalize_timed_line(line.strip())
        if not line.startswith(('[','<')) or '[kana:' in line:
            continue
        parts=re.findall(r'[\[<](\d+):(\d+)(?:[.:](\d+))?[\]>]([^\[<]*)',line)
        raw=''.join(p[3] for p in parts)
        text=raw.strip(' ●')
        if not text:
            continue
        onsets=[]
        for m,s,f,word in parts:
            t=max(0,round(int(m)*60+int(s)+float('0.'+f)+shift,3))
            onsets.extend([t]*len(word))
        start=len(raw)-len(raw.lstrip(' ●'))
        times=onsets[start:start+len(text)]
        result.append((times[0],text,times))
    return sorted(result)


def lyrics(path):
    return [[start,text] for start,text,_ in lyric_lines(path)]


def music_sections(duration, beat, phase, flux):
    """Estimate sustained onset density, not verse/chorus labels, on the beat grid."""
    if duration < 24 * beat or not len(flux):
        return []
    grid = np.arange(phase, duration, beat)
    edges = np.clip(np.rint(grid * 100).astype(int), 0, len(flux))
    integral = np.concatenate(([0.], np.cumsum(flux, dtype=float)))

    def average(a, b):
        return (integral[b] - integral[a]) / np.maximum(1, b-a)

    indices = np.arange(len(edges))
    smooth = average(edges[np.maximum(0, indices-4)], edges[np.minimum(len(edges)-1, indices+4)])
    low, high = np.percentile(smooth, [15, 85])
    if high - low < max(1e-6, high * .28):
        return []
    strength = (smooth-low) / (high-low)
    labels = np.where(strength >= .72, 'drive', np.where(strength <= .25, 'calm', 'steady'))
    # Require sustained changes. Ignore isolated drum fills and short crossings.
    changes = np.flatnonzero(labels[1:] != labels[:-1]) + 1
    runs = []
    for a, b in zip([0, *changes], [*changes, len(labels)]):
        if b-a < 12:
            continue
        if not runs or runs[-1][1] != labels[a]:
            runs.append((int(a), str(labels[a])))
    if len(runs) < 2:
        return []
    result = []
    for i, (index, kind) in enumerate(runs):
        frame = 0
        if i:
            # Refine the change point with four beats on either side.
            near = np.arange(max(4, index-3), min(len(edges)-4, index+4))
            delta = average(edges[near], edges[near+4]) - average(edges[near-4], edges[near])
            frame = round(float(grid[near[np.argmax(abs(delta))]]) * FPS)
        result.append(dict(frame=frame, kind=kind))
    return result


def boundaries(duration,beat,phase,flux,marks,sections=()):
    total=round(duration*FPS)
    points=[0]
    starts = [section["frame"] for section in sections]
    anchors=[t for t,_ in marks if t<duration]
    while total-points[-1]>round(3*FPS):
        t=points[-1]/FPS
        energy=np.mean(flux[int(100*t):int(100*t)+180])
        target=1.55 if energy>flux.mean() else 2.25
        if sections:
            section = sections[bisect.bisect_right(starts, points[-1])-1]
            base = {"calm": 2.6, "steady": 2., "drive": 1.4}[section["kind"]]
            target = .8 * base + .2 * target
        step=max(1,round(target/beat))
        end=phase+round((t-phase)/beat+step)*beat
        end=max(t+1.1,min(t+2.9,end))
        near=[x for x in anchors if t+1.0<=x<=min(t+3,duration-.95)]
        if near and near[0]<end+.65:
            end=near[0]
        if sections:
            upcoming = bisect.bisect_right(starts, points[-1])
            if upcoming < len(starts):
                change = starts[upcoming] / FPS
                if 1 <= change-t <= 3 and duration-change >= 1:
                    end = change
                elif 3 < change-t and 0 < change-end < 1:
                    end = change - 1
        if duration-end<1:
            end=duration-1
        points.append(round(end*FPS))
    return points+[total]

