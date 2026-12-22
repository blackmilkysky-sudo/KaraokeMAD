from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
import engine as e
import assets
import shot_vision as vision
import json, argparse, datetime, bisect
import re
import shutil
import subprocess
import math
from tempfile import TemporaryDirectory

from atomic_files import publish_new_files

WRITING_PROJECT = '正在写入工程及交换文件…'


def _probe_seconds(path):
    # FFmpeg -i without an output only reads metadata and exits nonzero.
    info = subprocess.run([e.FF, '-nostdin', '-hide_banner', '-i', str(path)],
                          stderr=subprocess.PIPE, timeout=8, creationflags=e.FLAGS)
    header = info.stderr.decode(errors='replace')
    duration = re.search(r'Duration: (\d+):(\d+):(\d+(?:\.\d+)?)', header)
    if not duration:
        raise ValueError('无法读取时长')
    h, m, s = duration.groups()
    return int(h)*3600 + int(m)*60 + float(s)


def estimate_job(config, cancelled=None):
    """Read-only estimate of preparation cost, excluding project export and final rendering."""
    folder = Path(config['output']).resolve()
    for parent in (folder, *folder.parents):
        if parent.is_dir():
            free = shutil.disk_usage(parent).free
            break
    else:
        raise ValueError('工作目录所在磁盘不可用')
    media = folder/'media'
    options = config.get('vision') or {}
    vision = bool(options.get('enabled') or options.get('references'))
    motion = motion_pacing(config)
    # Local planning ranges, based on the 4K episode benchmark. Deliberately
    # count visual inference cold without loading large feature caches here.
    rows = assets.selected(config)
    cached = scans = frames = total_bytes = 0
    low = high = 0.
    unknown = []
    seen = set()
    for row in rows + [{'path':config['audio'], 'kind':'audio'}]:
        e.check_cancel(cancelled)
        path = Path(row['path'])
        audio = row['kind'] == 'audio'
        still = row['kind'] == 'image'
        try:
            proxy = e.proxy_path(path, media, audio)
            if proxy in seen:
                continue
            seen.add(proxy)
            exists = proxy.is_file() and proxy.stat().st_size > 0
            if audio and exists:
                continue
            if exists:
                cached += 1
            scan_file = proxy.with_suffix('.json')
            if exists and scan_file.is_file():
                data = json.loads(e.read(scan_file))
                if not isinstance(data, list):
                    raise ValueError('镜头缓存异常')
                scans += 1
                shots = len(data)
            else:
                seconds = 4 if still else _probe_seconds(proxy if exists else path)
                if audio:
                    total_bytes += seconds*48000*2*3
                    low += seconds*.005
                    high += seconds*.04
                    continue
                if not exists:
                    total_bytes += seconds*1_500_000
                    low += seconds*.05
                    high += seconds*.45
                low += seconds*.02
                high += seconds*.10
                shots = 1 if still else max(1, round(seconds/3.5))
                total_bytes += shots*6000
            count = shots * (1 if still else 3 if options.get('multi_frame') or motion else 1)
            if vision or (motion and not still):
                frames += count
                low += count * (.05 if vision else .01)
                high += count * (.35 if vision else .10)
                total_bytes += count * (18000 if vision else 3000)
        except (ValueError, OSError, subprocess.TimeoutExpired):
            unknown.append(path.name)
    return dict(cached=cached, scans=scans, frames=frames, low=low, high=high,
                bytes=math.ceil(total_bytes), free=free, unknown=unknown)


def estimate_message(cost):
    def duration(value):
        return f'{math.ceil(value)} 秒' if value < 60 else f'{value/60:.1f} 分钟'
    def size(value):
        return f'{value/2**30:.2f} GiB' if value >= 2**30 else f'{math.ceil(value/2**20)} MiB'
    msg = (f"素材准备约 {duration(cost['low'])}～{duration(cost['high'])}，预计新增 {size(cost['bytes'])}，"
           f"可用 {size(cost['free'])}。可复用 {cost['cached']} 份代理、{cost['scans']} 份扫描。"
           f"视觉采样约 {cost['frames']} 帧，按未缓存估算。")
    if cost['unknown']:
        msg += f" 未计入 {len(cost['unknown'])} 份无法读取的素材，如 {cost['unknown'][0]}。"
    if cost['bytes'] > cost['free']:
        msg += ' 预计空间不足，请更换工作目录。'
    return msg

