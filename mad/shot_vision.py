"""Local anime shot retrieval. All similarity scores are cues for review, not identities."""
from pathlib import Path
from functools import cached_property, lru_cache
from hashlib import sha256
import json
import re
import tempfile
import time

import numpy as np
from PIL import Image, ImageOps

import vision_models as models
from vision_backend import Detector, cache_version, open_session

# Chinese search labels, CLIP vocabulary and lyric associations. Explicit plan labels take precedence.
SCENES = {
    '蝴蝶':('a glowing butterfly flying','蝶|羽ばた|はばた|翅膀|夢見鳥'),
    '海边':('ocean waves on a beach','海|浜辺|砂浜|波打|潮騒'),
    '星空':('stars in the night sky','星|夜空|銀河'),
    '夕阳':('orange sunset','夕|黄昏|日暮|落日'),
    '天空':('blue sky white clouds','青空|空を|空へ|雲|天空|云朵'),
    '树荫':('green trees in a sunny forest','木陰|木漏|木々|森林|树荫|樹|木阴'),
    '夜景':('dark forest at night','夜|暗闇|闇|黑暗'),
    '花':('flowers in bloom','花|咲く'),
    '雨':('rain and umbrella','雨|傘'),
    '教室':('school classroom','学校|教室|校园'),
    '室内':('bedroom interior','部屋|室内|房间'),
    '街道':('street in a town','街|道を|小路'),
    '烟花':('fireworks in the sky','花火|烟花'),
    '睡眠':('a girl sleeping in bed','眠|夢見(?!鳥)|微睡|寝|入睡'),
    '牵手':('two people holding hands','手を|手と手|牵手|繋い'),
    '拥抱':('two people hugging','抱き|抱い|拥抱'),
    '流泪':('a girl crying tears','涙|泣|眼泪'),
    '微笑':('a smiling girl','笑|微笑'),
    '奔跑':('a person running','走り|走る|駆け|奔跑'),
    '背影':('a person seen from behind','背中|後ろ姿|背影'),
    '人物':('a portrait of a person','瞳|目を|面影'),
    '双人':('two people talking','ふたり|二人|两人'),
    '动物':('a small animal','猫|犬|动物'),
    '片头文字':('a title screen with text credits and logo',r'(?!)'),
}


def cues(text):
    return [k for k,(_,pattern) in SCENES.items() if re.search(pattern,text)]


def timed_cues(lines,points,fps):
    """Map a motif to the shot actually playing at its first onset in each line."""
    import bisect
    result={}
    for start,text,times in lines:
        for tag,(_,pattern) in SCENES.items():
            match=re.search(pattern,text)
            if not match:
                continue
            sec=times[match.start()]
            slot=bisect.bisect_right(points,sec*fps)-1
            if 0<=slot<len(points)-1:
                result.setdefault(slot,[]).append(dict(tag=tag,seconds=sec,word=match.group(),
                                                       precision='word' if len(set(times))>1 else 'line'))
    return {i:sorted(events,key=lambda e:e['seconds']) for i,events in sorted(result.items())}


def _norm(a):
    return a/np.maximum(np.linalg.norm(a,axis=-1,keepdims=True),1e-8)


def _tokens(texts):
    # The built-in prompts contain only lower-case ASCII words. No tokenizer wheel is needed.
    model=json.loads((models.ROOT/'tokenizer.json').read_bytes())['model']
    vocab=model['vocab']
    ranks={tuple(m.split()):i for i,m in enumerate(model['merges'])}
    @lru_cache(None)
    def word(s):
        pieces=list(s)
        pieces[-1]+='</w>'
        while len(pieces)>1:
            pairs=list(zip(pieces,pieces[1:]))
            pair=min(pairs,key=lambda p:ranks.get(p,10**8))
            if pair not in ranks:
                break
            new=[]
            i=0
            while i<len(pieces):
                if tuple(pieces[i:i+2])==pair:
                    new.append(''.join(pair))
                    i+=2
                else:
                    new.append(pieces[i])
                    i+=1
            pieces=new
        return [vocab[p] for p in pieces]
    ids=[[49406]+[j for s in text.split() for j in word(s)]+[49407] for text in texts]
    mask=np.zeros((len(ids),max(map(len,ids))),dtype=np.int64)
    data=np.full_like(mask,49407)
    for i,row in enumerate(ids):
        data[i,:len(row)]=row
        mask[i,:len(row)]=1
    return {'input_ids':data,'attention_mask':mask}


