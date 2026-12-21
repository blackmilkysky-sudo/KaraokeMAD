"""Offline, word-level readings for RhythmicaLyrics files."""
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
import sys
import unicodedata

from lyrics import CREDIT, META, RUBY, TAG, plain, re

sys.path.insert(0, str(Path(__file__).with_name('vendor')))

HAN = re.compile(r'(?:[\p{Han}々〆]\p{Variation_Selector}*)+')
KANA = re.compile(r'[\p{Hiragana}\p{Katakana}ー]+')
HANGUL = re.compile(r'[\uAC00-\uD7A3]+')
RUBY_VAL = re.compile(r'[\p{Hiragana}\p{Katakana}ー\uAC00-\uD7A3]+')
KANA_HEADER = re.compile(r'^\s*\[kana:', re.I)
KANA_OR_HAN = re.compile(r'[\p{Hiragana}\p{Katakana}ー々〆\p{Han}\p{Variation_Selector}]+')
NEWLINE = re.compile(r'\r\n|\n|\r')


@lru_cache(maxsize=1)
def _tokenizer():
    from janome.tokenizer import Tokenizer
    return Tokenizer()


@lru_cache(maxsize=1)
def _converter():
    from pykakasi import kakasi
    return kakasi()


def _hiragana(text):
    normalized = unicodedata.normalize('NFKC', text)
    return ''.join(chr(ord(char) - 96) if 'ァ' <= char <= 'ヶ' else char
                   for char in normalized)


@lru_cache(maxsize=4096)
def _fallback(text):
    reading = ''.join(part['hira'] for part in _converter().convert(text))
    return _hiragana(reading)


def _romanize(text):
    return ''.join(part['hepburn'] for part in _converter().convert(text))


def _romanized_field(field):
    """Keep relative timing tags in the same order and preserve their values."""
    tags = list(TAG.finditer(field))
    reading = TAG.sub('', field)
    if not KANA.fullmatch(_hiragana(reading)):
        return field
    kana = _hiragana(reading)
    romanized = _romanize(kana)
    if not tags:
        return romanized

    result = []
    previous = 0
    removed = 0
    for stamp in tags:
        # An explicit tag occasionally cuts across a contracted mora. Attach it
        # at the shared prefix of the full reading and the converted prefix.
        prefix = _hiragana(reading[:stamp.start() - removed])
        converted_prefix = _romanize(prefix)
        offset = 0
        for left, right in zip(converted_prefix, romanized):
            if left != right:
                break
            offset += 1
        offset = max(offset, previous)
        result.extend((romanized[previous:offset], stamp[0]))
        previous = offset
        removed += len(stamp[0])
    result.append(romanized[previous:])
    return ''.join(result)


def _align(surface, reading):
    """Align kana anchors and return the pronunciations for the Han runs."""
    runs = list(HAN.finditer(surface))
    pattern = []
    cursor = 0
    for run in runs:
        pattern.extend((re.escape(_hiragana(surface[cursor:run.start()])), '(.+?)'))
        cursor = run.end()
    pattern.append(re.escape(_hiragana(surface[cursor:])))
    matched = re.fullmatch(''.join(pattern), reading)
    if not matched:
        return []

    # Trailing and leading kana are anchored. For internal anchors, accept
    # just one split of the reading into Han runs.
    groups = matched.groups()
    for left, right in zip(runs, runs[1:]):
        anchor = _hiragana(surface[left.end():right.start()])
        if anchor and reading.count(anchor) > 1:
            return []
    return [(run.start(), run.end(), kana) for run, kana in zip(runs, groups)]


def _segments(text, warning):
    """Yield local spans and kana readings, using a Japanese dictionary."""
    for fragment in KANA_OR_HAN.finditer(text):
        if not HAN.search(fragment[0]):
            continue
        offset = fragment.start()
        for token in _tokenizer().tokenize(fragment[0]):
            surface = token.surface
            if HAN.search(surface):
                reading = _hiragana(token.reading or '')
                unknown = not KANA.fullmatch(reading)
                if unknown:
                    reading = _fallback(surface)
                parts = _align(surface, reading) if KANA.fullmatch(reading) else []
                if parts:
                    if unknown or token.part_of_speech.startswith('名詞,固有名詞,人名'):
                        warning(f'「{surface}」的读音请核对。')
                    for start, end, kana in parts:
                        yield offset + start, offset + end, kana
                else:
                    warning(f'「{surface}」无法可靠分离汉字读音，请手动标注。')
            offset += len(surface)