def plan_pushes(cuts, library, rows, flux, beat):
    """Reserve gentle moves for sustained, low-motion shots near musical accents."""
    candidates = []
    mean = max(float(flux.mean()), 1e-6)
    for i, cut in enumerate(cuts):
        shot = library[cut['shot']]
        if rows[cut['source']]['kind'] == 'image':
            cut['effect'] = 'push'
            continue
        duration = cut['length'] / e.FPS
        motion = shot['motion']
        info = shot.get('vision', {})
        if duration < 1.45 or motion > 2.5 or info.get('text') or info.get('blank'):
            continue
        t = cut['start'] / e.FPS
        start, end = int(t * 100), int((t + duration) * 100)
        window = flux[start:end]
        if not len(window):
            continue
        prior = flux[max(0, start - round(400 * beat)):start]
        baseline = float(prior.mean()) if len(prior) else mean
        rise = (float(window.mean()) - baseline) / mean
        motif = bool(set(cut.get('wanted', ())).intersection(info.get('tags', ())))
        score = (duration - 1.45) + min(1., max(0., rise)) + .65 * motif + .35 * bool(info.get('target')) - .35 * motion
        if score >= .6:
            reason = '歌词意象' if motif else '音乐增强' if rise > .35 else '舒缓长镜'
            candidates.append((score, i, reason))
    occupied = [c['start'] for c in cuts if c['effect'] == 'push']
    spacing = max(5., 16 * beat) * e.FPS
    for _, i, reason in sorted(candidates, reverse=True):
        cut = cuts[i]
        if any(abs(cut['start'] - start) < spacing for start in occupied):
            continue
        occupied.append(cut['start'])
        cut['effect'] = 'push'
        cut['note'] += ' · 推镜（' + reason + '）'


def framing(info):
    """Face height is a proxy for framing. Avoid classifying shots with no detection."""
    if '特写' in info.get('tags', ()):
        return '特写'
    if info.get('faces', 0) > 1:
        return '多人'
    height = info.get('face_height', 0)
    if height:
        return '中景' if height >= .19 else '远景'
    return '人物' if info.get('faces') else ''


def continuity_cost(info, recent, new_section=False, use_motion=True):
    if not recent:
        return 0.
    size = framing(info)
    previous = recent[-1]
    cost = 0.
    if size and size == framing(previous):
        cost += .2
        if len(recent) > 1 and size == framing(recent[-2]):
            cost += 2.4 if size == '特写' else .7
    if not new_section and use_motion:
        from shot_samples import motion_vote
        current,ca=motion_vote(info)
        before,cb=motion_vote(previous)
        if current and before:
            confidence=min(ca,cb)
            cost += (-.9 if current==before else 1.45)*confidence
    return cost


def section_pacing(config):
    # Don't renumber the slots in legacy plans with shot locks or manual cues.
    indexed = config.get('shots') or (config.get('vision') or {}).get('cues')
    return bool(config.get('section_pacing', not indexed))


def motion_pacing(config):
    # Old plans used the semantic multi-frame results implicitly; a new
    # explicit checkbox can turn the preference off without disabling vision.
    return bool(config.get('motion_continuity',(config.get('vision') or {}).get('multi_frame')))


def plan_cues(lines, points, overrides):
    timed = vision.timed_cues(lines, points, e.FPS)
    for i, frame in enumerate(points[:-1]):
        custom = overrides.get(str(i+1))
        if custom is not None:
            if not isinstance(custom, list) or not all(isinstance(t, str) for t in custom):
                raise ValueError('vision.cues 中的每段意象应为标签列表')
            timed[i] = [dict(tag=t, seconds=frame/e.FPS, word='', precision='manual') for t in custom]
    return timed


