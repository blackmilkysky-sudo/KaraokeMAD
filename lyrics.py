"""Shared, offline lyric preparation for the desktop editor and command line."""
import argparse
import json
from pathlib import Path
from functools import lru_cache
import regex as re
import lyric_files

TAG = re.compile(r'\[(?:\d{1,3}:\d{2})(?:[.:]\d{1,3})?\]|<\d{1,3}:\d{2}(?:[.:]\d{1,3})?>')
WORD_TAG = re.compile(r'\(\d+,\d+,\d+\)|\[\d+,\d+\]')
RUBY = re.compile(r'^@Ruby(\d+)=(.*)$', re.I)
META = re.compile(r'^\s*\[(?:ar|ti|al|au|by|re|ve|offset|length|language|kana|tool|id|toolby|artist|title):.*\]\s*$',re.I)
CREDIT = re.compile(r'^(?:词|詞|曲|歌|作[词詞曲]|编曲|編曲|作曲・編曲|演唱|歌手|翻[译訳]|翻唱|和声|混音|制作|監製|录音|製作|作詞・作曲|vocal|music|lyrics|arrange(?:ment)?|producer|track)\s*[:：]',re.I)
JUNK = re.compile(r'^(?:https?://|www\.|QQ(?:群|音乐)|网易云音乐|酷狗音乐|酷我音乐|本歌词由|该歌词|此歌词|本歌曲|歌词来源|歌词上传|歌词提供|未经许可|未经著作权人|未经授权|本作品未经|更多歌词|[=*_~\-—]{4,})',re.I)
DEFAULT_REMOVE = ('平假名','片假名','英文字母')
CATEGORIES = {'汉字':r'\p{Han}', '平假名':r'[\p{Hiragana}ー]', '片假名':r'[\p{Katakana}ーｰ]', '英文字母':r'\p{Latin}', '数字':r'\p{N}', '符号':r'[\p{S}\p{P}]', '空格':r'\s'}

def read_text(path):
    data = Path(path).read_bytes()
    encodings = ('utf-16',) if data.startswith((b'\xff\xfe', b'\xfe\xff')) else ('utf-8-sig','cp932','gb18030')
    for enc in encodings:
        try:
            return data.decode(enc).replace('\r\n','\n').replace('\r','\n'), enc
        except UnicodeError:
            continue
    raise ValueError('无法识别歌词编码，请转成 UTF-8 后打开。')

def reference_path(path):
    return Path(str(path) + '.reference.json')


def read_draft(path, *, main_script=None):
    """Read lyrics together with any per-occurrence readings from the editor."""
    import ruby_positions
    text, encoding = read_text(path)
    text = ruby_positions.with_reference(path, text)
    if main_script is not None:
        import main_kana
        text = main_kana.set_mode(text, main_script)
    return text, encoding


def plain(line):
    return WORD_TAG.sub('', TAG.sub('', line))


def normalize_timed_line(line, notes=None, number=0):
    """Preserve leading harmony brackets and repair only reversed whitespace tags."""
    tags = list(TAG.finditer(line))
    if not tags:
        return line
    prefix = line[:tags[0].start()]
    if prefix.strip() in ('(', '（'):
        line = tags[0][0] + prefix + line[tags[0].end():]
        tags = list(TAG.finditer(line))
    from ruby_positions import ticks
    for i in range(len(tags)-2, 0, -1):
        prev, tag, nxt = tags[i-1:i+2]
        if (line[tag.end():nxt.start()].isspace()
                and line[prev.end():tag.start()].strip()
                and ticks(prev[0]) < ticks(nxt[0]) < ticks(tag[0])):
            line = line[:tag.start()] + line[tag.end():]
            if notes is not None:
                notes.append(f'第 {number} 行空格时间倒退，已保留空格并忽略它的独立时间标签')
    return line