@lru_cache(maxsize=1)
def _prompts():
    session=open_session('text.onnx')
    tokens=_tokens(['an anime scene of '+s for s,_ in SCENES.values()])
    inputs={v.name:tokens[v.name] for v in session.get_inputs()}
    return _norm(session.run(['text_embeds'],inputs)[0])


def _overlap(a,b):
    x,y,w,h=a[:4]
    i,j,u,v=b[:4]
    dx=min(x+w/2,i+u/2)-max(x-w/2,i-u/2)
    dy=min(y+h/2,j+v/2)-max(y-h/2,j-v/2)
    return max(0,dx)*max(0,dy)/max(1,min(w*h,u*v))


def _faces(session,image):
    w,h=image.size
    ratio=min(320/w,320/h)
    scaled=image.resize((max(1,round(w*ratio)),max(1,round(h*ratio))))
    tensor=np.asarray(scaled,dtype='float32')/255
    a,b=scaled.size
    tensor=np.pad(tensor,((0,-b%32),(0,-a%32),(0,0)),constant_values=.447)
    raw=session.run(None,{'images':tensor.transpose(2,0,1)[None]})[0][0].T
    found=[]
    for box in sorted(raw[raw[:,4]>.36],key=lambda r:-r[4]):
        x,y,bw,bh,confidence=map(float,box)
        if min(bw,bh)<15 or any(_overlap(box,other)>.5 for other in found):
            continue
        found.append(box)
        radius=max(bw,bh)*.84
        y-=bh*.13
        rect=(max(0,(x-radius)/ratio),max(0,(y-radius)/ratio),
              min(w,(x+radius)/ratio),min(h,(y+radius)/ratio))
        if rect[2]-rect[0]>3 and rect[3]-rect[1]>3:
            yield image.crop(rect), round(bh/b,3)
        if len(found)==4:
            break


def _feature(image):
    img=image.resize((224,224),Image.Resampling.BICUBIC)
    a=np.asarray(img,dtype=np.float32)/255
    a-=np.array([.48145466,.4578275,.40821073],dtype='float32')
    a/=np.array([.26862954,.26130258,.27577711],dtype='float32')
    return a.transpose(2,0,1)


def has_text(image, detector=None):
    from scipy import ndimage
    session=detector or Detector('text_detect.onnx')
    bgr=np.asarray(image.resize((512,288)),np.float32)[:,:,::-1]/255
    bgr-=np.array([.485,.456,.406],np.float32)
    bgr/=np.array([.229,.224,.225],np.float32)
    scores=session.run(None,{'x':bgr.transpose(2,0,1)[None]})[0][0,0]
    if scores.max()<.8:
        return False
    regions,_=ndimage.label(scores>.35)
    for y,x in ndimage.find_objects(regions):
        w,h=x.stop-x.start,y.stop-y.start
        if max(w,h)>=18 and (scores[y,x]>.5).sum()>=65 and max(w,h)>1.6*min(w,h):
            return True
    return False


def fingerprint(image):
    value=np.asarray(image.convert('L').resize((9,8)),dtype=np.float32)
    return np.packbits(value[:,1:]>value[:,:-1]).tobytes().hex()


def similar(a,b):
    return bool(a and b and (int(a,16)^int(b,16)).bit_count()<=5)


class Analyzer:
    def __init__(self, backend='auto', status=lambda _:None):
        missing=[name for name in models.FILES if not models.ready(name)]
        if missing:
            raise ValueError('缺少视觉模型，请运行 mad/vision_models.py 安装：'+', '.join(missing))
        self.face=Detector('face.onnx',backend,status)
        self.ocr=Detector('text_detect.onnx',backend,status)
        self.status=status

    @cached_property
    def vision(self):
        self.status('CLIP 图像与文本编码 · CPU（保持量化模型匹配基准）')
        return open_session('vision.onnx')

    @cached_property
    def prompts(self):
        return _prompts()

    def report(self):
        return dict(face=self.face.report(), text_detect=self.ocr.report(),
                    clip='CPUExecutionProvider' if 'vision' in self.__dict__ else None)

    def encode(self,images):
        x=np.stack([_feature(img) for img in images])
        return _norm(self.vision.run(['image_embeds'],{'pixel_values':x})[0])

    def references(self, paths):
        features=[]
        for path in paths:
            with Image.open(path) as src:
                img=ImageOps.exif_transpose(src).convert('RGB')
            faces=list(_faces(self.face,img))
            if len(faces)!=1:
                raise ValueError(f'参考图检测到 {len(faces)} 张脸，请选单人正脸图：{Path(path).name}')
            features.append(self.encode([faces[0][0]])[0])
        return np.array(features,dtype=np.float32)

    def describe(self, image):
        faces=list(_faces(self.face,image))
        embeddings=self.encode([image]+[f for f,_ in faces])
        scores=self.prompts@embeddings[0]
        names=list(SCENES)
        best=np.argsort(-scores)[:3]
        tags=[names[i] for i in best if scores[i]>=scores[best[0]]-.019]
        if faces:
            tags.append('特写' if max(h for _,h in faces)>.42 else '有角色')
            if len(faces)>=2:
                tags.append('同框')
        return dict(tags=tags,faces=len(faces),hash=fingerprint(image),
                    face_height=max((h for _,h in faces),default=0.),
                    scene_scores={names[i]:round(float(scores[i]),4) for i in best},
                    embeddings=embeddings[1:].astype('float16').tolist())