def reserve_motifs(timed, points, library, eligible, reserved, locks, strict):
    """Keep a clean, long-enough take for each upcoming lyric, scarcest first."""
    holds = {}
    for i in range(len(points)-1):
        key = locks.get(str(i+1))
        if key:
            holds[key] = i
    requests = []
    for i, events in timed.items():
        if not events or i in reserved or locks.get(str(i+1)):
            continue
        tags = {event['tag'] for event in events}
        matches = []
        for key, shot in library.items():
            if key not in eligible or key in holds or shot['end']-shot['start'] < points[i+1]-points[i]:
                continue
            info = shot.get('vision', {})
            if strict and not info.get('target'):
                continue
            hits = tags.intersection(info.get('tags', ()))
            if hits:
                matches.append((-len(hits), vision.priority(info, tags, ()), shot['end']-shot['start'], key))
        requests.append((len(matches), i, matches))
    for _, i, matches in sorted(requests):
        for *_, key in sorted(matches):
            if key not in holds:
                holds[key] = i
                break
    return holds


def motion_fit(level, motion, section):
    """Match movement to both the phrase and the local accent, including without vision."""
    target = min(level*2, 6)
    if section:
        base = {'calm': .5, 'steady': 2., 'drive': 4.5}[section['kind']]
        target = .55 * base + .45 * target
    return abs(min(motion, 6)-target) * (.26 if section else .12)


def hold_silent_ending(cuts, sources, library, out, quiet, protected, cancelled=None):
    """Bake one continuous last shot so all export targets hold the same frame."""
    if quiet is None or not cuts:
        return
    stop = round(quiet * e.FPS)
    index = bisect.bisect_left([c['start'] for c in cuts], stop) - 1
    if index < 0 or index == len(cuts) - 1 or any(i >= index for i in protected):
        return
    last = cuts[index]
    length = cuts[-1]['start'] + cuts[-1]['length'] - last['start']
    moving = stop - last['start']
    src = sources[last['source']]['path']
    dst = out / 'ending.mp4'
    # All prepared video uses the project frame rate. Seek just before
    # the requested frame to avoid rounding a fractional timestamp up.
    seek = max(0, last['frame'] - 0.1) / e.FPS
    filters = (f'trim=end_frame={moving},setpts=PTS-STARTPTS,'
               f'tpad=stop_mode=clone:stop={length-moving}')
    shot = dict(start=0, end=length, motion=0)
    with TemporaryDirectory(prefix='.ending-', dir=out) as pending:
        stage = Path(pending)
        preview = stage / 'ending_1.jpg'
        data = stage / 'ending.json'
        video = stage / dst.name
        e._transcode(['-ss', f'{seek:.9f}', '-i', src, '-an', '-vf', filters,
                      '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '12',
                      '-pix_fmt', 'yuv420p', video], cancelled)
        e._transcode(['-i', video, '-vf', 'scale=128:72', '-frames:v', 1,
                      preview], cancelled)
        e.save(data, [shot])
        e.check_cancel(cancelled)
        publish_new_files(stage, out, (video.name, preview.name, data.name))
    source = len(sources)
    key = f'{source+1}-1'
    sources.append(dict(path=dst.as_posix(), original=str(dst)))
    library[key] = dict(shot, source=source, held_from=last['shot'])
    cuts[index:] = [dict(last, source=source, shot=key, length=length, frame=0,
                         effect='cut', note=f'静音片尾 · {quiet:.2f} 秒起定格')]