def _candidates(body, overrides, warning):
    cursor = 0
    for hit in overrides.finditer(body) if overrides else ():
        for start, end, reading in _segments(body[cursor:hit.start()], warning):
            yield cursor + start, cursor + end, reading
        yield hit.start(), hit.end(), None
        cursor = hit.end()
    for start, end, reading in _segments(body[cursor:], warning):
        yield cursor + start, cursor + end, reading


def _spans(base, bodies):
    pattern = re.compile(re.escape(base))
    return frozenset((row, match.start(), match.end())
                     for row, body in enumerate(bodies)
                     for match in pattern.finditer(body, overlapped=True))


def _characters(spans):
    return {(row, point) for row, start, end in spans for point in range(start, end)}


def _clean_overrides(overrides, warning, *, lang='ja'):
    cleaned = {}
    for base, reading in (overrides or {}).items():
        if not isinstance(base, str) or not isinstance(reading, str):
            warning('自定义读音需要使用文字。')
            continue
        base = base.strip()
        raw_r = reading.strip()
        if not HAN.fullmatch(base):
            warning(f'「{base}」的自定义项需要汉字词和读音。')
            continue
        if lang == 'ko':
            if HANGUL.fullmatch(raw_r):
                cleaned[base] = raw_r
            elif KANA.fullmatch(_hiragana(raw_r)):
                continue  # Ignore Japanese-only entries silently during Korean annotation
            else:
                warning(f'「{base}」的自定义项需要汉字词和谚文/假名读音。')
            continue
        r_hira = _hiragana(raw_r)
        if KANA.fullmatch(r_hira):
            cleaned[base] = r_hira
        elif HANGUL.fullmatch(raw_r):
            continue  # Ignore Korean-only entries silently during Japanese annotation
        else:
            warning(f'「{base}」的自定义项需要汉字词和假名读音。')
            continue
    return cleaned


def embedded_readings(headers, bodies, warn):
    """Match counted [kana:] units only when the complete Han sequence aligns."""
    if not headers:
        return {}
    stream = re.sub(r'\(\d+,\d+\)', '', headers[0].strip()[6:-1])
    tokens = re.findall(r'([1-9])([^\d]*)', stream)
    positions = [(row,m.start()) for row,line in enumerate(bodies)
                 for m in re.finditer(r'[\p{Han}々〆]',line)]
    if (len(headers)!=1 or not tokens or ''.join(n+s for n,s in tokens)!=stream
            or any(s and not KANA.fullmatch(s) for _,s in tokens)
            or sum(int(n) for n,_ in tokens)!=len(positions)):
        warn('原文件 [kana:] 与当前歌词汉字数或格式不匹配，已改用本地词典。')
        return {}
    units=[]
    cursor=0
    for n,reading in tokens:
        row,start=positions[cursor]
        cursor+=int(n)
        if positions[cursor-1]!=(row,start+int(n)-1):
            warn('原文件 [kana:] 的注音跨越不连续汉字，已改用本地词典。')
            return {}
        if reading:
            units.append((row,start,start+int(n),_hiragana(reading)))
    # Prefer the source units. Expand only readings with conflicting contexts
    # to a whole word, for example 日 in 毎日 and 日時計.
    readings=defaultdict(set)
    for row,start,end,reading in units:
        readings[bodies[row][start:end]].add(reading)
    groups=[]
    for row,start,end,reading in units:
        if not groups or groups[-1][-1][0]!=row or groups[-1][-1][2]!=start:
            groups.append([])
        groups[-1].append((row,start,end,reading))
    evidence=defaultdict(lambda:defaultdict(set))
    for group in groups:
        if any(len(readings[bodies[row][start:end]])>1 for row,start,end,_ in group):
            row,start,_,_=group[0]
            end=group[-1][2]
            group=[(row,start,end,''.join(unit[3] for unit in group))]
        for row,start,end,reading in group:
            evidence[bodies[row][start:end]][reading].add((row,start,end))
    return evidence