def classify(line):
    """Only propose whole lines for deletion. Never remove lyrics by substring."""
    original = plain(line).strip()
    if RUBY.match(line):
        return None
    if original.lower().startswith('[kana:'):
        return '原始注音'
    if META.fullmatch(original) or re.match(r'^@(?:Title|Artist|Album|Maker|Offset|TimeRatio|Encoding|TaggingBy)=',original,re.I):
        return '文件标签'
    if not original and line.strip():
        return '空时间行'
    if JUNK.match(original):
        return '链接或声明'
    if CREDIT.match(original):
        return '署名（可保留）'
    if re.fullmatch(r'[\[【](?:[^\]】]{0,8})?(?:intro|verse|chorus|outro|bridge|間奏|前奏|间奏|副歌|主歌|music|instrumental)\s*\d*[\]】]', original, re.I):
        return '段落标记'
    return None

def pure_text(text):
    rows=strip_time(text).split('\n')
    return '\n'.join(row.rstrip() for row in rows if not row.startswith('@') and not META.fullmatch(row)).rstrip()+'\n'

def strip_time(text):
    # Multiple timestamps before a single verse may refer to different repeats.
    # Retain the full original in the sidecar before making a clean editing copy.
    return '\n'.join(line if line.startswith('@') or META.match(line) else plain(line) for line in text.split('\n'))

def filter_ruby(text, remove=DEFAULT_REMOVE):
    import ruby_positions
    keep = []
    count = 0
    def excluded(base):
        return any(re.fullmatch('(?:'+CATEGORIES[name]+')+',base) for name in remove)
    for line in ruby_positions.unpack(text).split('\n'):
        match = RUBY.match(line)
        if match and ',' in match[2]:
            base = match[2].split(',',1)[0]
            if excluded(base):
                continue
            count += 1
            line = f'@Ruby{count}={match[2]}'
        keep.append(line)
    return ruby_positions.attach('\n'.join(keep),[item for item in ruby_positions.local_entries(text)
                                                 if not excluded(item['base'])])

def ruby_map(text):
    import ruby_positions
    mapping = {}
    for item in ruby_positions.local_entries(text):
        base,reading=item['base'],plain(item['reading'])
        if base and len(reading)>len(mapping.get(base,'')):
            mapping[base]=reading
    for line in text.splitlines():
        match = RUBY.match(line)
        if not match or ',' not in match[2]:
            continue
        base, reading, *_ = match[2].split(',')
        reading = plain(reading)
        if base and len(reading)>len(mapping.get(base,'')):
            mapping[base]=reading
    return mapping

def references(text):
    return {'source':text, 'lines':[{'line':i,'text':plain(line),'times':TAG.findall(line)}
            for i,line in enumerate(text.splitlines(),1) if TAG.search(line) and not line.startswith('@')],
            'ruby':[line for line in text.splitlines() if RUBY.match(line) or '[kana:' in line]}

def save_copy(path, text, source=None, raw=None, draft=None):
    import ruby_positions
    import main_kana
    snapshot=text if draft is None else draft
    local=ruby_positions.local_entries(text)
    if local:
        from loanword_ruby import is_gloss
        rules=ruby_positions.collect_rules(text)
        # Preserve authored time ranges; the new glosses follow occurrence
        # positions rather than changing upon saving a draft.
        keep={entry['base'] for entry in local
              if entry['base'] in rules and is_gloss(entry['base'],entry['reading'])}
        _,words=ruby_positions.index_text(text)
        text=ruby_positions.render(text,words,{},preserve_existing=keep,preserve_numbers=bool(keep))
        local=ruby_positions.local_entries(text)
        if source is None:
            source=text
        text=ruby_positions.unpack(text)
    path=Path(path)
    if path.exists():
        raise FileExistsError('该文件已存在，请选一个新文件名。')
    sidecar = reference_path(path)
    if source is not None and sidecar.exists():
        raise FileExistsError('同名时间轴参考文件已存在，请更换文件名。')
    if source is not None:
        reference=references(source)
        if main_kana.mode_of(snapshot) or any(RUBY.match(row) or row.startswith(ruby_positions.LOCAL) for row in snapshot.splitlines()):
            reference['reading_draft']=snapshot
        if local:
            reference['local_readings']=local
        if raw is not None and raw!=source:
            reference['subtitle_source']=raw
        with sidecar.open('x',encoding='utf-8') as out:
            json.dump(reference,out,ensure_ascii=False,indent=2)
    with path.open('x',encoding='utf-8-sig',newline='\r\n') as out:
        out.write(text)
    return path