def _thumbnail(path, number, boards):
    page,slot=divmod(number-1,80)
    board=path.with_name(f'{path.stem}_{page+1}.jpg')
    if board.is_file():
        if board not in boards:
            boards.clear()
            with Image.open(board) as img:
                boards[board]=img.convert('RGB')
        x,y=slot%10*128,slot//10*88
        return boards[board].crop((x,y,x+128,y+72))
    return None


def _save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False,mode='w',encoding='utf8') as f:
        json.dump(data,f,ensure_ascii=False,separators=(',',':'))
    temp=Path(f.name)
    try:
        for attempt in range(24):
            try:
                temp.replace(path)
                return
            except PermissionError:
                if attempt==23:
                    raise
                time.sleep(.15)
    finally:
        temp.unlink(missing_ok=True)


def match_face(record,refs,negatives,threshold,margin):
    matches=record['embeddings']
    if not matches:
        return dict(similarity=0.,target=False)
    embeddings=_norm(np.asarray(matches))
    scores=(embeddings@refs.T).max(axis=1)
    acceptable=scores>=threshold
    if len(negatives):
        other=(embeddings@negatives.T).max(axis=1)
        acceptable &= scores>other+margin
    accepted=bool(acceptable.any())
    index=int(np.argmax(np.where(acceptable,scores,-2) if accepted else scores))
    result=dict(similarity=round(float(scores[index]),4),target=accepted)
    if len(negatives):
        result['other_similarity']=round(float(other[index]),4)
    return result


