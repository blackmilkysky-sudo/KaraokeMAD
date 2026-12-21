"""Position readings and source glosses without splitting libass karaoke syllables."""
from functools import lru_cache

import layout
import hentaigana_font
import readings


@lru_cache(maxsize=32)
def _metrics(name):
    # libass sizes glyphs using the Windows cell height, not unitsPerEm.
    font = hentaigana_font.pil_font(2048) if name == hentaigana_font.FAMILY else layout._find_font(name, 'Regular', 2048)
    if not font:
        return None, 2048
    try:
        from fontTools.ttLib import TTFont
        with TTFont(font.path, fontNumber=getattr(font, 'index', 0), lazy=True) as tt:
            os2 = tt['OS/2']
            height = 2048 * (os2.usWinAscent + os2.usWinDescent) / tt['head'].unitsPerEm
            if height > 0:
                return font, height
    except (ImportError, OSError, KeyError, ValueError):
        pass
    return font, sum(font.getmetrics())


def _normal_width(text, font, height):
    return font.getlength(text)/height if font else sum(.55 if c.isascii() else 1 for c in text)


def main_width(text, font, height):
    """Width in ASS font units, including the bundled per-glyph fallback."""
    if not hentaigana_font.contains(text):
        return _normal_width(text, font, height)
    historic, historic_height = _metrics(hentaigana_font.FAMILY)
    return sum(_normal_width(run, historic, historic_height) if old else _normal_width(run, font, height)
               for old, run in hentaigana_font.shares(text))


def _align_mixed_hangul(surface, reading):
    """Align Hanja runs against Hangul anchors inside a mixed surface (e.g. '愛情을' with '애정을')."""
    runs = list(readings.HAN.finditer(surface))
    if not runs:
        return []
    import re as _re
    pattern = []
    cursor = 0
    for run in runs:
        pattern.extend((_re.escape(surface[cursor:run.start()]), '(.+?)'))
        cursor = run.end()
    pattern.append(_re.escape(surface[cursor:]))
    matched = _re.fullmatch(''.join(pattern), reading)
    if not matched:
        return []
    return [(run.start(), run.end(), label) for run, label in zip(runs, matched.groups())]


def _anchors(guide, text, notes):
    # Align author-provided readings on the original spelling. Move only the
    # boundaries to the displayed tier before font measurement (ASS, Nico, AE).
    projection = getattr(guide, "projection", None)
    if not projection or not projection.count:
        yield from _source_anchors(guide, text, notes)
        return
    if projection.main.strip() != text.strip():
        notes.append(f'第 {guide.row} 行字形与正文不一致，未添加假名')
        return
    shift = (len(text) - len(text.lstrip())) - (len(projection.main) - len(projection.main.lstrip()))
    for start, end, label in _source_anchors(guide, guide.plain, notes):
        left, right = projection.edges[start] + shift, projection.edges[end] + shift
        if 0 <= left < right <= len(text):
            yield left, right, label


def _source_anchors(guide, text, notes):
    """Use explicit word readings as a unit. Separate okurigana / Hangul particles at anchors."""
    reconstructed = ''.join(s.surface for s in guide.spans)
    if reconstructed.strip() != text.strip():
        notes.append(f'第 {guide.row} 行分词与正文不一致，未添加假名')
        return
    start = (len(text)-len(text.lstrip())) - (len(reconstructed)-len(reconstructed.lstrip()))
    for span in guide.spans:
        base, kana = span.surface, span.top_kana
        if getattr(span, "is_gloss", False) and kana:
            yield start, start + len(base), kana
        elif span.is_kanji and kana:
            if readings.HAN.fullmatch(base):
                yield start, start+len(base), kana
            else:
                parts = readings._align(base, kana)
                if not parts and getattr(guide, 'lang', 'ja') == 'ko':
                    parts = _align_mixed_hangul(base, kana)
                if not parts:
                    notes.append(f'第 {guide.row} 行「{base}」注音无法对齐，请复核')
                for a, b, label in parts:
                    yield start+a, start+b, label
        start += len(base)


def positions(guide, text, font_name, size, outline, escape, notes):
    """Yield x, upward offset, size, horizontal scale and kana in ASS coordinates."""
    anchors = list(_anchors(guide, text, notes))
    if not anchors:
        return
    font, height = _metrics(font_name)
    def width(s):
        return main_width(s.translate(escape), font, height)

    total = width(text)
    offsets = {0:0, len(text):total}
    for a,b,_ in anchors:
        for edge in (a,b):
            if edge not in offsets:
                offsets[edge] = width(text[:edge])
    cells = [(960 + (offsets[a]+offsets[b]-total)*size/2,
              (offsets[b]-offsets[a])*size, label) for a,b,label in anchors]
    ruby_size = min(56, max(16, round(size*.53)))
    em = 2048/height
    dy = round((size+ruby_size)*em*.5 + outline + 3)
    for i, (center, cell, label) in enumerate(cells):
        # Let isolated readings extend into nearby kana, never into another ruby.
        left = center-cells[i-1][0] if i else 2*center
        right = cells[i+1][0]-center if i+1<len(cells) else 2*(1920-center)
        room = min(cell + size*em*1.3, left-5, right-5)
        scale = min(100, max(1, int(100*room/max(1, width(label)*ruby_size))))
        if scale < 55:
            notes.append(f'第 {guide.row} 行「{label}」注音较密，请复核')
        yield round(center, 2), dy, ruby_size, scale, label