def _annotate_korean(text: str, mode: str, overrides, pieces, separators, bodies, manual, number, warn):
    """Annotate Korean Hanja-Hangul mixed lyrics with Hangul (above Hanja) or Korean Revised Romanization."""
    import korean_lang

    ko_ov = _clean_overrides(overrides, warn, lang='ko')
    # If mode == 'romaji', also romanize any existing Hangul @Ruby entries in place
    if mode == 'romaji':
        for index, line in enumerate(pieces):
            original = line.removeprefix('\ufeff') if index == 0 else line
            match = RUBY.match(original)
            if not match:
                continue
            fields = match[2].split(',')
            if len(fields) >= 2 and fields[1] and korean_lang.has_hangul(TAG.sub('', fields[1])):
                fields[1] = korean_lang.romanize_korean(TAG.sub('', fields[1]))
                start = len(line) - len(original) + match.start(2)
                pieces[index] = line[:start] + ','.join(fields)

    output = ''.join(piece + separator for piece, separator in zip(pieces, separators)) + pieces[-1]
    protected = _characters(span for base in manual for span in _spans(base, bodies))
    evidence = defaultdict(lambda: defaultdict(set))

    for row, body in enumerate(bodies):
        for s, e, surf, rd in korean_lang.extract_hanja_ruby_spans(body, overrides=ko_ov):
            if all((row, pos) in protected for pos in range(s, e)):
                continue
            if not rd:
                warn(f'「{surf}」未查到韩语汉字读音，请手动标注。')
                continue
            evidence[surf][rd].add((row, s, e))

    generated = []
    for base in sorted(evidence, key=len, reverse=True):
        if base in manual:
            continue
        choices = evidence[base]
        spans = _spans(base, bodies)
        positions = _characters(spans)
        covered = positions & protected
        if covered == positions:
            continue
        if covered:
            warn(f'「{base}」与已有注音重叠，已跳过。')
            continue
        if len(choices) != 1:
            warn(f'「{base}」有多种读音，请按出现位置核对。')
            continue
        rd, recognized = next(iter(choices.items()))
        if recognized != spans:
            warn(f'「{base}」在其他位置属于不同词组，已跳过。')
            continue
        val = korean_lang.romanize_korean(rd) if mode == 'romaji' else rd
        number += 1
        generated.append(f'@Ruby{number}={base},{val}')
        protected.update(positions)

    if generated:
        newline = separators[-1] if separators else '\n'
        trailing = re.search(r'(?:\r\n|\r|\n)+\Z', output)
        end = trailing.start() if trailing else len(output)
        suffix = trailing[0] if trailing else ''
        output = output[:end] + newline + newline.join(generated) + suffix
    return output


