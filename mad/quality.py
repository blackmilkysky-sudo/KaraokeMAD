"""Non-destructive MAD timeline audit with optional frame-by-frame source checks."""
from pathlib import Path
import math
import subprocess

import numpy as np
import engine
from project_ir import fps_of
from shot_vision import similar, has_text, models
from vision_backend import Detector
from PIL import Image


def edge_flags(images):
    """Find a cut within five frames of either end, or an abrupt corner overlay."""
    if len(images)<3:
        return []
    frames=np.asarray(images,dtype=np.float32)
    changes=np.abs(np.diff(frames,axis=0))
    diff=changes.mean(axis=(1,2,3))
    typical=float(np.median(diff))
    flags=[]
    for i,d in enumerate(diff):
        if min(i+1,len(diff)-i)>5:
            continue
        if d>max(20,4*typical+6):
            flags.append(('edge_cut',i+1,'镜头首尾疑似夹入其他画面'))
            continue
        if d<17:
            patch=changes[i]
            h,w=patch.shape[:2]
            corners=[patch[y:y+h//4,x:x+w//4] for x in (0,w-w//4) for y in (0,h-h//4)]
            if max(c.mean() for c in corners)>max(15,d*6+4):
                flags.append(('corner',i+1,'角落局部突变，检查台标或角标'))
    means=frames.mean(axis=(1,2,3))
    if means.max()<7 or means.min()>248:
        flags.append(('blank',0,'整段接近纯黑或纯白，请核实用途'))
    for i in [0,len(frames)-1]:
        if (means[i]<6 or means[i]>249) and abs(means[i]-np.median(means))>30:
            flags.append(('blank',i,'边缘出现异常黑帧或白帧'))
    return flags


def source_check(path, start, count, rate, previews=None, detector=None):
    # Decode a short clip once. For long takes only inspect each end.
    windows=[(0,count)] if count<=rate*6 else [(0,14),(count-14,14)]
    flags=[]
    if detector is None:
        detector=Detector('text_detect.onnx')
    for offset,n in windows:
        raw=subprocess.run([engine.FF,'-nostdin','-v','error','-ss',str((start+offset)/rate),
                            '-i',str(path),'-map','0:v:0','-an','-frames:v',str(n),'-vf','scale=160:90',
                            '-fps_mode','passthrough','-pix_fmt','rgb24','-f','rawvideo','-'],
                           creationflags=engine.FLAGS,capture_output=True,timeout=30,check=True).stdout
        frames=np.frombuffer(raw,np.uint8).reshape(-1,90,160,3)
        if len(frames)<n:
            flags.append(('short',offset+len(frames),'素材帧数不足，检查出点与变速'))
        if len(frames) and models.ready('text_detect.onnx'):
            for j in sorted({0,len(frames)//2,len(frames)-1}):
                if has_text(Image.fromarray(frames[j]),detector):
                    flags.append(('overlay',j+offset,'源帧疑似有文字，请检查字幕或标志'))
                    break
        for kind,index,description in edge_flags(frames):
            pos=index+offset
            if min(pos,count-pos)<=5:
                flags.append((kind,pos,description))
        if previews is not None:
            for _,pos,_ in flags:
                if offset<=pos<offset+len(frames):
                    previews[(str(path),start+pos)]=Image.fromarray(frames[pos-offset].copy())
    return flags


def preview_for(project,issue,previews):
    if issue.get('source_frame') is None:
        return None
    for track in project['tracks']['video']:
        for clip in track['clips']:
            if clip['id']==issue['clip']:
                path=project['media']['videos'][clip['source']]['path']
                return previews.get((str(path),issue['source_frame']))


def issue_sheet(project,report,previews,path):
    from PIL import ImageDraw
    rows=[(i,preview_for(project,i,previews)) for i in report['issues'] if i['source_frame'] is not None]
    rows=[row for row in rows if row[1] is not None]
    if not rows:
        return 0
    cols=min(4,len(rows))
    if len(rows)>240:
        raise ValueError('疑点超过 240 帧，请用工作站逐条检查')
    sheet=Image.new('RGB',(cols*320,((len(rows)+cols-1)//cols)*206),'#eff6ff')
    draw=ImageDraw.Draw(sheet)
    for n,(item,image) in enumerate(rows):
        x,y=n%cols*320,n//cols*206
        sheet.paste(image.resize((320,180)),(x,y))
        draw.text((x+7,y+184),f"{item['seconds']:.3f}s    {item['shot']}    {item['code']}",fill='#173978',font_size=15)
    with Path(path).open('xb') as stream:
        sheet.save(stream,'PNG')
    return len(rows)


def cue_sheet(project,report,path,progress=lambda *_:None,cancelled=lambda:False):
    """Decode the frame visible at each cue onset, independent of the shot poster."""
    from PIL import ImageDraw,ImageFont
    events=report['lyric_cues']
    if not events:
        return 0
    if len(events)>120:
        raise ValueError('关键词超过 120 个，请按段复核')
    clips={c['id']:c for track in project['tracks']['video'] for c in track['clips']}
    cols=min(3,len(events))
    board=Image.new('RGB',(cols*344,((len(events)+cols-1)//cols)*230),'#eff6ff')
    draw=ImageDraw.Draw(board)
    try:
        font=ImageFont.truetype('msyh.ttc',16)
    except OSError:
        font=ImageFont.load_default()
    for idx,event in enumerate(events):
        if cancelled():
            raise InterruptedError('已停止提取歌词画面')
        progress(idx,len(events))
        clip=clips[event['clip']]
        source=project['media']['videos'][clip['source']]
        rate=float(source.get('fps') or fps_of(project))
        elapsed=(event['frame']-clip['start'])/fps_of(project)
        pos=clip['frame']+math.floor(elapsed*rate*clip.get('speed',1)+1e-7)
        data=engine.media(['-ss',pos/rate,'-i',source['path'],'-map','0:v:0','-frames:v',1,
                           '-vf','scale=336:189','-f','rawvideo','-pix_fmt','rgb24','-'])
        image=Image.frombytes('RGB',(336,189),data)
        x,y=idx%cols*344+4,idx//cols*230+4
        board.paste(image,(x,y))
        word=event['word'] or '指定'
        label=f"{event['seconds']:.2f}s   {word} → {event['tag']}   {event['shot']}"
        draw.text((x+4,y+195),label,font=font,fill='#174697' if event['matched'] else '#a5440b')
    if cancelled():
        raise InterruptedError('已停止提取歌词画面')
    with Path(path).open('xb') as stream:
        board.save(stream,'PNG')
    return len(events)


def exclusion_plan(project,library,keys):
    import shot_vision
    plan=shot_vision.review_plan(project)
    locked=set(plan.get('shots',{}).values())
    locked.update(c.get('shot') for tr in project['tracks']['video'] for c in tr['clips'] if c.get('locked') or tr.get('locked'))
    if not keys:
        raise ValueError('请先选择要避开的镜头')
    for key in keys:
        if key not in library:
            raise ValueError('所选片段缺少镜头编号')
        if library[key].get('held_from'):
            raise ValueError(f"镜头 {key} 是定格片尾，请在原素材中复核镜头 {library[key]['held_from']}")
        if key in locked or plan['assets'][library[key]['source']]['role'] in ('intro','outro','at'):
            raise ValueError(f'镜头 {key} 已锁定或指定用途，请先调整原方案')
    plan['vision']=shot_vision.merge_reviews(plan['vision'],library,{key:{'skip':True} for key in keys})
    return plan


def inspect(project,library,deep=False,progress=lambda *_:None,cancelled=lambda:False,previews=None,vision_backend=None):
    fps=fps_of(project)
    media=project['media']['videos']
    issues=[]
    details=[]
    targets=0
    verified=0
    scanned=0
    checks={}
    options=project.get('metadata',{}).get('vision') or {}
    detector=Detector('text_detect.onnx',vision_backend or options.get('backend','auto')) if deep else None
    cues=[]
    events=project.get('metadata',{}).get('lyric_events',[])
    tracks=[tr for tr in project['tracks']['video'] if not tr.get('muted') and tr['clips']]
    total=sum(len(tr['clips']) for tr in tracks)
    def issue(code,msg,frame,level='warn',source_frame=None):
        issues.append(dict(code=code,level=level,clip=clip['id'],shot=clip.get('shot',''),
                           frame=frame,seconds=round(frame/fps,4),source_frame=source_frame,message=msg))
    from shot_samples import CompositionIndex,motion_vote
    movement=dict(comparable=0,same=0,opposite=0,unknown=0,section_breaks=0)
    section_starts={s['frame'] for s in project.get('metadata',{}).get('music_sections',[]) if 'frame' in s}
    for track in tracks:
        compositions=CompositionIndex(library)
        cursor=0
        recent=[]
        seen={}
        previous_motion=None
        for clip in sorted(track['clips'],key=lambda c:c['start']):
            if cancelled():
                raise InterruptedError('已停止检查')
            progress(len(details),total)
            a,n=clip['start'],clip['length']
            index=clip['source']
            key=clip.get('shot','')
            shot=library.get(key,{})
            info=shot.get('vision',{})
            direction,_=motion_vote(info)
            if previous_motion is not None:
                if a in section_starts or a!=cursor:
                    movement['section_breaks']+=1
                elif previous_motion and direction:
                    movement['comparable']+=1
                    movement['same' if previous_motion==direction else 'opposite']+=1
                else:
                    movement['unknown']+=1
            previous_motion=direction
            if a!=cursor:
                issue('gap' if a>cursor else 'overlap',f'时间线{"空隙" if a>cursor else "重叠"} {abs(a-cursor)} 帧',a,'error')
            cursor=a+n
            if n>3.5*fps:
                issue('long',f'同一镜头持续 {n/fps:.2f} 秒，考虑插入反应镜头',a)
            if n<.25*fps:
                issue('short_cut',f'片段只有 {n} 帧，检查是否误切',a)
            if max(clip.get('transition_in',0),clip.get('transition_out',0))>n/2:
                issue('transition','转场超过片段一半，检查边缘',a)
            if key and key in seen:
                issue('reuse',f'与 {seen[key]} 重复使用同一镜头',a)
            elif key in compositions.previous:
                other=compositions.previous[key]
                issue('composition',f'与 {seen[other]} 的镜头 {other} 构图接近，请确认是否有意呼应',a)
            elif any(similar(info.get('hash'),old) for old in recent):
                issue('similar','与前五段存在相似画面',a)
            compositions.remember(key)
            seen[key]=clip['id']
            recent=(recent+[info.get('hash')])[-5:]
            targets+=int(bool(info.get('target')))
            verified+=int('target' in info)
            if track is tracks[0]:
                for event in events:
                    pos=math.floor(event['seconds']*fps+1e-7)
                    if a<=pos<a+n:
                        hit=event['tag'] in info.get('tags',[])
                        cues.append(dict(event,shot=key,clip=clip['id'],frame=pos,matched=hit))
                        if not hit:
                            issue('lyric_cue','画面标签未匹配「'+event['tag']+'」，请确认是否符合歌词或指定意象',pos,'review')
            if info.get('target') is False and info.get('faces'):
                issue('character','有人物但与参考图相似度不足，请确认角色',a,'review')
            if info.get('blank'):
                issue('blank','镜头中部接近纯黑或纯白',a)
            if info.get('text') or '片头文字' in info.get('tags',[])[:1] or info.get('skip'):
                issue('title','疑似片头、文字或已标为跳过的镜头',a)
            details.append(dict(clip=clip['id'],shot=key,frame=a,seconds=round(a/fps,3),
                                lyric=clip.get('lyric',''),reason=clip.get('note',''),vision=info))
            if not 0<=index<len(media) or not Path(media[index]['path']).is_file():
                issue('missing','源文件不可用，请重连媒体',a,'error')
                continue
            src=media[index]
            rate=float(src.get('fps') or fps)
            speed=float(clip.get('speed',1))
            if speed<=0 or rate<=0 or n<=0:
                issue('timing','播放速度、帧率或片段长度无效',a,'error')
                continue
            start=clip['frame']
            count=math.ceil(n*rate*speed/fps-1e-7)
            if shot:
                margin=min(start-shot['start'],shot['end']-start-count)
                if shot.get('source')!=index or margin<0:
                    issue('bounds','选段超出镜头安全范围，检查入点、出点和速度',a,'error')
            if deep:
                token=(src['path'],start,count,rate)
                try:
                    if token not in checks:
                        checks[token]=source_check(*token,previews=previews,detector=detector)
                    scanned+=1
                    for code,pos,msg in checks[token]:
                        frame=a+min(n-1,round(pos*fps/(speed*rate)))
                        issue(code,msg,frame,'error' if code=='short' else 'warn',start+pos)
                except (ValueError,subprocess.SubprocessError,OSError) as exc:
                    issue('decode','源帧读取失败 '+str(exc)[:120],a,'error')
    if not details:
        raise ValueError('没有可检查的可见视频片段')
    return dict(clips=total,checked_sources=scanned,target_matches=targets,
                lyric_cues=cues,cue_matches=sum(c['matched'] for c in cues),
                compared=verified,errors=sum(i['level']=='error' for i in issues),
                issues=sorted(issues,key=lambda item:item['frame']),selection=details,
                motion_continuity=movement,
                text_detection=detector.report() if detector else None)

