"""Extra source samples for MAD shot ranking. Caches contain no user decisions."""
from hashlib import sha256
from pathlib import Path
import json
import subprocess
import time

import numpy as np
from PIL import Image

import engine


def sample_positions(shot):
    # The edit uses the middle of each shot, even if the source is much longer.
    a,b=shot['start'],shot['end']
    mid=(a+b)//2
    radius=min(round(engine.FPS*.65),max(1,(b-a)//4))
    return sorted({max(a,mid-radius),mid,min(b-1,mid+radius)})


def source_images(path, positions):
    """Stream selected frames in display order, avoiding one seek per sample."""
    frames=sorted(set(positions))
    if not frames:
        return
    width,height=320,180
    size=width*height*3
    for start in range(0,len(frames),72):
        batch=frames[start:start+72]
        # Rebase for a later batch on the normalized CFR source.
        offset=max(0,batch[0]-2)
        expr='+'.join(f'eq(n\\,{p-offset})' for p in batch)
        args=[engine.FF,'-nostdin','-v','error','-ss',f'{offset/engine.FPS:.9f}',
              '-i',str(path),'-map','0:v:0','-an','-vf',f'select={expr},scale={width}:{height}:flags=area',
              '-fps_mode','passthrough','-frames:v',str(len(batch)),'-pix_fmt','rgb24','-f','rawvideo','-']
        with subprocess.Popen(args,stdout=subprocess.PIPE,creationflags=engine.FLAGS) as proc:
            try:
                for frame in batch:
                    data=proc.stdout.read(size)
                    if len(data)!=size:
                        raise ValueError(f'{path.name} 第 {frame} 帧读取失败，检查素材长度或改用单帧模式')
                    yield frame,Image.frombytes('RGB',(width,height),data)
                if proc.wait(timeout=20):
                    raise ValueError(f'{path.name} 多帧解码失败')
            finally:
                if proc.poll() is None:
                    proc.kill()


def appearance(image):
    return image.convert('RGB').resize((12,8),Image.Resampling.BOX).tobytes().hex()


def motion_profile(image):
    """Four horizontal strips for motion comparisons, 256 bytes before hex encoding."""
    return image.convert("L").resize((64, 4), Image.Resampling.BOX).tobytes().hex()


_GRID_W,_GRID_H=64,36
_SHIFT_X,_SHIFT_Y=9,5
# Six disjoint regions, excluding the edges where any translation loses content.
_TILES=tuple((y,x) for y in (5,18) for x in (9,24,39))


def motion_grid(image):
    """A small 2-D luma sample, distinct from the old four-strip profile."""
    return image.convert('L').resize((_GRID_W,_GRID_H),Image.Resampling.BOX).tobytes().hex()


def _grid(value):
    try:
        return np.frombuffer(bytes.fromhex(value),np.uint8).reshape(_GRID_H,_GRID_W).astype(np.float32)
    except (TypeError,ValueError):
        return None


def _translation(left,right):
    """Agree on shift across distributed parts of the frame, or abstain."""
    shifts=[]
    wide=np.lib.stride_tricks.sliding_window_view(right,(11,15))
    xs=np.arange(-_SHIFT_X,_SHIFT_X+1)
    ys=np.arange(-_SHIFT_Y,_SHIFT_Y+1)
    for index,(y,x) in enumerate(_TILES):
        base=left[y:y+11,x:x+15]
        if float(base.std())<7:
            continue
        ref=wide[y-_SHIFT_Y:y+_SHIFT_Y+1,x-_SHIFT_X:x+_SHIFT_X+1]
        diff=ref-base
        # Offset in brightness alone is not motion. Remove it per tile.
        diff-=diff.mean(axis=(-1,-2),keepdims=True)
        costs=np.abs(diff).mean(axis=(-1,-2))
        i,j=np.unravel_index(np.argmin(costs),costs.shape)
        dy,dx=int(ys[i]),int(xs[j])
        best,static=float(costs[i,j]),float(costs[_SHIFT_Y,_SHIFT_X])
        if not dx or abs(dy)>max(1.,.65*abs(dx)) or abs(dx)==_SHIFT_X or abs(dy)==_SHIFT_Y:
            continue
        outside=(np.abs(ys[:,None]-dy)>1)|(np.abs(xs[None,:]-dx)>1)
        if best>20 or static-best<2.2 or best>.76*static or costs[outside].min()<best+.85:
            continue
        shifts.append((index,dx,dy))
    if len(shifts)<3:
        return None
    # Enforce one roughly uniform translation, not zoom / an isolated subject.
    dx=float(np.median([x for _,x,_ in shifts]))
    dy=float(np.median([y for _,_,y in shifts]))
    support=[i for i,x,y in shifts if abs(x-dx)<=1.5 and abs(y-dy)<=1.5]
    conflicting=sum(x*dx<=0 for _,x,_ in shifts)
    if (conflicting or len(support)<3 or len({i//3 for i in support})<2
            or len({i%3 for i in support})<2):
        return None
    return dx,dy,len(support)


def motion_measure(records):
    if len(records)!=3 or not all(r.get('motion_grid') for r in records):
        return {}
    if any(r.get('blank') or r.get('text') for r in records):
        return {}
    a,b,c=[_grid(r['motion_grid']) for r in records]
    if any(p is None for p in (a,b,c)):
        return {}
    ab,bc=_translation(a,b),_translation(b,c)
    if ab is None or bc is None or ab[0]*bc[0]<=0:
        return {}
    if abs(ab[0]-bc[0])>max(2.,.65*max(abs(ab[0]),abs(bc[0]))):
        return {}
    return dict(motion_x=1 if ab[0]>0 else -1,
                motion_confidence=round(min(ab[2],bc[2])/6,3))


def motion_vote(info):
    """Convert trusted new samples or softer v2-cache evidence to a safe vote."""
    direction=info.get('motion_x')
    if type(direction) is not int or direction not in (-1,1) or info.get('blank') or info.get('text'):
        return 0,0.
    score=info.get('motion_confidence',.5)
    if type(score) not in (int,float) or not .49<=score<=1.:
        return 0,0.
    return direction,score


def horizontal_motion(records):
    if any(r.get('motion_grid') for r in records):
        return motion_measure(records).get('motion_x',0)
    return _legacy_horizontal_motion(records)


def _legacy_horizontal_motion(records):
    """Infer consistent on-screen movement, abstaining on cuts and ambiguous patterns."""
    if len(records) != 3 or not all(r.get("motion_profile") for r in records):
        return 0
    frames = [np.frombuffer(bytes.fromhex(r["motion_profile"]), np.uint8).reshape(4, 64).astype(float)
              for r in records]
    directions = []
    for left, right in zip(frames, frames[1:]):
        origin = left[:, 8:-8]
        costs = np.array([np.abs(origin - right[:, 8+dx:56+dx]).mean(axis=1)
                          for dx in range(-8, 9)])
        shift = costs.argmin(axis=0) - 8
        best = costs.min(axis=0)
        reliable = (origin.std(axis=1) >= 8) & (costs[8] - best >= 3) & (best < costs[8] * .65)
        # A second, equally plausible displacement is common on repeating backgrounds.
        alternatives = np.abs(np.arange(-8, 9)[:, None] - shift) > 1
        reliable &= np.where(alternatives, costs, np.inf).min(axis=0) > best + 1
        votes = np.sign(shift[reliable]).sum()
        if abs(votes) < 2:
            return 0
        directions.append(int(np.sign(votes)))
    return directions[0] if directions[0] == directions[1] else 0


def analyze_samples(path, entries, analyzer, cache_dir, status, backend='auto', cancelled=None):
    from shot_vision import _save,has_text
    from vision_backend import cache_version
    path=Path(path)
    stat=path.stat()
    version=cache_version('three-v2',backend)
    token=sha256(f'{version}:{path.resolve()}:{stat.st_mtime_ns}:{stat.st_size}'.encode()).hexdigest()[:20]
    cache=Path(cache_dir)/(token+'.samples.json')
    try:
        records=json.loads(cache.read_bytes()) if cache.is_file() else {}
        if not isinstance(records,dict):
            records={}
    except ValueError:
        records={}
    positions={key:sample_positions(shot) for key,shot in entries}
    missing=sorted({p for group in positions.values() for p in group
                    if not records.get(str(p),{}).get('motion_grid')})
    if missing:
        status(f'多帧复核 · {path.name} · 待读取 {len(missing)} 帧')
        started = time.monotonic()
        for index,(frame,image) in enumerate(source_images(path,missing),1):
            if cancelled and cancelled():
                if index > 1:
                    _save(cache,records)
                raise InterruptedError('已停止多帧复核')
            # Add the new geometric grid without rerunning the semantic model.
            record=records.get(str(frame))
            if record is None:
                record=analyzer.describe(image)
                gray=np.asarray(image.convert('L'))
                record.update(frame=frame,appearance=appearance(image),
                              blank=bool((gray<9).mean()>.96 or (gray>246).mean()>.96),
                              text=has_text(image,analyzer.ocr))
            record['motion_grid']=motion_grid(image)
            records[str(frame)]=record
            if index%90==0 or index==len(missing):
                _save(cache,records)
                remaining = round((time.monotonic() - started) * (len(missing)-index) / index)
                eta = f' · 本素材预计剩余 {remaining//60} 分 {remaining%60} 秒' if remaining else ''
                status(f'多帧复核 · {index}/{len(missing)}{eta}')
    else:
        status(f'复用多帧分析 · {len(positions)} 个镜头')
    return {key:[records[str(p)] for p in group] for key,group in positions.items()}



def annotate_motion_only(sources,library,cache_dir,status,cancelled=None):
    """Optional analysis: on-screen shifts without loading any AI models."""
    from shot_vision import _save
    for index,source in enumerate(sources):
        path=Path(source['path'])
        if path.with_suffix('.still').exists():
            continue
        entries=[(key,s) for key,s in library.items() if s['source']==index
                 and not s.get('vision',{}).get('sample_frames')]
        if not entries:
            continue
        positions={key:sample_positions(s) for key,s in entries}
        try:
            stat=path.stat()
        except OSError:
            status(f'画面方向 · 无法读取 {path.name}，按原规则继续')
            continue
        token=sha256(f'motion-only-v1:{path.resolve()}:{stat.st_mtime_ns}:{stat.st_size}'.encode()).hexdigest()[:20]
        cache=Path(cache_dir)/(token+'.motion.json')
        try:
            grids=json.loads(cache.read_bytes()) if cache.is_file() else {}
            if not isinstance(grids,dict):grids={}
        except (ValueError,OSError):
            grids={}
        missing=sorted({p for group in positions.values() for p in group
                        if not isinstance(grids.get(str(p)),str)})
        if missing:
            status(f'画面方向 · {path.name} · 待读取 {len(missing)} 帧（不加载模型）')
            try:
                for frame,image in source_images(path,missing):
                    if cancelled and cancelled():
                        _save(cache,grids)
                        raise InterruptedError('已停止画面方向分析')
                    grids[str(frame)]=motion_grid(image)
            except InterruptedError:
                raise
            except (OSError,ValueError,subprocess.SubprocessError) as exc:
                status(f'画面方向 · {path.name} 抽帧失败，按原规则继续：{exc}')
                continue
            try:
                _save(cache,grids)
            except OSError:
                status(f'画面方向 · 本次结果可用，但无法写入 {path.name} 的缓存')
        else:
            status(f'复用画面方向缓存 · {len(positions)} 个镜头')
        for key,shot in entries:
            group=positions[key]
            result=motion_measure([{'motion_grid':grids[str(p)]} for p in group])
            info=shot.setdefault('vision',{})
            if result and not info.get('blank') and not info.get('text'):
                info.update(result)
                info['motion_sample_frames']=group


class CompositionIndex:
    """Compare downsampled layout and edges to every previously used shot."""
    def __init__(self, library):
        keys=[]
        pixels=[]
        hashes=[]
        for key,shot in library.items():
            info=shot.get('vision') or {}
            raw=info.get('appearance')
            if not raw or not info.get('hash'):
                continue
            try:
                image=bytes.fromhex(raw)
                bits=int(info['hash'],16)
            except (TypeError,ValueError):
                continue
            if len(image)!=288:
                continue
            keys.append(key)
            pixels.append(np.frombuffer(image,np.uint8))
            hashes.append(bits)
        self.keys=keys
        self.indices={k:i for i,k in enumerate(keys)}
        self.pixels=np.asarray(pixels,dtype=np.int16)
        self.hashes=hashes
        self.previous={}
        self._seen=set()

    def remember(self,key):
        if key not in self.indices or key in self._seen:
            return
        self._seen.add(key)
        n=self.indices[key]
        distance=np.abs(self.pixels-self.pixels[n]).mean(axis=1)
        for i in np.flatnonzero(distance<=12):
            # Disallow grouping two unrelated dark shots based on color alone.
            if i!=n and (self.hashes[i]^self.hashes[n]).bit_count()<=12:
                self.previous.setdefault(self.keys[i],key)