NO_START = set('、。，．！？!?：:；;)]）】》〉』」…〜～ぁぃぅぇぉっゃゅょァィゥェォッャュョー々・,.\'”’')
NO_END = set('（([【《〈「『“‘')
LATIN = re.compile(r'[\p{Latin}\p{N}_’\'-]')
PARTICLES = set('のはをにがもでへとやかねよ')

def penalty(a,b):
    if b in NO_START or a in NO_END:
        return 500
    if a.isspace():
        return 0
    if b.isspace():
        return 35
    if a in '，、。？！…！？,.;:」』）':
        return 1
    if a in PARTICLES or b in NO_END:
        return 5
    if a in 'てたるいなうどず' and re.match(r'\p{Han}|\p{Katakana}',b):
        return 8
    if b in PARTICLES or re.fullmatch(r'\p{Han}',a) and re.fullmatch(r'\p{Han}',b):
        return 55
    return 22

def split_line(line, layout, readings, *, script=''):
    """Pick balanced, pixel-bounded breaks. Keep words and multi-character ruby intact."""
    if not line.strip() or line.startswith('@') or META.fullmatch(plain(line)):
        return [line], []
    text = plain(line)
    def estimate(s):
        if script:
            import main_kana
            return layout.width(s,readings,projection=main_kana.project(s,script))
        return layout.width(s,readings)
    if not text or estimate(text) <= layout.limit:
        return [line], []
    if WORD_TAG.search(line):
        return [line], ['含有逐词标签，请先去时间轴']
    tokens = []
    pending = ''
    for match in re.finditer('(?:'+TAG.pattern+r')|\X',line):
        part=match[0]
        if TAG.fullmatch(part):
            pending += part
        else:
            tokens.append((pending,part))
            pending=''
    chars = [t[1] for t in tokens]
    n=len(chars)
    prefix = list(re.finditer(r'\X',text))
    protected=set()
    for word in readings:
        if len(word)>1 and word in text:
            for m in re.finditer(re.escape(word),text,overlapped=True):
                protected.update(range(m.start()+1,m.end()))
    # Avoid splitting short loanwords, ordinary kanji compounds and cast credits.
    groups = r'(?i)(?:[（(]CV[.．:： ]*[^)）]+[)）]|[\p{Katakana}ーｰ]{2,}|\p{Han}{2,})'
    for m in re.finditer(groups,text):
        if estimate(m[0])<=layout.limit:
            protected.update(range(m.start()+1,m.end()))
    for m in re.finditer(r'[●○◎◉]{1,}',text):
        protected.update(range(m.start()+1,m.end()+1))
    stops=[0]
    for i in range(1,n):
        if prefix[i].start() in protected or (LATIN.fullmatch(chars[i-1]) and LATIN.fullmatch(chars[i])):
            continue
        stops.append(i)
    stops.append(n)
    # Keep a whole English word together, even if it has to be flagged for review.
    @lru_cache(maxsize=8192)
    def measure(start,end):
        return estimate(''.join(chars[start:end]))
    best={n:(0.,n)}
    for k in range(len(stops)-2,-1,-1):
        i=stops[k]
        options=[]
        for p in range(k+1,len(stops)):
            j=stops[p]
            width=measure(i,j)
            if width>layout.limit and p>k+1:
                break
            cost=70 + 80*(1-width/layout.limit)**2
            if j<n:
                cost+=penalty(chars[j-1],chars[j])
                if TAG.search(line) and not tokens[j][0]:
                    cost+=25
            if width>layout.limit:
                cost+=5000
            options.append((cost+best[j][0],j))
        best[i]=min(options)
    i=0
    parts=[]
    issues=[]
    timed=bool(TAG.search(line))
    while i<n:
        j=best[i][1]
        part=''.join(tag+char for tag,char in tokens[i:j])
        if j<n and (chars[j] in NO_START or chars[j-1] in NO_END):
            issues.append('断行处有标点或小假名，请检查断句')
        if measure(i,j)>layout.limit:
            issues.append('不可拆分的词或注音组超宽，需调整字号')
        if timed and i>0 and not tokens[i][0]:
            issues.append('新行缺少独立时间点，请重新打轴')
        if j<n and timed and tokens[j][0]:
            # RhythmicaLyrics uses an end stamp followed by the next line's start.
            part+=TAG.findall(tokens[j][0])[0]
        parts.append(part)
        i=j
    parts[-1]+=pending
    if ''.join(plain(s) for s in parts)!=text:
        raise ValueError('文字完整性检查失败，已取消换行。')
    return parts,issues

