"""Opt-in visual substitution of the main lyric tier, never a reading engine.

The draft is always the source of truth. Keep time markers, original kana and
@Ruby/@KMReading offsets in source coordinates. Convert once per whole line,
not per token: small kana and combining marks may straddle a timestamp.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import unicodedata

import regex as re

import lyrics

PREFIX = "@KMMainKana="
KATA = "katakana"
MANYO = "manyogana"
HENTAI = "hentaigana"
# These ae variants change only あ, not the pronunciation or lexical spelling.
HENTAI_A = {HENTAI: "𛀂", "hentaigana-ai": "𛀃", "hentaigana-a": "𛀄", "hentaigana-aku": "𛀅"}
HENTAI_LABELS = dict(zip(HENTAI_A, ("安", "愛", "阿", "惡"), strict=True))
NAMES = {KATA: "片假名", MANYO: "万叶假名风", **dict.fromkeys(HENTAI_A, "变体假名")}
_RULE = re.compile(r"(?m)^@KMMainKana=(" + "|".join(NAMES) + r")[ \t]*\r?$")

# Unicode Kana Supplement/Extended-A code charts & NINJAL's historical kana table:
# https://www.unicode.org/charts/PDF/U1B000.pdf
# https://www.unicode.org/charts/PDF/U1B100.pdf
# https://cid.ninjal.ac.jp/kana/list/
# Stable, representative unvoiced kana only; preserve modern voiced kana,
# small kana and ん in hiragana. This makes no claim about historic spelling.
_HENTAI_KEYS = "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわゐゑを"
_HENTAI_NAMES = "A I U E O KA KI KU KE KO SA SI SU SE SO TA TI TU TE TO NA NI NU NE NO HA HI HU HE HO MA MI MU ME MO YA YU YO RA RI RU RE RO WA WI WE WO"
_HENTAI = {key: unicodedata.lookup(f"HENTAIGANA LETTER {name}-1")
           for key, name in zip(_HENTAI_KEYS, _HENTAI_NAMES.split(), strict=True)}

# Representative phonograms, NOT a normalized historical orthography.
# See NINJAL/Oxford ONCOJ (phonographic vs logographic writing)
# https://oncoj.ninjal.ac.jp/?lang=en ; 橋本進吉「国語音韻の変遷」
# https://www.aozora.gr.jp/cards/000061/files/377_46838.html .
# Individual forms cross-checked against https://art-tags.net/manyo/kana/index.html .
# Prefer stable choices across repeated chorus lines, not random synonyms.
_ROWS = (
    ("あいうえお", "安伊宇衣於"), ("かきくけこ", "加伎久計古"),
    ("さしすせそ", "佐之須世蘇"), ("たちつてと", "多知都天止"),
    ("なにぬねの", "奈爾奴禰乃"), ("はひふへほ", "波比布倍穂"),
    ("まみむめも", "麻美牟米毛"), ("やゆよ", "也由与"),
    ("らりるれろ", "良里流礼呂"), ("わゐゑを", "和井恵乎"),
    ("がぎぐげご", "我義具宜呉"), ("ざじずぜぞ", "謝自受是序"),
    ("だぢづでど", "陀地豆田度"), ("ばびぶべぼ", "婆備夫部菩"),
)
_GLYPHS = {k: v for src, dst in _ROWS for k, v in zip(src, dst, strict=True)}
# き甲/乙: a deliberately tiny illustrative spelling exception for isolated
# つき (月). Never infer lexical history from substrings like うそつき.
# https://japanknowledge.com/introduction/keyword.html?i=843
_MOON = re.compile(r"(?<![\p{L}\p{M}])つき(?![\p{L}\p{M}])")
_KANA = re.compile(r"[ぁ-ゖゝゞ][\u3099\u309a]?")
_SMALL = "ぁぃぅぇぉゃゅょゎ"
_PROTECTED = re.compile(r"https?://\S+|www\.\S+|<[^<>]*>|\{[^{}]*\}|\[[a-zA-Z_][\w-]*:[^\]]*\]", re.I)
_CLOCKS = re.compile(f"(?:{lyrics.TAG.pattern})|(?:{lyrics.WORD_TAG.pattern})")


def mode_of(text: str) -> str:
    rule = _RULE.search(text)
    return rule[1] if rule else ""


def set_mode(text: str, mode: str) -> str:
    """One small LRC directive makes edits, save/reopen, undo and reset lossless."""
    if mode and mode not in NAMES:
        raise ValueError("未知主歌词字形")
    if PREFIX in text:
        text = "\n".join(row for row in text.split("\n") if not _RULE.fullmatch(row))
    if not mode:
        return text
    body = text.rstrip("\n")
    return body + "\n" + PREFIX + mode + text[len(body):]


@dataclass(frozen=True)
class Projection:
    raw: str                      # still timed, with the displayed spelling
    main: str                     # displayed text without time tags
    edges: tuple[int, ...] | range        # source character boundary -> display boundary
    count: int
    fallback: int

    def span(self, start: int, end: int) -> str:
        return self.main[self.edges[start]:self.edges[end]]


@lru_cache(maxsize=512)
def project(raw: str, mode: str) -> Projection:
    plain = lyrics.plain(raw)
    if (mode not in NAMES or raw.lstrip("\ufeff \t").startswith(("@", "#", ";", "//"))
            or lyrics.classify(raw) or not _KANA.search(plain)):
        return Projection(raw, plain, range(len(plain) + 1), 0, 0)

    chars = list(plain)
    protected = {i for m in _PROTECTED.finditer(plain) for i in range(*m.span())}
    special = {m.end() - 1 for m in _MOON.finditer(plain)} if mode == MANYO else set()
    count = fallback = 0
    hentaigana = mode in HENTAI_A
    for match in _KANA.finditer(plain):
        i, end = match.span()
        if i in protected:
            continue
        src = unicodedata.normalize("NFC", match[0])
        # Invalid combining sequences are safer intact than attached to a Han glyph.
        if len(src) != 1:
            continue
        out = chr(ord(src) + 0x60)
        if hentaigana:
            modern = end < len(plain) and plain[end] in _SMALL
            if modern or src not in _HENTAI:
                fallback += 1
                continue
            out = HENTAI_A[mode] if src == "あ" else _HENTAI[src]
        elif mode == MANYO:
            # Keep modern digraphs together (キャ, not 伎ャ). Don't invent
            # ancient equivalents for ん, gemination, 半濁音, etc.
            if src not in _GLYPHS or (end < len(plain) and plain[end] in _SMALL):
                fallback += 1
            else:
                out = "紀" if i in special else _GLYPHS[src]
        chars[i] = out
        if end == i + 2:
            chars[i + 1] = ""
        count += 1

    edges = [0]
    for ch in chars:
        edges.append(edges[-1] + len(ch))
    main = "".join(chars)
    # Reinsert clocks at exactly the original boundaries, including empty pauses.
    if raw != plain and count:
        chunks = []
        last = offset = 0
        for tag in _CLOCKS.finditer(raw):
            stop = offset + tag.start() - last
            chunks.extend((main[edges[offset]:edges[stop]], tag[0]))
            last, offset = tag.end(), stop
        raw = "".join(chunks) + main[edges[offset]:]
    elif count:
        raw = main
    return Projection(raw, main, tuple(edges), count, fallback)



VARIANT_PREFIX = "@KMKanaVariants="


def _variant_fingerprint(rows):
    import hashlib, json
    body = [lyrics.plain(r) for r in rows if r.strip() and not r.lstrip().startswith("@")
            and not lyrics.META.fullmatch(r.strip())]
    return hashlib.sha256(json.dumps(body, ensure_ascii=False).encode("utf8")).hexdigest()


def _variant_rows(rows):
    return [i for i, r in enumerate(rows) if r.strip() and not r.lstrip().startswith("@")
            and not lyrics.META.fullmatch(r.strip())]


def document_choices(text):
    """Choices apply only to the exact plain lyric sequence, never a different draft."""
    import json
    rows = text.splitlines()
    indices = _variant_rows(rows)
    for row in rows:
        if not row.startswith(VARIANT_PREFIX) or len(row) > 262144:
            continue
        try:
            digest, choices = json.loads(row[len(VARIANT_PREFIX):])
            if digest != _variant_fingerprint(rows) or not isinstance(choices, list):
                continue
            result = {}
            for item in choices:
                if not isinstance(item, list) or len(item) != 4:
                    continue
                index, offset, kana, glyph = item
                if type(index) is int and 0 <= index < len(indices) and type(offset) is int:
                    result.setdefault(indices[index], {})[offset] = (kana, glyph)
            return result
        except (ValueError, TypeError, RecursionError):
            continue
    return {}


def choose_variant(text, row, offset, glyph):
    import json
    from kana_variants import candidates
    rows = text.splitlines()
    indices = _variant_rows(rows)
    if row not in indices:
        raise ValueError("不是可编辑歌词行")
    plain = lyrics.plain(rows[row])
    if not 0 <= offset < len(plain) or (glyph and glyph not in candidates(plain[offset])):
        raise ValueError("字形候选不匹配")
    previous = document_choices(text)
    choices = previous.setdefault(row, {})
    if glyph:
        if not variant_options(rows[row], mode_of(text), offset):
            raise ValueError("当前音节未转换")
        choices[offset] = (plain[offset], glyph)
    else:
        choices.pop(offset, None)
    items = [(i, offset, *spec) for i, n in enumerate(indices)
             for offset, spec in sorted(previous.get(n, {}).items())]
    body = "\n".join(r for r in rows if not r.startswith(VARIANT_PREFIX)).rstrip("\n")
    if not items:
        return body + "\n"
    return body + "\n" + VARIANT_PREFIX + json.dumps(
        [_variant_fingerprint(rows), items], ensure_ascii=False, separators=(",", ":")) + "\n"


def project_row(raw, mode, choices=None):
    if choices and mode in HENTAI_A:
        from kana_variants import project_variants
        return project_variants(raw, mode, choices)
    return project(raw, mode)


def variant_options(raw, mode, offset):
    from kana_variants import candidates, project_variants
    if mode not in HENTAI_A:
        return ()
    plain = lyrics.plain(raw)
    glyphs = candidates(plain[offset]) if 0 <= offset < len(plain) else ()
    if not glyphs:
        return ()
    base = project(raw, mode)
    test = next((g for g in glyphs if g != base.span(offset, offset + 1)), None)
    return glyphs if test and project_variants(raw, mode, {offset: (plain[offset], test)}) != base else ()


def export_main(text: str) -> str:
    """Flatten a copy for external players; no proprietary or stale reading rules."""
    mode = mode_of(text)
    choices = document_choices(text)
    return "\n".join(project_row(line, mode, choices.get(i)).raw for i, line in enumerate(text.split("\n"))
                     if not (line.lstrip().startswith((PREFIX, VARIANT_PREFIX, "@KMReading="))
                             or lyrics.RUBY.match(line.lstrip())))


def nico_tags(text: str, notes: list[str]) -> str:
    """N3 sees flattened lyrics, not our source/appearance distinction.

    Translate a rule's base only if it still addresses the exact same sites.
    E.g. コーヒー must not pick up a second coffee label from converted こーひー.
    """
    mode = mode_of(text)
    rows = text.splitlines()
    tags = [r for r in rows if r.startswith("@") and not r.startswith(("@KMReading=", PREFIX, VARIANT_PREFIX))]
    if not mode or not any(lyrics.RUBY.match(r) for r in tags):
        return "\n".join(tags)
    choices = document_choices(text)
    lines = [(lyrics.plain(row), project_row(row, mode, choices.get(i))) for i, row in enumerate(rows)
             if not row.lstrip().startswith("@") and not lyrics.META.fullmatch(row)]

    @lru_cache(maxsize=None)
    def unique_target(base: str) -> str | None:
        # Compare individual locations rather than counts: one occurrence can
        # disappear at the same time a new one is synthesized elsewhere.
        targets = set()
        sites = set()
        for idx, (original, view) in enumerate(lines):
            for m in re.finditer(re.escape(base), original, overlapped=True):
                sites.add((idx, view.edges[m.start()]))
                targets.add(view.span(*m.span()))
        if len(targets) > 1:
            return None
        new_base = next(iter(targets), base)
        if not new_base:
            return None
        visible = {(idx, m.start()) for idx, (_, view) in enumerate(lines)
                   for m in re.finditer(re.escape(new_base), view.main, overlapped=True)}
        return new_base if sites == visible else None

    out = []
    for tag in tags:
        rule = lyrics.RUBY.match(tag)
        if rule and "," in rule[2]:
            base, rest = rule[2].split(",", 1)
            if base:
                mapped = unique_target(base)
                if mapped is None:
                    notes.append(f"NicoKara 的「{base}」注音在改写后有歧义，仅在外部工程中略过，请复核")
                    continue
                tag = tag[:rule.start(2)] + mapped + "," + rest
        out.append(tag)
    return "\n".join(out)
