"""Simultaneous Dual-Ruby (上平假名 + 中正文 + 下罗马音) parser, renderer data model, and multi-format exporter."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

import korean_lang
import lyrics
import loanword_ruby
import main_kana
import readings
import ruby_positions as rp

TIME_TAG_RE = re.compile(r"\[(\d+):(\d+)[.:](\d+)\]")


@dataclass
class DualSpan:
    surface: str
    top_kana: str
    bottom_romaji: str
    is_kanji: bool
    is_override: bool = False
    offset: int = 0
    is_gloss: bool = False
    display: str | None = None  # only the middle tier; surface remains the editable key

    @property
    def main(self) -> str:
        return self.surface if self.display is None else self.display

    @property
    def spoken(self) -> str:
        # A Latin source spelling sits above the word but is never sung.
        if not self.is_gloss and (self.is_kanji or self.is_override) and self.top_kana:
            return self.top_kana
        return self.surface


@dataclass
class DualLine:
    row: int
    raw: str
    plain: str
    start_sec: float | None
    end_sec: float | None
    spans: list[DualSpan]
    lang: str = "ja"
    projection: main_kana.Projection | None = None

    @property
    def main(self) -> str:
        return self.projection.main if self.projection else self.plain

    @property
    def full_kana(self) -> str:
        return "".join(s.spoken for s in self.spans)

    @property
    def full_romaji(self) -> str:
        plain = "".join(s.surface for s in self.spans)
        if not plain.strip():
            return ""
        if self.lang == "ko":
            return korean_lang.romanize_korean(self.full_kana)
        if self.lang == "zh":
            import multilang_align as mla
            resolved_parts = []
            for s in self.spans:
                if not s.is_gloss and (s.is_override or s.is_kanji) and s.top_kana and re.fullmatch(r"[A-Za-z0-9'’\- ]+", s.top_kana):
                    resolved_parts.append(s.top_kana.strip())
                else:
                    r = mla.romanize_chinese(s.surface)
                    if r:
                        resolved_parts.append(r)
            return re.sub(r"\s+", " ", " ".join(resolved_parts)).strip()
        if self.lang == "en":
            return re.sub(r"\s+", " ", plain).strip()
        span_ranges: list[tuple[int, int, str]] = []
        pos = 0
        for s in self.spans:
            end = pos + len(s.surface)
            if s.is_gloss:
                # A single label may cover several Janome tokens, e.g.
                # アイス / コーヒー. Preserve their usual romaji word breaks.
                span_ranges.extend((i, i + 1, ch) for i, ch in enumerate(s.surface, pos))
            else:
                span_ranges.append((pos, end, s.spoken))
            pos = end

        groups: list[str] = []
        consumed: set[int] = set()
        tokenizer = readings._tokenizer()
        for m in re.finditer(r"\S+", plain):
            w0 = m.start()
            toks = list(tokenizer.tokenize(m.group(0)))
            tpos = w0
            chunk_groups: list[tuple[str, str]] = []
            for tok in toks:
                tsurf = tok.surface
                tb0, tb1 = tpos, tpos + len(tsurf)
                tpos = tb1
                pos_parts = (tok.part_of_speech or "").split(",")
                pos_main = pos_parts[0] if pos_parts else ""
                pos_sub = pos_parts[1] if len(pos_parts) > 1 else ""

                k_parts: list[str] = []
                for idx, (a, _b, unit) in enumerate(span_ranges):
                    if idx not in consumed and tb0 <= a < tb1:
                        consumed.add(idx)
                        k_parts.append(unit)
                if not k_parts:
                    continue
                kana_str = "".join(k_parts)

                should_merge = False
                if chunk_groups:
                    prev_k, prev_pos = chunk_groups[-1]
                    prev_h = readings._hiragana(prev_k)
                    curr_h = readings._hiragana(kana_str)
                    if prev_h.endswith("っ"):
                        should_merge = True
                    elif pos_main == "助動詞" and prev_pos in ("動詞", "形容詞", "助動詞"):
                        should_merge = True
                    elif pos_main == "動詞" and pos_sub == "接尾" and prev_pos in ("動詞", "形容詞", "助動詞"):
                        should_merge = True
                    elif pos_main == "助詞" and curr_h in ("て", "で") and prev_pos in ("動詞", "形容詞", "助動詞"):
                        should_merge = True

                if should_merge:
                    prev_k, _ = chunk_groups[-1]
                    chunk_groups[-1] = (prev_k + kana_str, pos_main)
                else:
                    chunk_groups.append((kana_str, pos_main))

            for k_str, _ in chunk_groups:
                r = _format_romaji_word(k_str)
                if r:
                    groups.append(r)

        if groups:
            return " ".join(groups)
        parts = [s.bottom_romaji.strip() for s in self.spans if s.bottom_romaji.strip()]
        return " ".join(parts)


def _format_romaji_word(kana_or_text: str, lang: str = "ja") -> str:
    if not kana_or_text or not kana_or_text.strip():
        return ""
    if re.fullmatch(r"[\s\W_]+", kana_or_text):
        return ""
    if re.fullmatch(r"[A-Za-z0-9'’\-]+", kana_or_text.strip()):
        return kana_or_text.strip()
    if lang == "ko" or korean_lang.has_hangul(kana_or_text):
        return korean_lang.romanize_korean(kana_or_text)
    if lang == "zh":
        import multilang_align as mla
        return mla.romanize_chinese(kana_or_text)
    hira = readings._hiragana(kana_or_text)
    rom = readings._romanize(hira).strip()
    return rom


def _line_time_bounds(raw_line: str) -> tuple[float | None, float | None]:
    tags = list(TIME_TAG_RE.finditer(raw_line))
    if not tags:
        return None, None
    vals = [int(m.group(1)) * 60 + int(m.group(2)) + float("0." + m.group(3)) for m in tags]
    start = vals[0]
    end = vals[-1] if len(vals) >= 2 and vals[-1] > start else None
    return round(start, 3), (round(end, 3) if end is not None else None)


def _tokenize_korean_chunk(chunk: str, base_offset: int) -> list[DualSpan]:
    """Tokenize a Korean (Hangul / Hanja-Hangul mixed / embedded English) chunk into DualSpans."""
    spans: list[DualSpan] = []
    pos = 0
    for m in re.finditer(r"[\u4E00-\u9FFF\u3400-\u4DBF\uF900-\uFAFF々]+|[\uAC00-\uD7A3]+|[A-Za-z0-9'’\-]+|\s+|[^\s\u4E00-\u9FFF\u3400-\u4DBF\uF900-\uFAFF々\uAC00-\uD7A3A-Za-z0-9]+", chunk):
        surf = m.group(0)
        off = base_offset + m.start()
        if korean_lang.has_hanja(surf):
            rd = korean_lang.hanja_run_to_hangul(surf)
            valid_rd = rd if (rd and all(korean_lang.is_hangul_syllable(c) for c in rd)) else ""
            spans.append(
                DualSpan(
                    surface=surf,
                    top_kana=valid_rd,
                    bottom_romaji=korean_lang.romanize_korean(valid_rd) if valid_rd else "",
                    is_kanji=True,
                    offset=off,
                )
            )
        elif korean_lang.has_hangul(surf):
            spans.append(
                DualSpan(
                    surface=surf,
                    top_kana="",
                    bottom_romaji=korean_lang.romanize_hangul_word(surf),
                    is_kanji=False,
                    offset=off,
                )
            )
        elif surf.isspace():
            spans.append(DualSpan(surf, "", "", False, offset=off))
        else:
            spans.append(
                DualSpan(
                    surface=surf,
                    top_kana="",
                    bottom_romaji=surf.strip() if re.fullmatch(r"[A-Za-z0-9'’\-]+", surf) else "",
                    is_kanji=False,
                    offset=off,
                )
            )
        pos = m.end()
    return spans


def _tokenize_zh_or_en_chunk(chunk: str, base_offset: int, line_lang: str) -> list[DualSpan]:
    import multilang_align as mla
    spans: list[DualSpan] = []
    pattern = r"[\u4E00-\u9FFF\u3400-\u4DBF]|[A-Za-z0-9'’\-]+|\s+|[^\s\u4E00-\u9FFF\u3400-\u4DBFA-Za-z0-9]+"
    for m in re.finditer(pattern, chunk):
        surf = m.group(0)
        off = base_offset + m.start()
        if surf.isspace():
            spans.append(DualSpan(surf, "", "", False, offset=off))
        elif line_lang == "zh" and len(surf) == 1 and readings.HAN.fullmatch(surf):
            spans.append(
                DualSpan(
                    surface=surf,
                    top_kana="",
                    bottom_romaji=mla.zh_char_to_pinyin(surf),
                    is_kanji=False,
                    offset=off,
                )
            )
        else:
            spans.append(
                DualSpan(
                    surface=surf,
                    top_kana="",
                    bottom_romaji=surf.strip() if re.fullmatch(r"[A-Za-z0-9'’\-]+", surf) else "",
                    is_kanji=False,
                    offset=off,
                )
            )
    return spans


_ZH_HINT_RE = re.compile(r"[的了你这那们吗呢吧啊她它着给没把被让很都会说还么爱梦风里过这为与从]")


def build_dual_ruby(text: str, show_kana_on_kana: bool = False, *, lang: str = "auto") -> list[DualLine]:
    """Parse any LRC/TXT draft (including @Ruby overrides) into 3-tier DualLine objects.
    Supports Japanese (Kanji->Hiragana + Hepburn), Korean (Hanja->Hangul + Revised Romanization),
    Chinese (Pinyin), and English cleanly.
    """
    import multilang_align as mla

    doc_lang = mla.detect_language(text) if lang == "auto" else lang
    # For pure-Han text without Hangul or Kana in auto mode:
    # keep Japanese Kanji-only phrases (e.g. '青空', '夢見鳥') as 'ja' unless Chinese indicators appear.
    if lang == "auto" and doc_lang == "zh":
        if re.search(r"@Ruby\d+=[^,\n]+,[\uAC00-\uD7A3]", text):
            doc_lang = "ko"
        elif re.search(r"@Ruby\d+=[^,\n]+,[\u3040-\u309F\u30A0-\u30FF]", text) or not _ZH_HINT_RE.search(text):
            doc_lang = "ja"

    lines_map, words = rp.index_text(text)
    override_by_row: dict[int, list[tuple[int, int, str]]] = {}
    for w in words:
        if w.reading and (readings.HAN.search(w.base) or w.local or w.raw):
            rd_val = w.reading if korean_lang.has_hangul(w.reading) else readings._hiragana(w.reading)
            override_by_row.setdefault(w.row, []).append((w.offset, w.offset + len(w.base), rd_val))

    raw_rows = text.splitlines()
    script = main_kana.mode_of(text)
    choices = main_kana.document_choices(text)
    result: list[DualLine] = []

    for row_idx, raw_line in enumerate(raw_rows, 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("@") or stripped.startswith(rp.LOCAL) or "[kana:" in stripped.lower():
            continue
        plain_line = lyrics.plain(raw_line)
        if not plain_line.strip() or lyrics.META.fullmatch(plain_line.strip()):
            continue

        line_lang = mla.detect_line_language(plain_line, doc_lang)
        start_s, end_s = _line_time_bounds(raw_line)
        overrides = sorted(override_by_row.get(row_idx, ()))
        spans: list[DualSpan] = []

        # Walk plain_line respecting explicit @Ruby spans first, then language-appropriate tokenizer
        cursor = 0
        ov_idx = 0
        n = len(plain_line)
        while cursor < n:
            if ov_idx < len(overrides) and overrides[ov_idx][0] == cursor:
                s0, s1, kana = overrides[ov_idx]
                ov_idx += 1
                surf = plain_line[s0:s1]
                gloss = loanword_ruby.is_gloss(surf, kana)
                spans.append(
                    DualSpan(
                        surface=surf,
                        top_kana=kana,
                        bottom_romaji=_format_romaji_word(surf) if gloss else _format_romaji_word(kana, lang=line_lang),
                        is_gloss=gloss,
                        is_kanji=bool(readings.HAN.search(surf)),
                        is_override=True,
                        offset=s0,
                    )
                )
                cursor = s1
                continue

            next_ov = overrides[ov_idx][0] if ov_idx < len(overrides) else n
            chunk = plain_line[cursor:next_ov]
            if not chunk:
                cursor += 1
                continue

            if line_lang == "ko":
                spans.extend(_tokenize_korean_chunk(chunk, cursor))
                cursor = next_ov
                continue
            if line_lang in ("zh", "en"):
                spans.extend(_tokenize_zh_or_en_chunk(chunk, cursor, line_lang))
                cursor = next_ov
                continue

            # Janome strips whitespace on either side of a chunk split by @Ruby.
            # Preserve it so the measured text positions match the timed line.
            lead = len(chunk) - len(chunk.lstrip())
            if lead:
                spans.append(DualSpan(chunk[:lead], '', '', False, offset=cursor))
            chunk_body = chunk[lead:].rstrip()
            tok_pos = cursor + lead
            for tok in readings._tokenizer().tokenize(chunk_body) if chunk_body else ():
                surf = tok.surface
                if not surf:
                    continue
                found_at = plain_line.find(surf, tok_pos, next_ov)
                tok_off = found_at if found_at >= 0 else tok_pos
                if tok_off > tok_pos:
                    gap = plain_line[tok_pos:tok_off]
                    spans.append(DualSpan(gap, '', '', False, offset=tok_pos))
                has_han = bool(readings.HAN.search(surf))
                if has_han:
                    rk = readings._hiragana(tok.reading or "")
                    if not readings.KANA.fullmatch(rk):
                        rk = readings._fallback(surf)
                    # Split mixed kanji+okurigana cleanly when possible
                    parts = readings._align(surf, rk) if readings.KANA.fullmatch(rk) else []
                    if parts:
                        p_cur = 0
                        for a, b, sub_k in parts:
                            if a > p_cur:
                                oku = surf[p_cur:a]
                                spans.append(
                                    DualSpan(
                                        surface=oku,
                                        top_kana=readings._hiragana(oku) if show_kana_on_kana else "",
                                        bottom_romaji=_format_romaji_word(oku),
                                        is_kanji=False,
                                        offset=tok_off + p_cur,
                                    )
                                )
                            kan = surf[a:b]
                            spans.append(
                                DualSpan(
                                    surface=kan,
                                    top_kana=sub_k,
                                    bottom_romaji=_format_romaji_word(sub_k),
                                    is_kanji=True,
                                    offset=tok_off + a,
                                )
                            )
                            p_cur = b
                        if p_cur < len(surf):
                            tail = surf[p_cur:]
                            spans.append(
                                DualSpan(
                                    surface=tail,
                                    top_kana=readings._hiragana(tail) if show_kana_on_kana else "",
                                    bottom_romaji=_format_romaji_word(tail),
                                    is_kanji=False,
                                    offset=tok_off + p_cur,
                                )
                            )
                    else:
                        spans.append(
                            DualSpan(
                                surface=surf,
                                top_kana=rk if readings.KANA.fullmatch(rk) else "",
                                bottom_romaji=_format_romaji_word(rk if readings.KANA.fullmatch(rk) else surf),
                                is_kanji=True,
                                offset=tok_off,
                            )
                        )
                else:
                    is_kana = bool(readings.KANA.fullmatch(surf))
                    spans.append(
                        DualSpan(
                            surface=surf,
                            top_kana=readings._hiragana(surf) if (show_kana_on_kana and is_kana) else "",
                            bottom_romaji=_format_romaji_word(surf),
                            is_kanji=False,
                            offset=tok_off,
                        )
                    )
                tok_pos = tok_off + len(surf)
            tail_space = chunk[lead+len(chunk_body):]
            if tail_space:
                spans.append(DualSpan(tail_space, '', '', False, offset=cursor + lead + len(chunk_body)))
            cursor = next_ov

        projection = main_kana.project_row(raw_line, script, choices.get(row_idx - 1)) if script else None
        if projection and projection.count:
            for span in spans:
                end = span.offset + len(span.surface)
                if plain_line[span.offset:end] == span.surface:
                    span.display = projection.span(span.offset, end)
        result.append(DualLine(row=row_idx, raw=raw_line, plain=plain_line, start_sec=start_s,
                               end_sec=end_s, spans=spans, lang=line_lang, projection=projection))

    # Fill missing end_sec from next line's start_sec
    for i, dl in enumerate(result):
        if dl.start_sec is not None and dl.end_sec is None:
            nxt = result[i + 1].start_sec if i + 1 < len(result) else None
            dl.end_sec = round(nxt if (nxt is not None and nxt > dl.start_sec) else dl.start_sec + 4.0, 3)
    return result


def export_dual_text(text: str, *, lang: str = "auto") -> str:
    """Export clean 3-tier readable sheet (上假名/谚文 / 中正文 / 下罗马音)."""
    rows = build_dual_ruby(text, lang=lang)
    blocks: list[str] = []
    for dl in rows:
        t_prefix = f"[{int(dl.start_sec // 60):02d}:{dl.start_sec % 60:05.2f}] " if dl.start_sec is not None else ""
        kana_line = "".join(
            f"{s.surface}({s.top_kana})" if ((s.is_kanji or s.is_gloss) and s.top_kana) else s.surface for s in dl.spans
        )
        tier_lbl = "한글" if dl.lang == "ko" else "仮名"
        blocks.append(f"{t_prefix}{dl.main}\n  {tier_lbl}: {kana_line}\n  Romaji: {dl.full_romaji}")
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def export_dual_ass(text: str, title: str = "Utatsumugi Dual-Ruby") -> str:
    """Keep untimed drafts usable while sharing the stage 5 positioned ruby exporter."""
    from karaoke import make_ass, Style
    raw = text.splitlines()
    cursor = 0
    for n, _, _ in rp.lyric_rows(text):
        row = raw[n-1].strip()
        tags = list(lyrics.TAG.finditer(row))
        if not tags:
            raw[n-1] = rp.format_tick(cursor)+row+rp.format_tick(cursor+350)
            cursor += 370
        else:
            cursor = rp.ticks(tags[-1][0]) + (20 if tags[-1].end()==len(row) else 370)
    data, _ = make_ass('\n'.join(raw),Style(reading='both'))
    title = ' '.join(title.splitlines())
    return data.replace('[Script Info]', '[Script Info]\nTitle: '+title,1)
