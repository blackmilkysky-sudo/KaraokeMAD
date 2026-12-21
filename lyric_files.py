"""Read local lyric sources and remember the last successful picker location."""
import html
import json
import os
from pathlib import Path
import re
from atomic_files import write_json_atomic

EXTENSIONS = ('.lrc', '.txt', '.srt', '.vtt', '.ass', '.ssa')
FILTERS = [
    ('歌词和字幕', ' '.join('*'+ext for ext in EXTENSIONS)),
    ('歌词文本', '*.lrc *.txt'),
    ('字幕', '*.srt *.vtt *.ass *.ssa'),
]
SETTINGS = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'Utatsumugi' / 'settings.json'
LEGACY_SETTINGS = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'KaraokeMAD' / 'settings.json'

def load_preferences():
    for candidate in (SETTINGS, LEGACY_SETTINGS):
        try:
            prefs = json.loads(candidate.read_text(encoding='utf8'))
            if isinstance(prefs, dict):
                return prefs
        except (OSError, ValueError):
            continue
    return {}

def save_preferences(**changes):
    prefs = load_preferences()
    prefs.update(changes)
    write_json_atomic(SETTINGS, prefs)

def picker_options():
    saved = load_preferences().get('lyrics_folder')
    if isinstance(saved,str) and saved and Path(saved).is_dir():
        return {'initialdir':saved}
    return {}

CLOCK = r'(?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3}'
TIME_LINE = re.compile(rf'^\s*({CLOCK})\s*-->\s*({CLOCK})(?:\s+.*)?$')
MARKUP = re.compile(r'</?(?:i|b|u|s|font|c|v|lang|ruby|rt|small|big)(?:[ .][^>]*)?>|<'+CLOCK+r'>',re.I)
ASS_OVERRIDE = re.compile(r'\{[^}]*\\[^}]*\}')

def milliseconds(value):
    if not re.fullmatch(CLOCK,value):
        raise ValueError('无法识别字幕时间 '+value)
    whole, frac = re.split('[.,]', value)
    parts = list(map(int,whole.split(':')))
    hour, minute, second = parts if len(parts)==3 else [0,*parts]
    if second>=60 or minute>=60 and len(parts)==3:
        raise ValueError('字幕时间超出范围 '+value)
    return ((hour*60+minute)*60+second)*1000+int(frac.ljust(3,'0'))

def stamp(ms):
    return f'[{ms//60000:02d}:{ms//1000%60:02d}.{ms%1000:03d}]'

def text_cues(raw, webvtt):
    lines=raw.splitlines()
    i=0
    while i<len(lines):
        header=lines[i].strip()
        i+=1
        if webvtt and header.split(' ',1)[0] in ('NOTE','STYLE','REGION'):
            while i<len(lines) and lines[i].strip():
                i+=1
            continue
        match=TIME_LINE.match(header)
        if not match:
            if '-->' in header:
                raise ValueError(f'第 {i} 行时间格式有误。')
            continue
        body=[]
        while i<len(lines) and lines[i].strip():
            if TIME_LINE.match(lines[i]) or (lines[i].strip().isdecimal() and i+1<len(lines) and TIME_LINE.match(lines[i+1])):
                break
            body.append(lines[i])
            i+=1
        data=re.sub(r'<rt\b[^>]*>.*?</rt>', '', '\n'.join(body), flags=re.I|re.S)
        data=re.sub('<br\\s*/?>','\n',data,flags=re.I)
        yield match[1],match[2],html.unescape(MARKUP.sub('',data))

def ass_cues(raw):
    active=False
    fields=['layer','start','end','style','name','marginl','marginr','marginv','effect','text']
    for n,line in enumerate(raw.splitlines(),1):
        line=line.strip()
        if line.startswith('['):
            active=line.lower()=='[events]'
        if not active:
            continue
        key,_,value=line.partition(':')
        if key.lower()=='format':
            fields=[x.strip().lower() for x in value.split(',')]
        elif key.lower()=='dialogue':
            row=dict(zip(fields,value.lstrip().split(',',len(fields)-1)))
            if not all(k in row for k in ('start','end','text')) or fields[-1]!='text':
                raise ValueError(f'第 {n} 行 ASS 对话字段不完整。')
            if re.search(r'\\p[1-9]',row['text']):
                continue
            body=ASS_OVERRIDE.sub('',row['text'])
            yield row['start'].strip(),row['end'].strip(),re.sub(r'\\[Nn]','\n',body).replace(r'\h',' ')

def normalize(raw, suffix):
    suffix=suffix.lower()
    if suffix not in EXTENSIONS:
        raise ValueError('支持 LRC、TXT、SRT、VTT、ASS、SSA 文件。')
    if suffix in ('.txt','.lrc'):
        return raw
    cues=ass_cues(raw) if suffix in ('.ass','.ssa') else text_cues(raw,suffix=='.vtt')
    lines=[]
    for begin,end,body in cues:
        start_ms,end_ms=milliseconds(begin),milliseconds(end)
        if end_ms<start_ms:
            raise ValueError('字幕结束时间早于开始时间 '+begin)
        for line in body.splitlines():
            if line.strip():
                lines.append(stamp(start_ms)+line.strip()+stamp(end_ms))
    if not lines:
        raise ValueError('未找到可读取的字幕条目，请检查文件格式和编码。')
    return '\n'.join(lines)

