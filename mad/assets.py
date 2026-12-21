"""Shared material choices for the desktop wizard and agent jobs."""
from pathlib import Path
import re
import math
import bisect

IMAGES = {'.jpg', '.jpeg', '.png', '.bmp', '.webp', '.tiff', '.tif'}
VIDEOS = {'.mp4', '.mov', '.m4v', '.mkv', '.webm', '.avi', '.ts', '.m2ts'}
ROLES = {'auto':'自动', 'main':'主素材', 'insert':'穿插', 'intro':'开场',
         'outro':'结尾', 'at':'指定时间', 'skip':'跳过'}


def suggest(name):
    path = Path(name).resolve()
    stem = path.stem.lower()
    kind = 'image' if path.suffix.lower() in IMAGES else 'video'
    if re.search(r'水印|片头曲|片尾曲|credit[s]?|logo|^preview_\d+|^(?:op|ed)\d*$', stem):
        role, reason = 'skip', '文件名提示片头片尾、标识或预览图'
    elif re.search(r'封面|开场|开头|intro|opening|cover|タイトル', stem):
        role, reason = 'intro', '文件名提示封面或开场'
    elif re.search(r'结尾|尾声|outro|ending|片尾', stem):
        role, reason = 'outro', '文件名提示尾声'
    elif kind == 'image':
        role, reason = 'insert', '图片适合在段落间穿插'
    else:
        role, reason = 'auto', '按节拍和镜头运动选取'
    return dict(path=str(path), kind=kind, role=role, reason=reason, time='', note='')


def discover(root):
    folder = Path(root).resolve(strict=True)
    if not folder.is_dir():
        raise ValueError('请选择素材目录')
    files = []
    for path in folder.rglob('*'):
        if path.suffix.lower() not in VIDEOS | IMAGES or not path.is_file():
            continue
        if not path.stat().st_size or not path.resolve().is_relative_to(folder):
            continue
        if any(part.startswith('.') for part in path.relative_to(folder).parts):
            continue
        if (path.parent / 'mad_project.json').exists() or (path.parent / '.mad-cache').exists():
            continue
        files.append(path)
    files.sort(key=lambda p: re.sub(r'\d+', lambda m: m[0].zfill(10), str(p).casefold()))
    return dict(folder=str(folder), instructions='', assets=[suggest(p) for p in files])


def seconds(value):
    parts = str(value).strip().replace('：', ':').split(':')
    if not re.fullmatch(r'(?:\d+:){0,2}\d+(?:\.\d+)?', ':'.join(parts)):
        raise ValueError('时间请填秒数或分:秒，例如 01:15.5')
    result = 0.
    for i, part in enumerate(parts):
        number = float(part)
        if not math.isfinite(number) or (i and number >= 60):
            raise ValueError('无效的时间 '+str(value))
        result = result * 60 + number
    return result


def selected(config):
    if 'assets' in config:
        rows = config['assets']
    elif config.get('folder'):
        rows = discover(config['folder'])['assets']
    else:
        rows = [dict(suggest(p), role='auto') for p in dict.fromkeys(config['videos'])]
    result = []
    for row in rows:
        if row['role'] not in ROLES:
            raise ValueError('未知素材用途 '+row['role'])
        if row['role'] != 'skip':
            item = dict(row)
            item['kind'] = suggest(row['path'])['kind']
            result.append(item)
    if not result:
        raise ValueError('请至少启用一份素材')
    return result


def assignments(rows, points, fps):
    """Reserve specific song intervals before the automatic pass."""
    reserved = {}
    count = len(points)-1
    for idx, row in enumerate(rows):
        if row['role'] != 'at':
            continue
        frame = seconds(row.get('time',''))*fps
        slot = bisect.bisect_right(points, frame)-1
        if slot >= count or slot in reserved:
            raise ValueError('指定时间超过歌曲范围或重复占用同一段：'+str(row.get('path',row.get('time'))))
        reserved[slot] = idx
    for role, order in [('intro',range(count)), ('outro',reversed(range(count)))]:
        free = (n for n in order if n not in reserved)
        ids = [i for i,r in enumerate(rows) if r['role']==role]
        for idx in ids if role=='intro' else reversed(ids):
            slot = next(free, None)
            if slot is None:
                raise ValueError('指定用途的素材多于可用段落')
            reserved[slot] = idx
    return reserved



def validate(plan):
    if not isinstance(plan,dict) or not isinstance(plan.get('assets'),list):
        raise ValueError('请提供包含 assets 的素材方案')
    for row in plan['assets']:
        if not isinstance(row,dict) or row.get('role') not in ROLES:
            raise ValueError('未知的素材用途')
        path=Path(row.get('path',''))
        if path.suffix.lower() not in IMAGES | VIDEOS or not path.is_file():
            raise ValueError('素材无法打开：'+str(path))


def previews(plan, directory):
    """Sample four video frames per source, retaining the original plan row number."""
    import subprocess
    import io
    import engine
    from PIL import Image, ImageDraw
    directory = Path(directory).resolve()
    directory.mkdir(parents=True,exist_ok=False)
    (directory/'.mad-cache').touch()
    pages=[]
    for index,item in enumerate(plan['assets']):
        row=index%8
        if row==0:
            board=Image.new('RGB',(1040,8*146),(18,26,42))
            draw=ImageDraw.Draw(board)
        top=row*146
        draw.text((5,top+60),f'#{index+1}')
        path=item['path']
        times=[0.]
        if item['kind']=='video':
            probe=subprocess.run([engine.FF,'-hide_banner','-i',path],capture_output=True,creationflags=engine.FLAGS)
            match=re.search(r'Duration: (\d+:\d+:\d+\.\d+)',probe.stderr.decode(errors='replace'))
            if match:
                times=[seconds(match[1])*pos for pos in (.1,.35,.65,.9)]
        for column,time in enumerate(times):
            try:
                raw=engine.media(['-ss',time,'-i',path,'-an','-frames:v',1,
                    '-vf','scale=240:128:force_original_aspect_ratio=decrease',
                    '-f','image2pipe','-vcodec','png','-'])
                left=50+column*247
                with Image.open(io.BytesIO(raw)) as frame:
                    board.paste(frame,(left,top))
                draw.text((left,top+128),f'{time:.2f}s')
            except (OSError,subprocess.CalledProcessError):
                draw.text((50+column*247,top+40),'decode failed')
        if row==7 or index==len(plan['assets'])-1:
            page=directory/f'board_{len(pages)+1:03}.jpg'
            board.crop((0,0,board.width,top+146)).save(page,quality=91)
            pages.append(str(page))
    return pages