def build(config, status=print, cancelled=None):
    e.check_cancel(cancelled)
    folder=Path(config['output']).resolve()
    media=folder/'media'
    media.mkdir(parents=True,exist_ok=True)
    (media/'.mad-cache').touch()
    rows=assets.selected(config)
    assets.validate(dict(assets=rows))
    audio=e.prepare(config['audio'],media,True,cancelled)
    seconds,beat,phase,flux,quiet=e.timing(audio, detect_tail=True)
    lines=[x for x in e.lyric_lines(config.get('lyrics')) if x[0]<seconds]
    marks=[[start,text] for start,text,_ in lines]
    adaptive = section_pacing(config)
    sections = e.music_sections(seconds, beat, phase, flux) if adaptive else []
    points = e.boundaries(seconds, beat, phase, flux, marks, sections)
    section_starts = [section['frame'] for section in sections]
    if sections:
        status(f'按音乐疏密划分 {len(sections)} 个乐段')
    library={}
    sources=[]
    selected, rows, skipped = rows, [], []
    options=config.get('vision') or {}
    locks=config.get('shots',{})
    locked_keys=set(locks.values())
    trimmed=0
    indexed = any(config.get(key) for key in ('shots', 'allow', 'exclude')) or options.get('shots')
    for pos,row in enumerate(selected, 1):
        name=row['path']
        status(f'素材 {pos}/{len(selected)} · {Path(name).name}')
        try:
            video=e.prepare(name,media,False,cancelled)
            all_shots=e.scan(video,cancelled)
        except e.InvalidMedia as exc:
            e.check_cancel(cancelled)
            if indexed:
                raise ValueError(f'{Path(name).name} 无法读取，跳过会导致镜头编号错位，请修复素材或清除编号约束') from exc
            skipped.append(dict(path=str(name), reason=str(exc)))
            status(f'已跳过 {Path(name).name} · {exc}')
            continue
        index = len(rows)
        rows.append(row)
        sources.append(dict(path=video.as_posix(),original=str(name)))
        status(f'素材 {pos}/{len(selected)} · 已扫描 {len(all_shots)} 个候选镜头')
        for k,shot in enumerate(all_shots,1):
            key=f'{index+1}-{k}'
            if key in config.get('exclude',[]):
                continue
            if config.get('allow') and key not in config['allow']:
                continue
            skip=config.get('skip',[0,0])
            if row['kind']=='video' and (shot['start'] < skip[0]*e.FPS or shot['end']>all_shots[-1]['end']-skip[1]*e.FPS):
                continue
            item = dict(shot, source=index)
            if 'clean_span' in item:
                trimmed += 1
                if key not in locked_keys:
                    span = item.pop('clean_span')
                    if span is None:
                        continue
                    item['start'], item['end'] = span
            library[key]=item
    if trimmed:
        status(f'检测到 {trimmed} 个含黑场的镜头，自动选段避开黑场，锁定镜头保留原范围')
    if not library:
        if skipped:
            raise ValueError(f'没有可用镜头，跳过 {len(skipped)} 份损坏素材，包括 {Path(skipped[0]["path"]).name}')
        if trimmed:
            raise ValueError('避开黑场后没有可用镜头，请增加视频或图片素材')
        raise ValueError('未找到至少 27 帧的可用镜头')
    reserved=assets.assignments(rows,points,e.FPS)
    if options.get('shots') and options.get('bound_sources') and options['bound_sources']!=[r['path'] for r in rows]:
        raise ValueError('素材顺序已改变，人工标注的镜头编号可能错位，请恢复原顺序或移除旧标注')
    e.check_cancel(cancelled)
    vision_report=vision.annotate(sources,library,config,media,status,cancelled)
    match_motion=motion_pacing(config)
    if match_motion:
        from shot_samples import annotate_motion_only
        annotate_motion_only(sources,library,media,status,cancelled)
    for shot in library.values():
        info = shot.get('vision')
        if info:
            info['framing'] = framing(info)
    from shot_samples import CompositionIndex,motion_vote
    compositions=CompositionIndex(library)
    timed=plan_cues(lines, points, options.get('cues', {}))
    cue_events=[]
    # Spread a limited supply of character shots over the whole song.
    shortest=min(b-a for a,b in zip(points,points[1:]))
    eligible={k for k,s in library.items() if rows[s['source']]['role'] not in ('intro','outro','at')
              and 'clean_span' not in s
              and not any(s.get('vision',{}).get(k) for k in ('skip','blank','text'))
              and s['end']-s['start']>=shortest}
    # Reserve only one slot per similar layout, preferring the most flexible length.
    target_index=CompositionIndex(library)
    budget=0
    for k in sorted(library,key=lambda k:library[k]['start']-library[k]['end']):
        candidate=library[k]
        if (candidate.get('vision',{}).get('target') and k not in target_index.previous
                and k in eligible):
            target_index.remember(k)
            budget+=1
    target_count=0
    used={}
    recent=[]
    cuts=[]
    previous=-1
    starts=[t for t,_ in marks]
    holds=reserve_motifs(timed, points, library, eligible, reserved, locks, options.get('strict'))
    mean_flux=max(float(flux.mean()),1e-6)
    for i,(a,b) in enumerate(zip(points,points[1:])):
        e.check_cancel(cancelled)
        n=b-a
        target=(a/points[-1])*len(library)
        level=float(flux[int(a/e.FPS*100):int(b/e.FPS*100)].mean())/mean_flux
        section = sections[bisect.bisect_right(section_starts, a)-1] if sections else None
        assigned=reserved.get(i)
        lyric=bisect.bisect_right(starts,a/e.FPS+.04)-1
        line=marks[lyric][1] if lyric>=0 else ''
        signals=timed.get(i,[])
        custom=options.get('cues',{}).get(str(i+1))
        wanted=list(dict.fromkeys(s['tag'] for s in signals))
        cue_events.extend(signals)
        lock=locks.get(str(i+1))
        last_shots=[library[c['shot']] for c in cuts[-3:]]
        recent_info = [s.get('vision', {}) for s in last_shots]
        new_section = bool(section and a == section['frame'])
        last_target=bool(last_shots and last_shots[-1].get('vision',{}).get('target'))
        has_refs=bool(options.get('references'))
        ahead=target_count>=min(budget,round(b*budget/points[-1]+.4))
        scarce=budget<len(points)-1
        def score(pair):
            rank,key=pair
            shot=library[key]
            role=rows[shot['source']]['role']
            bias={'main':-0.35,'insert':-1 if i%5==3 else 1.2}.get(role,0)
            info=shot.get('vision',{})
            close=any(s['source']==shot['source'] and abs(s['start']-shot['start'])<e.FPS*12 for s in last_shots)
            if new_section and section['kind'] == 'drive' and info.get('target'):
                bias -= .65
            if close and any(k in info for k in ('hash','target','tags','manual')):
                bias+=.72
            bias += continuity_cost(info, recent_info, new_section, match_motion)
            if info.get('target') and scarce and ahead and not options.get('strict') and not set(wanted).intersection(info.get('tags',[])):
                bias+=4.1
            if info.get('target') and scarce:
                bias+=min(.35,(shot['end']-shot['start']-n)/250)
            if has_refs and last_shots and not last_target and info.get('target'):
                bias-=.7
            if has_refs and i==len(points)-2 and info.get('target'):
                bias-=1.25
            return (used.get(key,0)*10 + abs(rank-target)/len(library)
                    +vision.priority(shot.get('vision'),wanted,recent)
                    +motion_fit(level, shot['motion'], section) + bias)
        choices=[]
        for rank,key in enumerate(library):
            candidate=library[key]
            source=candidate['source']
            info=candidate.get('vision',{})
            if info.get('skip'):
                continue
            if options.get('strict') and not info.get('target') and assigned is None and not lock:
                continue
            if assigned is not None and source!=assigned:
                continue
            if assigned is None and rows[source]['role'] in ('intro','outro','at'):
                continue
            span = (candidate['start'], candidate['end'])
            if not lock:
                span = candidate.get('clean_span', span)
            if span and span[1]-span[0]>=n:
                choices.append((rank,key))
        key=lock
        if key and not any(k==key for _,k in choices):
            raise ValueError(f'第 {i+1} 段锁定镜头不符合用途或长度要求')
        if not key:
            if not choices:
                if options.get('strict'):
                    raise ValueError(f'第 {i+1} 段没有足够长的主角镜头，请添加不同角度的参考图或改为优先模式')
                raise ValueError(f'第 {i+1} 段缺少可用镜头，请保留自动或主素材，检查片头片尾设置')
            if assigned is None:
                clean=[pair for pair in choices if not any(library[pair[1]].get('vision',{}).get(k) for k in ('text','blank'))]
                choices=clean or choices
            alternatives=[pair for pair in choices if pair[1]!=previous]
            if options.get('strict') and not alternatives and assigned is None and previous in (k for _,k in choices):
                raise ValueError(f'第 {i+1} 段只有上一镜可用，严格模式下请补充其他主角镜头或改为优先模式')
            choices=alternatives or choices
            choices=[p for p in choices if p[1]!=locks.get(str(i+2))] or choices
            if assigned is None:
                fresh=[p for p in choices if p[1] not in used and p[1] not in compositions.previous]
                choices=fresh or choices
                free=[p for p in choices if holds.get(p[1], -1)<=i]
                if wanted:
                    def hits(pair):
                        tags=library[pair[1]].get('vision',{}).get('tags',())
                        return len(set(wanted).intersection(tags))
                    best=max(map(hits, choices))
                    if best:
                        choices=[p for p in choices if hits(p)==best]
                        free=[p for p in free if hits(p)==best]
                choices=free or choices
            key=min(choices,key=score)[1]
        shot=library[key]
        if not lock and 'clean_span' in shot:
            left, right = shot['clean_span']
            shot = dict(shot, start=left, end=right)
        if shot['end']-shot['start']<n:
            raise ValueError(f'镜头 {key} 无法容纳第 {i+1} 段')
        info=shot.get('vision',{})
        recent=(recent+[info.get('hash')])[-5:]
        reasons=[]
        if str(i+1) in locks:
            reasons.append('已锁定')
        if assigned is not None:
            reasons.append('指定用途')
        if info.get('target'):
            if assigned is None:
                target_count+=1
            reasons.append(info.get('character') or '主角')
        hits=[t for t in wanted if t in info.get('tags',[])]
        if not reasons and not hits:
            reasons.append('节拍与镜头运动')
        if hits:
            reasons.append(('指定意象 ' if custom is not None else '歌词匹配 ')+'、'.join(hits))
        if match_motion and recent_info and not new_section:
            before,_=motion_vote(recent_info[-1])
            direction,_=motion_vote(info)
            if direction and direction==before:
                reasons.append('画面同向运动（'+('向右' if direction>0 else '向左')+'）')
        if new_section:
            reasons.append({'drive': '密集段起点', 'calm': '舒缓段起点', 'steady': '平稳段起点'}[section['kind']])
        source_frame=(shot['start']+shot['end']-n)//2
        if hits and info.get('sample_frames') and not lock and assigned is None:
            # Place the sampled motif at the lyric onset while keeping both cuts in bounds.
            onset=next(s['seconds'] for s in signals if s['tag'] in hits)
            offset=max(0,min(n-1,int(onset*e.FPS)-a))
            source_frame=max(shot['start'],min(shot['end']-n,(shot['start']+shot['end'])//2-offset))
        cuts.append(dict(id=i+1,shot=key,start=a,length=n,source=shot['source'],
                         frame=source_frame,
                         lyric=line,note=' · '.join(reasons),wanted=wanted,
                         effect='cut'))
        compositions.remember(key)
        previous=key
        used[key]=used.get(key,0)+1
    if config.get("effects", True):
        plan_pushes(cuts, library, rows, flux, beat)
    e.check_cancel(cancelled)
    out=folder/datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    out.mkdir()
    try:
        if quiet is not None and not any(t >= quiet for _, _, times in lines for t in times):
            status('正在检查静音片尾…')
            protected = set(reserved)
            protected.update(i for i, c in enumerate(cuts)
                             if str(c['id']) in locks or str(c['id']) in options.get('cues', {}))
            hold_silent_ending(cuts, sources, library, out, quiet, protected, cancelled)
    except (OSError, ValueError) as exc:
        try:
            # Only remove our own empty output directory; shared proxies are reusable.
            out.rmdir()
        except OSError as cleanup:
            exc.add_note(f'保留未能清理的初剪目录 {out.name}：{cleanup}')
        raise
    status(WRITING_PROJECT)
    e.save(out/'library.json',dict(sources=sources,shots=library))
    e.save(out/'job.json',dict(config,active_assets=rows,section_pacing=adaptive,motion_continuity=match_motion))
    plan=dict(audio=audio.as_posix(),duration=seconds,bpm=round(60/beat,2),sources=sources,marks=marks,cuts=cuts)
    e.save(out/'timeline.json',plan)
    export(out/'timeline.json')
    import project_ir as ir
    import interchange
    ir_proj = ir.from_legacy_timeline(plan, base_dir=out)
    ir_proj['name'] = Path(config['audio']).stem + ' MAD'
    ir_proj['metadata']['library_json'] = str((out / 'library.json').resolve())
    ir_proj['metadata']['lyrics_file'] = str(config.get('lyrics') or '')
    ir_proj['metadata']['instructions'] = config.get('instructions','')
    ir_proj['metadata']['assets'] = rows
    if skipped:
        ir_proj['metadata']['skipped_assets'] = skipped
    ir_proj['metadata']['vision'] = options
    if vision_report:
        ir_proj['metadata']['vision_runtime'] = vision_report
    if any(s.get('vision') for s in library.values()):
        ir_proj['metadata']['lyric_events']=cue_events
    ir_proj['metadata']['cut_settings']={k:config[k] for k in ('skip','shots','exclude','allow','effects') if k in config}
    ir_proj['metadata']['cut_settings']['section_pacing'] = bool(adaptive)
    ir_proj['metadata']['cut_settings']['motion_continuity'] = match_motion
    ir_proj['metadata']['music_sections'] = sections
    for clip,cut in zip(ir_proj['tracks']['video'][0]['clips'],cuts):
        clip['note']=cut['note']
    sess = ir.TimelineSession(ir_proj, path=out / 'mad_project.json')
    sess.save(out / 'mad_project.json')
    import quality
    e.save(out/'quality.json',quality.inspect(sess.project,library))
    interchange.export_targets(sess.project, out, ('pr_xml', 'fcpxml', 'au_sesx', 'edl'))
    return out

def export(file):
    file=Path(file).resolve()
    plan=json.loads(e.read(file))
    folder=file.parent
    cursor=0
    previous=''
    sheets={}
    for j,c in enumerate(plan['cuts']):
        if c['start']!=cursor or c['length']<=0 or c['frame']<0:
            raise ValueError('时间线异常 '+str(j+1))
        cursor+=c['length']
        src=Path(plan['sources'][c['source']]['path'])
        if src not in sheets:
            sheets[src]=json.loads(e.read(src.with_suffix('.json')))
        num,k=map(int,c['shot'].split('-'))
        if num!=c['source']+1 or k<1:
            raise ValueError(c['shot'])
        shot=sheets[src][k-1]
        if c['frame']<shot['start'] or c['frame']+c['length']>shot['end']:
            raise ValueError('镜头越界 '+str(j+1))
        previous=c['shot']
        if j%60==0:
            board=e.Image.new('RGB',(1280,6*90))
        x,y=j%10*128,j%60//10*90
        with e.Image.open(src.with_name(f'{src.stem}_{(k-1)//80+1}.jpg')) as page:
            u,v=(k-1)%10*128,(k-1)%80//10*88
            board.paste(page.crop((u,v,u+128,v+72)),(x,y))
        e.ImageDraw.Draw(board).text((x,y+72),f'{j+1} {c["start"]/e.FPS:.2f}s {c["shot"]}')
        if j%60==59 or j==len(plan['cuts'])-1:
            board.save(folder/f'preview_{j//60+1}.jpg',quality=90)
    if cursor!=round(plan['duration']*e.FPS):
        raise ValueError('总时长异常')
    for target in ('AE','PR'):
        body=e.read(e.ROOT/(target+'.jsx'))
        (folder/(target+'.jsx')).write_text('(function(){\nvar plan='+json.dumps(plan)+';\n'+body+'\n})();',encoding='utf-8-sig')
    (folder/'PR_via_AE.jsx').write_text(e.read(e.ROOT/'bridge.jsx'),encoding='utf-8-sig')

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('job',type=Path)
    args=parser.parse_args()
    if args.job.name=='timeline.json':
        export(args.job)
    else:
        print(build(json.loads(e.read(args.job))))