def wrap(text,layout):
    import main_kana
    script=main_kana.mode_of(text)
    readings=ruby_map(text)
    lines=[]
    warnings=[]
    for index,line in enumerate(text.split('\n'),1):
        parts,issues=split_line(line,layout,readings,script=script)
        lines.extend(parts)
        warnings.extend(f'原第 {index} 行 · {s}' for s in dict.fromkeys(issues))
    return '\n'.join(lines),warnings

def main():
    import ruby_positions
    from layout import Layout,load_project,primary
    parser=argparse.ArgumentParser(description='卡拉 OK 歌词预处理')
    parser.add_argument('source',type=Path)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--project',type=Path)
    parser.add_argument('--style',type=int)
    parser.add_argument('--layout',type=int)
    parser.add_argument('--width',type=int,default=1920)
    parser.add_argument('--height',type=int,default=1080)
    parser.add_argument('--margin',type=int)
    parser.add_argument('--size',type=int)
    parser.add_argument('--strip-time',action='store_true')
    parser.add_argument('--filter-ruby',action='store_true')
    parser.add_argument('--annotate',choices=['kana','romaji'],help='按日语词典补注已有歌词')
    parser.add_argument('--dictionary',type=Path,help='JSON 格式的汉字词与假名对照表')
    parser.add_argument('--clean',action='store_true',help='清理文件标签、空时间行、链接声明和段落标记，保留署名')
    parser.add_argument('--wrap',action='store_true')
    parser.add_argument('--plain',action='store_true',help='输出供重新打轴的纯歌词')
    args=parser.parse_args()
    raw,encoding=read_text(args.source)
    original=ruby_positions.with_reference(args.source,lyric_files.normalize(raw,args.source.suffix))
    if args.annotate and args.plain:
        parser.error('纯歌词会删除注音，请单独导出带注音的 LRC。')
    if args.output and args.output.suffix.lower() not in ('.lrc','.txt'):
        parser.error('输出扩展名请选择 .lrc 或 .txt。')
    rows=original.split('\n')
    candidates={i:classify(s) for i,s in enumerate(rows,1) if classify(s)}
    text=original
    if args.clean:
        text='\n'.join(s for i,s in enumerate(rows,1) if i not in candidates or candidates[i].startswith(('署名','原始注音')))
    if args.strip_time:
        text=ruby_positions.strip_clock(text)
    if args.filter_ruby:
        text=filter_ruby(text)
    warnings=[]
    if args.annotate:
        from readings import annotate
        overrides=lyric_files.load_preferences().get('dictionary',{})
        if args.dictionary:
            overrides=json.loads(args.dictionary.read_text(encoding='utf-8-sig'))
        if not isinstance(overrides,dict):
            parser.error('词典应为 JSON 对象。')
        text,warnings=annotate(text,args.annotate,overrides)
    if args.wrap:
        project=load_project(args.project) if args.project else None
        style,index=primary(project) if project else (0,0)
        layout=Layout(project,style if args.style is None else args.style,index if args.layout is None else args.layout,
                      args.width,args.height,args.margin,args.size)
        text,wrap_warnings=wrap(text,layout)
        warnings+=wrap_warnings
        warnings+=layout.warnings
    draft=text
    if args.plain:
        text=pure_text(text)
    if args.output:
        save_copy(args.output,text,original,raw,draft)
    print(json.dumps(dict(encoding=encoding,candidates=candidates,warnings=warnings,text=text),ensure_ascii=False,indent=2))

if __name__=='__main__':
    main()

