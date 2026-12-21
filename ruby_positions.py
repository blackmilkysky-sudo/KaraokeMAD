"""Position-aware Ruby editing. Native time ranges first, reference metadata for ties."""
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import json

import lyrics
import readings
from lyrics import re

LOCAL = '@KMReading='

@dataclass
class Word:
    row: int
    offset: int
    base: str
    tick: int | None
    raw: str = ''
    reason: str = ''
    ordinal: int = 0
    total: int = 0
    local: bool = False

    @property
    def key(self):
        return self.row,self.offset,self.base

    @property
    def reading(self):
        return lyrics.plain(self.raw)

def ticks(tag):
    """Normalize Rhythmica hundredths and LRC decimals to hundredths."""
    minutes,seconds,*fraction=re.split('[:.]',tag[1:-1])
    return (int(minutes)*60+int(seconds))*100+int(((fraction or [''])[0]+'00')[:2])

def format_tick(t):
    return f'[{t//6000:02d}:{t//100%60:02d}:{t%100:02d}]'

def lyric_rows(text):
    for number,raw in enumerate(text.split('\n'),1):
        line=lyrics.WORD_TAG.sub('',raw)
        body=lyrics.plain(line)
        if not body.strip() or body.lstrip().startswith('@') or lyrics.META.fullmatch(body):
            continue
        clock=None
        times=[]
        previous=0
        for tag in lyrics.TAG.finditer(line):
            times.extend([clock]*(tag.start()-previous))
            clock=ticks(tag[0])
            previous=tag.end()
        times.extend([clock]*(len(line)-previous))
        yield number,body,times

def collect_rules(text):
    rules=defaultdict(list)
    for line in text.splitlines():
        parsed=lyrics.RUBY.match(line)
        if not parsed:
            continue
        fields=parsed[2].split(',')
        if len(fields)<2 or not fields[0]:
            continue
        start,end=(fields[2:]+['',''])[:2]
        rules[fields[0]].append((ticks(start) if lyrics.TAG.fullmatch(start) else 0,
                                 ticks(end) if lyrics.TAG.fullmatch(end) else None,fields[1]))
    return rules

def local_entries(text):
    entries=[]
    for number,row in enumerate(text.splitlines(),1):
        if not row.startswith(LOCAL):
            continue
        try:
            item=json.loads(row[len(LOCAL):])
            if (not isinstance(item,dict) or not isinstance(item['base'],str) or not item['base']
                or not isinstance(item['reading'],str) or type(item['ordinal']) is not int
                or type(item['total']) is not int or not 1<=item['ordinal']<=item['total']):
                raise ValueError
        except (ValueError,KeyError) as exc:
            raise ValueError(f'第 {number} 行的位置注音记录损坏，请撤销编辑或还原参考文件。') from exc
        entries.append(item)
    return entries

def unpack(text):
    return '\n'.join(row for row in text.split('\n') if not row.startswith(LOCAL))

def attach(text,entries):
    if not entries:
        return text
    return text+'\n'+'\n'.join(LOCAL+json.dumps(entry,ensure_ascii=False,separators=(',',':')) for entry in entries)

def with_reference(path, text):
    # Timed exports can carry position entries inline. If present, those are
    # authoritative even if an older same-name reference file also exists.
    if local_entries(text):
        return text
    sidecar=lyrics.reference_path(path)
    if not sidecar.is_file():
        return text
    try:
        reference=json.loads(sidecar.read_text(encoding='utf-8-sig'))
    except (OSError,ValueError):
        return text
    if not isinstance(reference,dict):
        return text
    entries=reference.get('local_readings',[])
    if not isinstance(entries,list):
        raise ValueError('参考文件中的位置注音格式错误。')
    result=attach(text,entries)
    local_entries(result)
    return result

def relink(text,path):
    """Apply a saved reading draft to identical lyrics after re-timing."""
    draft=json.loads(Path(path).read_text(encoding='utf-8-sig')).get('reading_draft')
    if not draft:
        raise ValueError('参考文件中未找到注音编辑稿。请选择带注音导出的参考文件。')
    def fingerprint(content):
        return ''.join(re.sub(r'\s+','',line) for _,line,_ in lyric_rows(content))
    if fingerprint(draft)!=fingerprint(text):
        raise ValueError('参考文件与当前歌词正文或顺序不一致，请选择同一版本的歌词。')
    import main_kana
    converted=strip_clock(draft)
    body=unpack(text)
    if main_kana.mode_of(draft) and not main_kana.mode_of(body):
        body=main_kana.set_mode(body, main_kana.mode_of(draft))
    rows=[row for row in body.split('\n') if not lyrics.RUBY.match(row)]
    rules=[row for row in converted.splitlines() if lyrics.RUBY.match(row)]
    combined=attach('\n'.join(rows+rules),local_entries(converted))
    _,words=index_text(combined)
    if sum(w.local for w in words)!=len(local_entries(converted)):
        raise ValueError('注音词组与正文位置不匹配，请检查断行是否拆分了词组。')
    return render(combined,words,{})