def annotate(text: str, mode='kana', overrides=None, *, lang='auto') -> tuple[str, list[str]]:
    """Use shared rules for uniform readings and individual readings for conflicts.
    Supports Japanese (kana/romaji) and Korean Hanja-Hangul mixed text (Hangul ruby / Revised Romanization).
    """
    if mode not in ('kana', 'romaji'):
        raise ValueError('注音模式必须为 kana 或 romaji。')

    eff_lang = lang
    if eff_lang == 'auto':
        import korean_lang
        if korean_lang.has_hangul(text):
            # Only treat as Korean when Hangul is present and dominant over Japanese Kana
            n_hangul = len(korean_lang.HANGUL_SYL_RE.findall(text))
            n_kana = len(re.findall(r'[\p{Hiragana}\p{Katakana}]', text))
            eff_lang = 'ko' if n_hangul >= n_kana else 'ja'
        else:
            eff_lang = 'ja'

    warnings = {}
    def warn(message):
        warnings.setdefault(message, None)
    manual = set()
    number = 0
    pieces = NEWLINE.split(text)
    separators = NEWLINE.findall(text)
    bodies = []
    headers = []
    for index, line in enumerate(pieces):
        original = line.removeprefix('\ufeff') if index == 0 else line
        match = RUBY.match(original)
        if match:
            number = max(number, int(match[1]))
            fields = match[2].split(',')
            if fields[0]:
                manual.add(fields[0])
            if len(fields) < 2 or not all(fields[:2]):
                warn(f'第 {index + 1} 行的 Ruby 条目不完整，已保留。')
            elif mode == 'romaji' and eff_lang == 'ja':
                fields[1] = _romanized_field(fields[1])
                start = len(line) - len(original) + match.start(2)
                pieces[index] = line[:start] + ','.join(fields)
            continue

        body = plain(original)
        if KANA_HEADER.match(body):
            headers.append(body)
        elif body.strip() and not body.lstrip().startswith('@') and not META.fullmatch(body):
            bodies.append(body)

    if eff_lang == 'ko':
        output = _annotate_korean(text, mode, overrides, pieces, separators, bodies, manual, number, warn)
        return output, list(warnings)
    if eff_lang in ('zh', 'en'):
        output = ''.join(piece + separator for piece, separator in zip(pieces, separators)) + pieces[-1]
        if eff_lang == 'zh' and mode == 'romaji':
            import multilang_align as mla
            generated = []
            seen = set(manual)
            for body in bodies:
                for ch in body:
                    if HAN.fullmatch(ch) and ch not in seen:
                        py = mla.zh_char_to_pinyin(ch)
                        if py:
                            seen.add(ch)
                            number += 1
                            generated.append(f'@Ruby{number}={ch},{py}')
            if generated:
                newline = separators[-1] if separators else '\n'
                trailing = re.search(r'(?:\r\n|\r|\n)+\Z', output)
                end = trailing.start() if trailing else len(output)
                suffix = trailing[0] if trailing else ''
                output = output[:end] + newline + newline.join(generated) + suffix
        return output, list(warnings)

    output = ''.join(piece + separator for piece, separator in zip(pieces, separators)) + pieces[-1]
    embedded=embedded_readings(headers,bodies,warn)
    overrides = _clean_overrides(overrides, warn, lang='ja')
    override_order = sorted(overrides, key=len, reverse=True)
    override_pattern = re.compile('|'.join(map(re.escape, override_order))) if overrides else None
    protected = _characters(span for base in manual for span in _spans(base, bodies))
    generated = []
    individual = {}
    def remember_variants(base, choices, spans):
        if len(choices)<2 or set().union(*choices.values()) != spans:
            return
        if sum(len(items) for items in choices.values())!=len(spans):
            return
        for kana,items in choices.items():
            for row,start,_ in items:
                individual[row,start,base]=_romanize(kana) if mode=='romaji' else kana
    for base in sorted(embedded,key=len,reverse=True):
        choices=embedded[base]
        spans=_spans(base,bodies)
        positions=_characters(spans)
        if positions & protected or any(word in base or base in word for word in overrides):
            continue
        if len(choices)!=1 or next(iter(choices.values()))!=spans:
            warn(f'「{base}」的原注音有多种上下文，请核对。')
            remember_variants(base,choices,spans)
            for ranges in choices.values():
                protected.update(_characters(ranges))
            continue
        reading=next(iter(choices))
        number+=1
        generated.append(f'@Ruby{number}={base},{_romanize(reading) if mode=="romaji" else reading}')
        protected.update(positions)
    evidence = defaultdict(lambda: defaultdict(set))
    for row, body in enumerate(bodies):
        han_positions = _characters((row, match.start(), match.end())
                                    for match in HAN.finditer(body))
        if han_positions <= protected:
            continue
        credit = CREDIT.match(body.lstrip())
        credit_end = len(body) - len(body.lstrip()) + credit.end() if credit else len(body)
        for start, end, reading in _candidates(body, override_pattern, warn):
            if all((row,pos) in protected for pos in range(start,end)):
                continue
            base = body[start:end]
            if reading and start >= credit_end:
                warn(f'「{body[credit_end:].strip()}」是署名，请核对读音。')
            evidence[base][reading or overrides[base]].add((row, start, end))

    for base in dict.fromkeys(override_order + list(evidence)):
        if base in manual or base not in evidence:
            continue
        readings = evidence[base]
        spans = _spans(base, bodies)
        positions = _characters(spans)
        covered = positions & protected
        if covered == positions:
            continue
        if covered:
            warn(f'「{base}」与已有注音重叠，已跳过。')
            continue
        if len(readings) != 1:
            warn(f'「{base}」有多种读音，请按出现位置核对。')
            remember_variants(base,readings,spans)
            continue
        reading, recognized = next(iter(readings.items()))
        if recognized != spans:
            warn(f'「{base}」在其他位置属于不同词组，已跳过。')
            continue
        if mode == 'romaji':
            reading = _romanize(reading)
        number += 1
        generated.append(f'@Ruby{number}={base},{reading}')
        protected.update(positions)

    if generated:
        newline = separators[-1] if separators else '\n'
        trailing = re.search(r'(?:\r\n|\r|\n)+\Z', output)
        end = trailing.start() if trailing else len(output)
        suffix = trailing[0] if trailing else ''
        output = output[:end] + newline + newline.join(generated) + suffix
    if individual:
        import ruby_positions as rp
        # Include compound units in tokenization without adding a global reading.
        bases={base for _,_,base in individual}
        lines,words=rp.index_text(output,extra_bases=bases)
        rows=list(lines)
        changes={(rows[row],offset,base):reading for (row,offset,base),reading in individual.items()}
        updates={w.key:changes[w.key] for w in words if w.key in changes and not w.local}
        output=rp.render(output,words,updates)
    return output, list(warnings)