def summarize_samples(records,refs,negatives,threshold,margin,character):
    from collections import Counter
    from shot_samples import motion_measure
    center=records[len(records)//2]
    info={k:v for k,v in center.items() if k not in ('embeddings','frame','motion_profile','motion_grid')}
    info.update(motion_measure(records))
    info['tags']=scene_tags(center)
    if len(records)>1:
        votes=Counter()
        for record in records:
            tag=scene_tags(record)[0]
            # Avoid assigning a lyrical motif from three consistently weak scores.
            if tag in SCENES and record['scene_scores'].get(tag,0)>=.25:
                votes[tag]+=1
        structural=[t for t in info['tags'] if t in ('特写','有角色','同框')]
        tag,count=votes.most_common(1)[0] if votes else ('',0)
        if count<=len(records)//2:
            tag='人物' if structural else '待确认'
        info.update(tags=[tag]+structural,faces=max(r['faces'] for r in records),
                    text=any(r['text'] for r in records),blank=any(r['blank'] for r in records),
                    sample_frames=[r['frame'] for r in records],scene_votes=dict(votes))
    if info.get('text'):
        info['tags'].append('疑似文字')
    if info.get('blank'):
        info['tags'].append('黑白帧')
    if len(refs):
        decisions=[match_face(record,refs,negatives,threshold,margin) for record in records]
        hits=sum(d['target'] for d in decisions)
        info.update(max(decisions,key=lambda d:(d['target'],d['similarity'])))
        info['character']=character or '主角'
        if len(records)>1:
            info['target_votes']=hits
            info['target']=hits>len(records)//2
            if hits and not info['target']:
                info['tags'].append('主角待确认')
    return info


def annotate(sources,library,config,cache_dir,status,cancelled=None):
    import engine
    options=config.get('vision') or {}
    enabled=options.get('enabled') or options.get('references')
    overrides=options.get('shots',{})
    if options.get('strict') and not options.get('references') and not overrides:
        raise ValueError('严格筛选需要角色参考图或已确认的镜头标记')
    if not enabled and not overrides:
        return
    threshold=float(options.get('threshold',.88))
    margin=float(options.get('margin',.008))
    if not 0<=margin<=1:
        raise ValueError('排除图相似度差值无效')
    if not .0<threshold<=1:
        raise ValueError('角色参考相似度阈值必须在 0 到 1 之间')
    cache_dir=Path(cache_dir)
    cache_dir.mkdir(parents=True,exist_ok=True)
    refs=[]
    negatives=[]
    analyzer=None
    backend=options.get('backend','auto')
    if enabled:
        status(f'载入本地镜头分析模型 · {backend}')
        analyzer=Analyzer(backend,status)
        refs=analyzer.references(options.get('references',[]))
        negatives=analyzer.references(options.get('avoid_references',[]))
        if options.get('strict') and not len(refs) and not overrides:
            raise ValueError('严格筛选需要至少一张角色参考图')
    boards={}
    for source,video in enumerate(sources):
        engine.check_cancel(cancelled)
        path=Path(video['path'])
        entries=[(k,v) for k,v in library.items() if v['source']==source]
        if not entries:
            continue
        samples={}
        if enabled and options.get('multi_frame') and not path.with_suffix('.still').exists():
            from shot_samples import analyze_samples
            samples=analyze_samples(path,entries,analyzer,cache_dir,status,backend,cancelled)
        elif enabled:
            stat=path.stat()
            version=cache_version('v1',backend)
            token=sha256(f'{version}:{path.resolve()}:{stat.st_mtime_ns}:{stat.st_size}'.encode()).hexdigest()[:20]
            cache=cache_dir/(token+'.vision.json')
            results=json.loads(cache.read_bytes()) if cache.is_file() else {}
        dirty=False
        for idx,(key,shot) in enumerate(entries,1):
            if cancelled and cancelled():
                if dirty:
                    _save(cache,results)
                raise InterruptedError('已停止场景识别')
            info={}
            if samples:
                info=summarize_samples(samples[key],refs,negatives,threshold,margin,options.get('character'))
            elif enabled:
                stamp=f"{shot['start']}-{shot['end']}"
                if stamp not in results or 'text' not in results[stamp] or 'blank' not in results[stamp]:
                    image=_thumbnail(path,int(key.split('-')[1]),boards)
                    if image is None:
                        import engine
                        sec=(shot['start']+shot['end'])/2/engine.FPS
                        raw=engine.media(['-ss',sec,'-i',path,'-frames:v',1,'-vf','scale=256:144',
                                          '-f','rawvideo','-pix_fmt','rgb24','-'])
                        image=Image.frombytes('RGB',(256,144),raw)
                    if stamp not in results:
                        results[stamp]=analyzer.describe(image)
                    if 'text' not in results[stamp]:
                        results[stamp]['text']=has_text(image,analyzer.ocr)
                    luma=np.asarray(image.convert('L'))
                    results[stamp]['blank']=bool((luma<9).mean()>.96 or (luma>246).mean()>.96)
                    dirty=True
                info=summarize_samples([results[stamp]],refs,negatives,threshold,margin,options.get('character'))
                if idx%20==0 or idx==len(entries):
                    status(f'识别素材 {source+1} · {idx}/{len(entries)}')
                    if dirty:
                        _save(cache,results)
                        dirty=False
            if key in overrides:
                manual=overrides[key]
                if manual:
                    shot['automatic_vision']=dict(info)
                    info=apply_manual(info,manual,options.get('character'))
            if info:
                shot['vision']=info
    return analyzer.report() if analyzer else None


def apply_manual(info,manual,character=None):
    result=dict(info)
    for name in ('target','tags','skip','note'):
        if name in manual:
            value=manual[name]
            if name=='tags' and (not isinstance(value,list) or not all(isinstance(t,str) for t in value)):
                raise ValueError('镜头标签必须为文本列表')
            if name in ('target','skip') and not isinstance(value,bool):
                raise ValueError('target 和 skip 需要布尔值')
            result[name]=value
    if result.get('target'):
        result['character']=character or result.get('character') or '主角'
    result['manual']=True
    return result


def priority(info, wanted, recent, repeat_cue=False):
    if not info:
        return 0
    match=info.get('target')
    score=(-1.65-.4*info.get('similarity',0)) if match else (.85 if match is False and info.get('faces') else 0)
    tags=info.get('tags',[])
    if set(wanted).intersection(tags):
        score-=.45 if repeat_cue else 5.5
        if info.get('sample_frames') and not repeat_cue:
            strength=max((info.get('scene_scores',{}).get(t,0) for t in wanted if t in tags),default=0)
            score-=min(1.35,max(0,strength-.25)*17)
    if info.get('text'):
        score+=20
    if '片头文字' in tags[:1]:
        score+=3
    if any(similar(info.get('hash'),old) for old in recent):
        score+=7.5
    return score



def scene_tags(record):
    # A close pair of text scores often confuses smiles with tears.
    ranked=list(record['scene_scores'].items())
    tags=[]
    structural=[t for t in record['tags'] if t in ('特写','有角色','同框')]
    first,score=ranked[0]
    gap=score-ranked[1][1] if len(ranked)>1 else 0
    difficult={'微笑','流泪','牵手','拥抱','片头文字','奔跑','烟花','背影','睡眠'}
    if first not in difficult or gap>=.021:
        if score>=.225:
            tags.append(first)
    if not tags and structural:
        tags.append('人物')
    if not tags:
        tags.append('待确认')
    return tags+structural


def label(info):
    parts=[]
    if info.get('skip'):
        parts.append('跳过')
    if info.get('target'):
        parts.append(info.get('character') or '主角')
    if info.get('similarity'):
        parts.append(f"{info['similarity']:.2f}")
    parts.extend(info.get('tags',[]))
    return ' · '.join(parts)


def contact_sheet(sources,items,output):
    from PIL import ImageDraw, ImageFont
    if not items:
        raise ValueError('无匹配镜头')
    if len(items)>120:
        raise ValueError('拼图最多展示 120 个镜头，请设置 --limit')
    cols=min(5,len(items))
    board=Image.new('RGB',(cols*206,((len(items)+cols-1)//cols)*157),'#eef5ff')
    draw=ImageDraw.Draw(board)
    try:
        font=ImageFont.truetype('msyh.ttc',13)
    except OSError:
        font=ImageFont.load_default()
    pages={}
    for i,item in enumerate(items):
        src=Path(sources[item['source']]['path'])
        img=_thumbnail(src,int(item['shot'].split('-')[1]),pages)
        if img is None:
            raise ValueError('找不到拼图缓存 '+src.name)
        x=i%cols*206+4
        y=i//cols*157+4
        board.paste(img.resize((198,111)),(x,y))
        info=item.get('vision',{})
        draw.text((x+2,y+111),item['shot']+'    '+('%.3f'%info['similarity'] if info.get('similarity') else ''),
                  fill='#154db2',font=font)
        draw.text((x+2,y+129),' · '.join(info.get('tags',[])[:3])[:19],fill='#172a44',font=font)
    with Path(output).open('xb') as f:
        board.save(f,'PNG')



def review_library(library, options):
    """Overlay saved decisions on a new dictionary, leaving original analysis intact."""
    decisions=options.get('shots',{})
    result={}
    for key,shot in library.items():
        if key not in decisions and 'automatic_vision' not in shot:
            result[key]=shot
            continue
        item=dict(shot)
        base=shot.get('automatic_vision',shot.get('vision',{}))
        item['automatic_vision']=base
        manual=decisions.get(key)
        item['vision']=apply_manual(base,manual,options.get('character')) if manual else dict(base)
        result[key]=item
    return result


def merge_reviews(options,library,updates):
    changed=dict(options.get('shots',{}))
    if not isinstance(updates,dict):
        raise ValueError('复核结果应按镜头号组织')
    for key,manual in updates.items():
        if key not in library:
            raise ValueError('不存在此镜头 '+key)
        if library[key].get('held_from'):
            raise ValueError(f"镜头 {key} 是定格片尾，请在原素材中复核镜头 {library[key]['held_from']}")
        if manual is None:
            changed.pop(key,None)
            continue
        if not isinstance(manual,dict):
            raise ValueError('镜头标记格式有误 '+key)
        apply_manual({},manual)
        changed[key]={**(changed.get(key) or {}),**manual}
    return {**options,'shots':changed}


def review_plan(project):
    meta=project['metadata']
    rows=meta.get('assets')
    if not rows:
        raise ValueError('当前项目没有自动初剪的素材列表')
    options=dict(meta.get('vision') or {})
    options['bound_sources']=[r['path'] for r in rows]
    settings = dict(meta.get('cut_settings') or {})
    settings.setdefault('section_pacing', False)
    settings.setdefault('motion_continuity', bool(options.get('multi_frame')))
    return dict(assets=rows, vision=options, instructions=meta.get('instructions',''), **settings)