def index_text(text,warnings=(),extra_bases=()):
    rules=collect_rules(text)
    local=local_entries(text)
    bases=set(rules)|{item['base'] for item in local}|set(extra_bases)
    priority=sorted(bases,key=lambda base:(-len(base),base))
    words=[]
    lines={}
    by_base=defaultdict(list)
    for number,body,times in lyric_rows(text):
        lines[number]=body
        flags={}
        for warning in warnings:
            for quoted in re.findall('「([^」]+)」',warning):
                for m in re.finditer(re.escape(quoted),body):
                    for position in range(m.start(),m.end()):
                        flags[position]=warning
        cursor=0
        while cursor<len(body):
            base=next((s for s in priority if body.startswith(s,cursor)),None)
            if not base:
                base=re.match(r'\X',body[cursor:])[0]
            moment=times[cursor]
            word=Word(number,cursor,base,moment)
            applicable=[raw for start,end,raw in rules.get(base,[])
                        if (start==0 and end is None) or
                        (moment is not None and start<=moment and (end is None or moment<end))]
            if applicable:
                word.raw=applicable[-1]
            if len(set(applicable))>1:
                word.reason='多条注音的适用时间重叠'
            elif not word.raw and readings.HAN.search(base):
                word.reason='缺少读音或时间范围待核对'
            if readings.HAN.search(base) or base in rules:
                word.reason=flags.get(cursor,word.reason)
            words.append(word)
            by_base[base].append(word)
            cursor+=len(base)
    pending={(entry['base'],entry['ordinal']):entry for entry in local}
    for base,group in by_base.items():
        for i,word in enumerate(group,1):
            word.ordinal=i
            word.total=len(group)
            entry=pending.get((base,i))
            if entry and entry['total']==len(group):
                word.raw=entry['reading']
                word.local=True
                word.reason=word.reason if word.reason in warnings else ''
            elif entry:
                word.reason='正文出现次数已变化，请重新确认'
        if len({word.reading for word in group})>1:
            for word in group:
                if not word.local and not word.reason:
                    word.reason='同字有多种读音'
    return lines,words

def record(word,reading):
    return dict(base=word.base,ordinal=word.ordinal,total=word.total,reading=reading)

def render(text, words, changes, *, preserve_numbers=False, preserve_existing=()):
    """Render edits; preserve_existing supplements rather than rewrites its bases."""
    groups=defaultdict(list)
    for word in words:
        groups[word.base].append(word)
    affected={key[2] for key in changes}|{w.base for w in words if w.local}
    if not affected:
        return text
    replaced=set()
    new_rules=[]
    keep={(e['base'],e['ordinal']):e for e in local_entries(text)}
    for base in sorted(affected):
        group=groups[base]
        if not group:
            continue
        values=[changes.get(word.key,word.raw) for word in group]
        times=[word.tick for word in group]
        # A base that also occurs inside a longer grouped annotation cannot
        # safely receive a global or time-scoped replacement.
        occurrences=sum(len(list(re.finditer(re.escape(base),body,overlapped=True)))
                        for _,body,_ in lyric_rows(text))
        distinct=all(t is not None for t in times) and all(a<b for a,b in zip(times,times[1:]))
        if base in preserve_existing or occurrences!=len(group) or (len(set(values))>1 and not distinct):
            for word,value in zip(group,values):
                if word.key in changes or word.local:
                    keep[(base,word.ordinal)]=record(word,value)
            continue
        replaced.add(base)
        for word in group:
            keep.pop((base,word.ordinal),None)
        starts=[0]+[i for i in range(1,len(values)) if values[i]!=values[i-1]]
        for section,i in enumerate(starts):
            if not values[i]:
                continue
            start=format_tick(times[i]) if i else ''
            end=format_tick(times[starts[section+1]]) if section+1<len(starts) else ''
            rule=base+','+values[i]
            if start or end:
                rule+=','+start
                if end:
                    rule+=','+end
            new_rules.append(rule)
    if replaced:
        lines=[]
        number=0
        for line in unpack(text).split('\n'):
            match=lyrics.RUBY.match(line)
            if match:
                if match[2].split(',',1)[0] in replaced:
                    continue
                if preserve_numbers:
                    number=max(number,int(match[1]))
                else:
                    number+=1
                    line=f'@Ruby{number}='+match[2]
            lines.append(line)
        body='\n'.join(lines)
        trailing=body[len(body.rstrip('\n')):]
        body=body.rstrip('\n')
        text=body+'\n'+'\n'.join(f'@Ruby{number+j}={rule}' for j,rule in enumerate(new_rules,1))+trailing
    return attach(unpack(text),list(keep.values()))

def strip_clock(text):
    """Store time-scoped readings by ordinal before discarding their cue times."""
    rules=collect_rules(text)
    scoped={base for base,options in rules.items() if any(a or b is not None for a,b,_ in options)}
    if not scoped:
        return lyrics.strip_time(text)
    _,words=index_text(text)
    records={(e['base'],e['ordinal']):e for e in local_entries(text)}
    for word in words:
        if word.base in scoped and word.tick is not None:
            records[(word.base,word.ordinal)]=record(word,word.raw)
    return attach(lyrics.strip_time(unpack(text)),list(records.values()))

