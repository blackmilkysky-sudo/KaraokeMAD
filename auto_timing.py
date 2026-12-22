"""Offline CTC auto character-level timing (kaiwa-kana-ctc) and editable timed-LRC model for Utatsumugi (歌紡ぎ)."""
from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable
import unicodedata

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor"), str(ROOT / "audio_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dual_ruby
import lyrics
import readings
import ruby_positions as rp
import singing

TAG_RE = re.compile(r"\[(\d+):(\d+)[.:](\d+)\]")
META_LINE_RE = re.compile(r"^\[[a-zA-Z]+:[^\]]*\]$")


def _is_non_singing_char(ch: str) -> bool:
    """True for empty, whitespace, or pure punctuation/symbol strings (keeps 'ー' U+30FC and words as sung)."""
    if not ch or ch.isspace():
        return True
    for c in ch:
        if c == "ー":
            return False
        if c.isspace():
            continue
        cat = unicodedata.category(c)
        if not (cat and cat[0] in ("P", "S", "Z", "C")):
            return False
    return True


@dataclass
class TimedToken:
    text: str
    start: float | None = None
    end: float | None = None
    kana: str = ""
    confidence: float = 1.0
    manual: bool = False
    boundary_hint: str = ""

    @property
    def is_timed(self) -> bool:
        return self.start is not None and self.end is not None and self.end >= self.start


@dataclass
class TimedLine:
    index: int
    raw: str
    tokens: list[TimedToken] = field(default_factory=list)
    anchor_start: float | None = None
    anchor_end: float | None = None

    @property
    def plain(self) -> str:
        return "".join(t.text for t in self.tokens)

    @property
    def start_sec(self) -> float | None:
        vals = [t.start for t in self.tokens if t.start is not None]
        if vals:
            return min(vals)
        return self.anchor_start

    @property
    def end_sec(self) -> float | None:
        vals = [t.end for t in self.tokens if t.end is not None]
        if vals:
            return max(vals)
        return self.anchor_end

    @property
    def status(self) -> str:
        if not self.tokens:
            return "empty"
        timed = [t for t in self.tokens if t.is_timed]
        if not timed:
            return "untimed"
        singing_tokens = [t for t in self.tokens if not _is_non_singing_char(t.text)]
        required = singing_tokens or self.tokens
        if any(not t.is_timed for t in required):
            return "partial"
        if any((not t.manual and (t.confidence < 0.55 or t.boundary_hint)) for t in timed):
            return "review"
        return "ready"


@dataclass
class TimedDocument:
    lines: list[TimedLine] = field(default_factory=list)
    header_lines: list[str] = field(default_factory=list)
    trailing_rules: list[str] = field(default_factory=list)
    duration_sec: float = 0.0

    def clone(self) -> "TimedDocument":
        return copy.deepcopy(self)


def _parse_tag_sec(match: re.Match) -> float:
    return round(int(match.group(1)) * 60 + int(match.group(2)) + float("0." + match.group(3)), 3)


def format_lrc_tag(sec: float) -> str:
    sec = max(0.0, float(sec))
    cs = int(round(sec * 100))
    m = cs // 6000
    s = (cs // 100) % 60
    c = cs % 100
    return f"[{m:02d}:{s:02d}.{c:02d}]"


def _spoken_kana_for_char(ch: str, full_kana: str) -> str:
    import korean_lang
    if full_kana and korean_lang.has_hangul(full_kana):
        return full_kana
    if korean_lang.is_hangul_syllable(ch):
        return ch
    h = readings._hiragana(full_kana or ch)
    if readings.KANA.fullmatch(h):
        return h
    fb = readings._fallback(ch)
    return fb if readings.KANA.fullmatch(fb) else ""


def parse_lrc_document(text: str, *, lang: str = "auto", en_unit: str = "word") -> TimedDocument:
    """Parse plain text, line-timed LRC, or char/word-timed LRC into a TimedDocument while preserving @Ruby rules."""
    import multilang_align as mla

    eff_lang = mla.detect_language(text) if lang == "auto" else lang
    headers: list[str] = []
    rules: list[str] = []
    dual_rows = {dl.row: dl for dl in dual_ruby.build_dual_ruby(text, lang=eff_lang)}
    lines: list[TimedLine] = []

    for row_idx, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("@") or stripped.startswith(rp.LOCAL) or "[kana:" in stripped.lower():
            rules.append(raw_line)
            continue
        if META_LINE_RE.fullmatch(stripped):
            headers.append(raw_line)
            continue

        # Map each plain char index to its kana/hangul reading from dual_ruby
        char_kana: list[str] = []
        dl = dual_rows.get(row_idx)
        line_lang = dl.lang if dl is not None else eff_lang
        if dl is not None:
            for sp in dl.spans:
                if line_lang == "ko":
                    if sp.is_kanji and sp.top_kana:
                        if len(sp.top_kana) == len(sp.surface):
                            char_kana.extend(list(sp.top_kana))
                        else:
                            for ci, _ch in enumerate(sp.surface):
                                char_kana.append(sp.top_kana if ci == 0 else "")
                    else:
                        for ch in sp.surface:
                            char_kana.append(ch if readings.HANGUL.fullmatch(ch) else "")
                elif line_lang in ("zh", "en"):
                    for ch in sp.surface:
                        char_kana.append(mla.zh_char_to_pinyin(ch) if (line_lang == "zh" and readings.HAN.fullmatch(ch)) else "")
                elif len(sp.surface) == 1:
                    char_kana.append(_spoken_kana_for_char(sp.surface, sp.spoken))
                else:
                    # Respect trailing okurigana match (e.g. 微睡み / まどろみ -> 微=まど, 睡=ろ, み=み)
                    rk = readings._hiragana(sp.top_kana if (sp.is_kanji and sp.top_kana) else sp.surface)
                    surf = sp.surface
                    tail_pairs: list[str] = []
                    while len(surf) > 1 and len(rk) > 1 and readings._hiragana(surf[-1]) == rk[-1] and not readings.HAN.fullmatch(surf[-1]):
                        tail_pairs.append(rk[-1])
                        surf = surf[:-1]
                        rk = rk[:-1]
                    per = max(1, len(rk) // max(1, len(surf)))
                    for ci, ch in enumerate(surf):
                        seg = rk[ci * per : (ci + 1) * per] if ci < len(surf) - 1 else rk[ci * per :]
                        char_kana.append(_spoken_kana_for_char(ch, seg or ch))
                    for tk in reversed(tail_pairs):
                        char_kana.append(tk)

        # Parse inline [mm:ss.cc] tags into char-level, word-level, or line-level timestamps
        tokens: list[TimedToken] = []
        plain_cursor = 0
        trailing_end: float | None = None
        anchor_start: float | None = None

        raw_line = lyrics.normalize_timed_line(raw_line)
        parts = list(TAG_RE.finditer(raw_line))
        if not parts:
            plain_str = lyrics.plain(raw_line).strip()
            if line_lang in ("ko", "zh", "en") or re.search(r"[A-Za-zＡ-Ｚａ-ｚ]", plain_str):
                tok_pairs = mla.tokenize_plain_line(plain_str, line_lang, en_unit=en_unit)
                cur_p = 0
                for surf, rd in tok_pairs:
                    k = rd or (char_kana[cur_p] if (len(surf) == 1 and cur_p < len(char_kana)) else "")
                    tokens.append(TimedToken(text=surf, start=None, end=None, kana=k, confidence=0.0))
                    cur_p += len(surf)
            else:
                for ci, ch in enumerate(plain_str):
                    k = char_kana[ci] if ci < len(char_kana) else _spoken_kana_for_char(ch, ch)
                    tokens.append(TimedToken(text=ch, start=None, end=None, kana=k, confidence=0.0))
        else:
            for pi, m in enumerate(parts):
                t_val = _parse_tag_sec(m)
                if anchor_start is None:
                    anchor_start = t_val
                seg_start = m.end()
                seg_end = parts[pi + 1].start() if pi + 1 < len(parts) else len(raw_line)
                seg_text = raw_line[seg_start:seg_end]
                next_t = _parse_tag_sec(parts[pi + 1]) if pi + 1 < len(parts) else None
                if not seg_text:
                    trailing_end = t_val
                    continue
                if len(seg_text) == 1:
                    k = char_kana[plain_cursor] if plain_cursor < len(char_kana) else _spoken_kana_for_char(seg_text, seg_text)
                    tokens.append(TimedToken(text=seg_text, start=t_val, end=next_t, kana=k, confidence=1.0, manual=True))
                    plain_cursor += 1
                elif (m_w := re.fullmatch(
                    r"([（(]?[A-Za-zＡ-Ｚａ-ｚ]+(?:['’\-][A-Za-zＡ-Ｚａ-ｚ]+)*)([\s.,!?;:\"'()（）！？，。]*)",
                    seg_text,
                )):
                    # A single timed Latin word stays together even inside a Japanese
                    # line. Explicit per-letter tags are still separate segments.
                    word_s, tail_s = m_w.group(1), m_w.group(2)
                    tokens.append(TimedToken(text=word_s, start=t_val, end=next_t, kana="", confidence=1.0, manual=True))
                    plain_cursor += len(word_s)
                    for ch in tail_s:
                        tokens.append(TimedToken(text=ch, start=None, end=None, kana="", confidence=1.0, manual=True))
                        plain_cursor += 1
                elif not _is_non_singing_char(seg_text[0]) and all(_is_non_singing_char(c) for c in seg_text[1:]):
                    # Single singing char with attached trailing punctuation/space (e.g. 'た(', 'て)', 'よ！'):
                    # keep the full [t_val, next_t] span on the singing char so it stays selectable & resizable.
                    for ci, ch in enumerate(seg_text):
                        k = char_kana[plain_cursor] if plain_cursor < len(char_kana) else _spoken_kana_for_char(ch, ch)
                        if ci == 0:
                            tokens.append(TimedToken(text=ch, start=t_val, end=next_t, kana=k, confidence=1.0, manual=True))
                        else:
                            tokens.append(TimedToken(text=ch, start=None, end=None, kana=k, confidence=1.0, manual=True))
                        plain_cursor += 1
                elif line_lang in ("en", "ko", "zh") or re.search(r"[A-Za-zＡ-Ｚａ-ｚ]", seg_text):
                    # Keep Latin words together in mixed lines, within each explicit tag.
                    tok_pairs = mla.tokenize_plain_line(seg_text, line_lang, en_unit=en_unit)
                    for ti_seg, (surf, rd) in enumerate(tok_pairs):
                        k = rd or (char_kana[plain_cursor] if (len(surf) == 1 and plain_cursor < len(char_kana)) else "")
                        tok_start = t_val if ti_seg == 0 else None
                        tok_end = next_t if (ti_seg == len(tok_pairs) - 1) else None
                        tokens.append(TimedToken(text=surf, start=tok_start, end=tok_end, kana=k, confidence=0.6 if ti_seg == 0 else 0.0))
                        plain_cursor += len(surf)
                else:
                    # Multi-character segment sharing one start tag (line-timed or word-timed)
                    for ci, ch in enumerate(seg_text):
                        k = char_kana[plain_cursor] if plain_cursor < len(char_kana) else _spoken_kana_for_char(ch, ch)
                        tok_start = t_val if ci == 0 else None
                        tok_end = next_t if (ci == len(seg_text) - 1) else None
                        tokens.append(TimedToken(text=ch, start=tok_start, end=tok_end, kana=k, confidence=0.6 if ci == 0 else 0.0))
                        plain_cursor += 1

        # Fill missing end on last timed char if trailing_end exists (including before trailing punct like ')')
        if tokens and trailing_end is not None:
            for ti in range(len(tokens) - 1, -1, -1):
                if tokens[ti].start is not None:
                    if tokens[ti].end is None and trailing_end >= tokens[ti].start:
                        tokens[ti].end = trailing_end
                    break
                if not _is_non_singing_char(tokens[ti].text):
                    break

        if tokens:
            lines.append(
                TimedLine(
                    index=len(lines),
                    raw=raw_line,
                    tokens=tokens,
                    anchor_start=anchor_start,
                    anchor_end=trailing_end,
                )
            )

    # Infer missing anchor_end from next line's anchor_start
    for i, ln in enumerate(lines):
        if ln.anchor_start is not None and ln.anchor_end is None:
            nxt = lines[i + 1].anchor_start if i + 1 < len(lines) else None
            if nxt is not None and nxt > ln.anchor_start:
                ln.anchor_end = round(min(nxt, ln.anchor_start + 8.0), 3)
        # If all singing tokens have starts (even if punctuation like '(' / ')' is untimed), infer any missing ends
        singing_toks = [t for t in ln.tokens if not _is_non_singing_char(t.text)]
        if ln.tokens and singing_toks and all(t.start is not None for t in singing_toks):
            for j, tok in enumerate(ln.tokens):
                if tok.start is not None and tok.end is None:
                    next_s = next((nt.start for nt in ln.tokens[j + 1 :] if nt.start is not None), None)
                    if next_s is not None and next_s > tok.start:
                        tok.end = next_s
                    elif ln.anchor_end is not None and ln.anchor_end > tok.start:
                        tok.end = ln.anchor_end
                    else:
                        tok.end = round(tok.start + 0.35, 3)

    max_t = max((ln.end_sec or 0.0 for ln in lines), default=0.0)
    return TimedDocument(lines=lines, header_lines=headers, trailing_rules=rules, duration_sec=max_t)


def render_lrc_document(doc: TimedDocument) -> str:
    """Serialize TimedDocument back into standard char-timed LRC while preserving headers & @Ruby rules."""
    out: list[str] = list(doc.header_lines)
    for ln in doc.lines:
        if not ln.tokens:
            continue
        if any(t.start is not None for t in ln.tokens):
            pieces: list[str] = []
            last_end: float | None = None
            for idx_t, tok in enumerate(ln.tokens):
                if tok.start is not None:
                    pieces.append(format_lrc_tag(tok.start))
                pieces.append(tok.text)
                if tok.end is not None:
                    last_end = tok.end
                    next_start = next((nt.start for nt in ln.tokens[idx_t + 1 :] if nt.start is not None), None)
                    if next_start is not None and (next_start - tok.end) > 0.015:
                        pieces.append(format_lrc_tag(tok.end))
            if last_end is not None:
                pieces.append(format_lrc_tag(last_end))
            out.append("".join(pieces))
        elif ln.anchor_start is not None:
            out.append(format_lrc_tag(ln.anchor_start) + ln.plain)
        else:
            out.append(ln.plain)
    if doc.trailing_rules:
        out.extend(doc.trailing_rules)
    return "\n".join(out) + ("\n" if out else "")


def distribute_line_evenly(line: TimedLine, start_sec: float, end_sec: float) -> None:
    """Distribute token timings across [start_sec, end_sec] weighted by mora / syllable count."""
    if not line.tokens or end_sec <= start_sec:
        return
    import multilang_align as mla
    line_lang = mla.detect_language(line.plain)
    if line_lang == "ja":
        weights = [max(0.4, float(len(t.kana)) if t.kana else (0.35 if t.text.isspace() else 1.0)) for t in line.tokens]
    else:
        weights = [mla.estimate_syllable_weight(t.text, line_lang, t.kana) for t in line.tokens]
    total_w = sum(weights) or 1.0
    span = end_sec - start_sec
    cur = start_sec
    for tok, w in zip(line.tokens, weights):
        nxt = cur + span * (w / total_w)
        tok.start = round(cur, 3)
        tok.end = round(nxt, 3)
        tok.confidence = max(tok.confidence, 0.5)
        cur = nxt
    line.anchor_start = round(start_sec, 3)
    line.anchor_end = round(end_sec, 3)


def shift_line(line: TimedLine, delta_sec: float) -> None:
    for tok in line.tokens:
        if tok.start is not None:
            tok.start = round(max(0.0, tok.start + delta_sec), 3)
        if tok.end is not None:
            tok.end = round(max(tok.start or 0.0, tok.end + delta_sec), 3)
    if line.anchor_start is not None:
        line.anchor_start = round(max(0.0, line.anchor_start + delta_sec), 3)
    if line.anchor_end is not None:
        line.anchor_end = round(max(line.anchor_start or 0.0, line.anchor_end + delta_sec), 3)


def shift_document(doc: TimedDocument, delta_sec: float) -> None:
    for ln in doc.lines:
        shift_line(ln, delta_sec)


def snap_line_to_waveform(
    line: TimedLine,
    peaks: list[float],
    bins_per_sec: int,
    radius_sec: float = 0.08,
) -> int:
    """Gently nudge token starts toward nearby vocal onset rises within +-radius_sec."""
    if not line.tokens or not peaks or bins_per_sec <= 0:
        return 0
    rad_bins = max(1, int(round(radius_sec * bins_per_sec)))
    n = len(peaks)
    onsets = [max(0.0, peaks[i] - peaks[i - 1]) if i > 0 else 0.0 for i in range(n)]
    moved = 0
    for idx, tok in enumerate(line.tokens):
        if tok.start is None or tok.text.isspace():
            continue
        center = int(round(tok.start * bins_per_sec))
        lo = max(0, center - rad_bins)
        hi = min(n - 1, center + rad_bins)
        if hi <= lo:
            continue
        best_i = max(range(lo, hi + 1), key=lambda k: onsets[k])
        if onsets[best_i] <= 0.015:
            continue
        cand = round(best_i / bins_per_sec, 3)
        prev_min = (line.tokens[idx - 1].start + 0.03) if (idx > 0 and line.tokens[idx - 1].start is not None) else 0.0
        next_max = (line.tokens[idx + 1].start - 0.03) if (idx + 1 < len(line.tokens) and line.tokens[idx + 1].start is not None) else (tok.end or cand + 1.0)
        if prev_min <= cand <= next_max and abs(cand - tok.start) >= 0.005:
            tok.start = cand
            if idx > 0 and line.tokens[idx - 1].end is not None:
                line.tokens[idx - 1].end = cand
            moved += 1
    return moved


@dataclass
class _AlignUnit:
    line_idx: int
    tok_idx: int
    start: float | None
    end: float | None
    precise: bool = False


def _review_inner_boundaries(line, rms, floor):
    """Look for a dip between unequal, low-confidence neighbouring syllables."""
    import numpy as np
    for left, right in zip(line.tokens, line.tokens[1:]):
        if (left.manual or right.manual or not left.is_timed or not right.is_timed
                or abs(left.end - right.start) > .001 or right.confidence >= .55
                or len(left.kana or left.text) != 1 or len(right.kana or right.text) != 1):
            continue
        a, b, c = (round(t * 50) for t in (left.start, right.start, right.end))
        if b - a < 2 * (c - b) or c - b > 11 or c - a < 20 or a < 0 or c > len(rms):
            continue
        lo, hi = max(a + 6, b - 14), b - 3
        if hi <= lo:
            continue
        dip = lo + int(np.argmin(rms[lo:hi]))
        level = min(np.median(rms[dip-5:dip-1]), np.median(rms[dip+1:dip+5]))
        if level < 2 * floor or rms[dip] > .65 * level:
            continue
        candidate = (dip + .5) / 50
        # Keep uncertain or shallow valleys as suggestions only.
        if rms[dip] < .25 * level and rms[dip+1] < .4 * level and right.confidence <= .4:
            left.end = right.start = candidate
        else:
            right.boundary_hint = f"前一音节后有低谷，建议试听 {candidate:.2f} 秒附近的字界。"


def _review_overlapping_onset(last, following, rms, floor):
    """An overlong first kana can include the preceding line's final vowel."""
    import numpy as np
    if len(following.tokens) < 3 or last.confidence > .5:
        return
    first, second, *rest = following.tokens
    if (not first.start < last.start or not 1 <= first.end - first.start <= 2
            or not re.fullmatch(r"[ぁ-んァ-ン]", first.kana or first.text)
            or second.manual or not second.is_timed or (second.kana or second.text) not in ("ん", "ン")
            or abs(first.end - second.start) > .001
            or any(t.start is None or t.start < second.end for t in rest)):
        return
    pivot = round(first.end * 50)
    pos = round(last.end * 50)
    if pos < 0 or pivot - pos < 44 or pivot + 8 > len(rms):
        return
    level = min(np.median(rms[pos:pivot-15]), np.median(rms[pivot+2:pivot+8]))
    if level < 4 * floor:
        return
    # Require a fresh, sustained attack right at the model's second kana,
    # preceded by a real pause, not just two overlapping voices.
    for onset in range(pivot-2, pivot+3):
        if (np.min(rms[onset:onset+4]) >= .4 * level
                and np.max(rms[onset-6:onset]) < .3 * level):
            break
    else:
        return
    release = onset - 6
    while release > pos and rms[release-1] < .3 * level:
        release -= 1
    if (release - pos < 36 or onset - release > 18
            or np.mean(rms[pos:release] >= .35 * level) < .7):
        return
    start = onset / 50
    if not .36 <= second.end - start <= .8:
        return
    last.end = release / 50
    first.start = start
    # The nasal has no reliable separate attack. Mark this split for listening.
    first.end = second.start = round((start + second.end) / 2, 3)
    second.boundary_hint = f"跨句重叠修正后暂分两拍，请试听 {second.start:.2f} 秒附近的鼻音字界。"


def _joint_release(line, following, rms, pos, floor):
    """Pair a late release with a fresh onset only if no inner token would be crossed."""
    import numpy as np
    last, first = line.tokens[-1], following.tokens[0]
    if (first.manual or not first.is_timed or line.anchor_end is not None
            or following.anchor_start is not None or pos < 5
            or not -.25 <= first.start - last.end <= .65):
        return
    if first.start < last.start:
        _review_overlapping_onset(last, following, rms, floor)
        return
    window = rms[pos:pos+230]
    if len(window) < 80:
        return
    level = float(np.median(window[:60]))
    if level < floor * 3 or np.percentile(window[:60], 20) < .5 * level:
        return
    quiet = window < max(floor, .32 * level)
    gaps = np.flatnonzero(np.convolve(quiet.astype(int), np.ones(6, dtype=int), "valid") == 6)
    if not len(gaps) or gaps[0] < 70:
        return
    gap = int(gaps[0])
    # Reject ordinary syllable runs with repeated short breaks before the release.
    if np.mean(quiet[:gap]) > .04:
        return
    for onset in range(gap + 6, min(gap + 36, len(window)-2)):
        if np.min(window[onset:onset+3]) > .48 * level:
            break
    else:
        return
    end, start = (pos + gap) / 50, (pos + onset) / 50
    if following.end_sec is None or start + .08 > following.end_sec:
        return
    # A single kanji may cover two kana. Keep enough time for both, and require
    # stronger evidence before shortening a multi-kana token.
    remaining = first.end - start
    reading = first.kana or first.text
    fits = (len(reading) == 1 and .08 <= remaining <= .8) or (
        len(first.text) == 1 and len(first.kana) == 2 and first.confidence <= .4
        and .24 <= remaining <= .8 and start - first.start >= 2)
    if (len(following.tokens) >= 2 and first.confidence < .55 and fits
            and all(t.start is not None and t.start >= first.end for t in following.tokens[1:])):
        last.end, first.start = end, start
    else:
        last.boundary_hint = f"持续人声可能延至 {end:.2f} 秒，下一句可能从 {start:.2f} 秒开始。请连听两句。"


def _retime_span(tokens, start, end, hint, weights=None):
    """Interpolate just the unsupported span, leaving its neighbours in place."""
    if weights is None:
        weights = [max(1, len(t.kana)) if not _is_non_singing_char(t.text) else .25 for t in tokens]
    unit = (end - start) / sum(weights)
    if unit * min(weights) < .02:
        return
    pos = start
    for token, weight in zip(tokens, weights):
        token.start = round(pos, 3)
        pos += unit * weight
        token.end = round(pos, 3)
        token.confidence = min(token.confidence, .4)
    tokens[0].boundary_hint = hint


def _repair_compressed_runs(ts, matched, template, rests):
    """Use local anchors; a repeat can supply relative rhythm, never absolute time."""
    sung = [i for i, t in enumerate(ts) if t.kana]
    if len(sung) < 5:
        return
    anchors = sorted({sung[0], sung[-1], *matched})
    for a, b in zip(anchors, anchors[1:]):
        start, end = ts[a].start, ts[b].start
        if b-a < 3 or end-start < .8 or any(start < right and left < end for left, right in rests):
            continue
        lengths = [t.end-t.start for t in ts[a:b]]
        if sum(v < .065 for v in lengths) < 2 and max(lengths) < .65 * (end-start):
            continue
        weights = None
        if template:
            reference = template[a:b]
            total = sum(reference)
            if .75 * total <= end-start <= 1.33 * total and min(reference) >= .065:
                weights = reference
        hint = ('重复句按本段起止位置和另一遍的节奏估算，请试听。' if weights else
                '连续字界过密，已在相邻识别点间重新分配，请试听。')
        _retime_span(ts[a:b], start, end, hint, weights)


def _repair_vocal_phrases(doc, rms, floor, matches):
    """Separate weak CTC prefixes across real rests on an isolated vocal stem."""
    import numpy as np
    from bisect import bisect_right

    quiet = rms < 2 * floor
    edges = np.flatnonzero(np.diff(np.r_[0, quiet, 0]))
    rests = [(int(a)/50, int(b)/50) for a, b in edges.reshape(-1, 2) if b-a >= 20]
    # Require a sustained restart, not a transient or the end of the file.
    gaps = [(a, b) for a, b in rests if np.count_nonzero(~quiet[round(b*50):round(b*50)+15]) >= 9]
    onsets = [g[1] for g in gaps]
    templates = {}
    eligible = {}
    for li, line in enumerate(doc.lines):
        ts = line.tokens
        if not ts or not all(t.is_timed and not t.manual for t in ts):
            continue
        if line.anchor_start is not None or line.anchor_end is not None:
            continue
        # Snapshot only identical token sequences and readings before any edits.
        key = tuple((t.text, t.kana) for t in ts)
        eligible[li] = key
        if len(matches[li]) >= max(3, len(key) / 2):
            if key not in templates or len(matches[li]) > templates[key][0]:
                templates[key] = len(matches[li]), [t.end-t.start for t in ts]
    for li, key in eligible.items():
        ts = doc.lines[li].tokens
        previous = doc.lines[li-1] if li else None
        start = ts[0].start
        # A missed first sound can make a prefix borrow the previous phrase's
        # last event. Work backwards from the next supported token.
        for j in range(min(3, len(ts)-2), 0, -1):
            right = ts[j].start
            k = bisect_right(onsets, right) - 1
            if k < 0:
                continue
            release, onset = gaps[k]
            if not .10 <= right-onset <= 2.25 or onset-start > 5:
                continue
            prefix = ts[:j]
            latin = bool(re.fullmatch(r'[A-Za-zＡ-Ｚａ-ｚ]+', ts[0].text))
            pickup = latin and start-onset > .5 and not any(t.kana for t in prefix)
            if not pickup and (start >= release or ts[j-1].start > release or onset-start < .6
                               or sum(bool(t.kana) for t in prefix) > 2
                               or any(i in matches[li] for i in range(j))):
                continue
            if previous and previous.end_sec is not None and previous.end_sec > onset:
                continue
            _retime_span(prefix, onset, right, '句首跨过人声停顿，已按重新起声位置估算，请试听。')
            break

    for li, key in eligible.items():
        ts = doc.lines[li].tokens
        # A nearly unrecognised line can be squeezed into half a vocal phrase.
        # Require the next line to corroborate the end of this isolated phrase.
        k = bisect_right(onsets, ts[0].start + .10) - 1
        if (0 <= k < len(gaps)-1 and li+1 in eligible and len(ts) >= 5
                and not matches[li] and all(t.kana for t in ts)):
            left = onsets[k]
            right, restart = gaps[k+1]
            if (abs(doc.lines[li+1].start_sec - restart) < .18
                    and 0 <= ts[0].start-left < 1.5 and 1.4 < right-ts[-1].end < 3
                    and 3 < right-left < 9 and any(t.end-t.start < .065 for t in ts)
                    and (li == 0 or (doc.lines[li-1].end_sec or 0) <= left)):
                _retime_span(ts, left, right, '识别缺字，已根据前后人声停顿估算本句，请整句试听。')
                continue
        count, template = templates.get(key, (0, None))
        if count <= len(matches[li]):
            template = None
        _repair_compressed_runs(ts, matches[li], template, rests)


def _refine_vocal_tails(doc, samples, matches=None):
    """Follow sustained energy to a clear release on an isolated 16 kHz vocal stem."""
    import numpy as np
    frames = np.asarray(samples[:len(samples) // 320 * 320]).reshape(-1, 320)
    if not len(frames):
        return
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    floor = max(0.002, float(np.percentile(rms, 90)) * 0.07)
    if matches is not None:
        _repair_vocal_phrases(doc, rms, floor, matches)
    for i, line in enumerate(doc.lines):
        if not line.tokens:
            continue
        _review_inner_boundaries(line, rms, floor)
        last = line.tokens[-1]
        if last.manual or not last.is_timed:
            continue
        following = doc.lines[i + 1] if i + 1 < len(doc.lines) else None
        if following and following.tokens and following.start_sec is not None:
            _joint_release(line, following, rms, round(last.end * 50), floor)
        nxt = following.start_sec if following else None
        limit = len(samples) / 16000
        for boundary in (nxt, line.anchor_end):
            if boundary is not None:
                limit = min(limit, boundary)
        if limit < last.end:
            # Small spill across a line break. Leave ambiguous overlaps for review.
            if last.end - limit <= .25 and limit >= last.start + .08:
                last.end = limit
            continue
        pos = round(last.end * 50)
        stop = min(round(limit * 50), pos + 200)
        if pos < 5 or stop - pos < 40:
            continue
        level = float(np.median(rms[pos-5:pos+5]))
        if level < floor * 2 or np.median(rms[pos-5:pos]) < floor:
            continue
        # Only repair long holds (>=720 ms of extra voice, then 80 ms of quiet).
        quiet = rms[pos:stop] < max(floor, level * .32)
        gaps = np.flatnonzero(np.convolve(quiet.astype(int), np.ones(4, dtype=int), 'valid') == 4)
        if len(gaps) and gaps[0] >= 36:
            release = (pos + int(gaps[0])) / 50
            if following and nxt is None:
                last.boundary_hint = f"下一句起点未知，请连听确认尾音是否延至 {release:.2f} 秒。"
            else:
                last.end = release


def _align_between_fixed_lines(chain, events, lines, fixed):
    """Keep a repeated chorus on its own side of already timed lines."""
    from bisect import bisect_left
    if not fixed:
        return singing.align(chain, events)
    times = [event[0] for event in events]
    mapping = []
    left = first = 0
    for index in sorted(fixed):
        line = lines[index]
        right = left
        while right < len(chain) and chain[right][1].line_idx < index:
            right += 1
        stop = bisect_left(times, line.start_sec, lo=first)
        if right > left:
            block = singing.align(chain[left:right], events[first:stop])
            mapping.extend(None if hit is None else first+hit for hit in block)
        first = bisect_left(times, line.end_sec, lo=stop)
        left = right
    if left < len(chain):
        block = singing.align(chain[left:], events[first:])
        mapping.extend(None if hit is None else first+hit for hit in block)
    return mapping


def auto_align_ctc(
    doc: TimedDocument | str,
    audio_path: str | Path,
    progress: Callable[[int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> TimedDocument:
    """Generate offline character-level timing draft using bundled kaiwa-kana-ctc ONNX model."""
    def rep(pct: int, msg: str) -> None:
        if progress is not None:
            progress(int(pct), msg)

    def check_cancel() -> None:
        if cancelled is not None and cancelled():
            raise InterruptedError("已取消自动打轴")

    check_cancel()
    if isinstance(doc, str):
        doc = parse_lrc_document(doc)

    rep(2, "正在解码音频（16 kHz 单声道）…")
    samples = singing.decode(audio_path)
    check_cancel()
    dur_sec = len(samples) / 16000.0
    doc = doc.clone()
    doc.duration_sec = round(dur_sec, 3)
    for line in doc.lines:
        for token in line.tokens:
            token.boundary_hint = ""
    fixed = {i for i, line in enumerate(doc.lines)
             if line.start_sec is not None and line.end_sec is not None
             and all(t.manual and (t.is_timed or _is_non_singing_char(t.text)) for t in line.tokens)}
    if fixed and len(fixed) == len(doc.lines):
        rep(100, "已保留逐字时间点")
        return doc

    rep(10, "正在运行本地 kaiwa-kana-ctc 音素识别…")
    passes = singing.recognise(samples, lambda f, m: rep(10 + int(f * 72), m), passes=1, cancelled=cancelled)
    check_cancel()
    events = passes[0] if passes else []
    if not events:
        raise ValueError("未能从音频中识别出演唱假名，请确认传入的是人声（vocals.wav）或清晰原唱。")

    rep(84, "正在进行逐字强制对齐与平滑插值…")
    chain: list[tuple[str, _AlignUnit]] = []
    tok_spans: dict[tuple[int, int], tuple[int, int]] = {}

    for li, ln in enumerate(doc.lines):
        if li in fixed:
            continue
        # Skip pure credit lines at top
        if lyrics.CREDIT.match(ln.plain.strip()) or re.search(r"\bCV[.：: ]", ln.plain, re.I):
            continue
        for ti, tok in enumerate(ln.tokens):
            spoken = tok.kana
            if not spoken:
                continue
            spoken = {"は": "わ", "を": "お", "へ": "え"}.get(spoken, spoken) if not readings.HAN.search(tok.text) else spoken
            unit = _AlignUnit(li, ti, ln.anchor_start, ln.anchor_end, precise=False)
            c0 = len(chain)
            for ch in spoken:
                chain.append((ch, unit))
            tok_spans[(li, ti)] = (c0, len(chain))

    if not chain and fixed:
        rep(100, "已保留逐字时间点，其余歌词缺少可对齐的日语读音")
        return doc
    if not chain:
        raise ValueError("歌词中没有可用于日语 CTC 对齐的假名/汉字。")

    mapping = _align_between_fixed_lines(chain, events, doc.lines, fixed)
    matches = [set() for _ in doc.lines]

    # Assign matched timestamps per token
    for (li, ti), (c0, c1) in tok_spans.items():
        tok = doc.lines[li].tokens[ti]
        hit_indices = [mapping[k] for k in range(c0, c1) if mapping[k] is not None]
        if hit_indices:
            if len(hit_indices) == c1-c0 and all(chain[k][0] == events[mapping[k]][1] for k in range(c0, c1)):
                matches[li].add(ti)
            first_ev = events[hit_indices[0]]
            last_ev = events[hit_indices[-1]]
            tok.start = round(float(first_ev[0]), 3)
            # End estimated from the next event or a 240 ms fallback.
            next_ev_idx = hit_indices[-1] + 1
            est_end = float(events[next_ev_idx][0]) if next_ev_idx < len(events) else (float(last_ev[0]) + 0.24)
            tok.end = round(min(dur_sec, max(tok.start + 0.08, min(est_end, float(last_ev[0]) + 0.45))), 3)
            tok.confidence = round(min(float(events[idx][2]) for idx in hit_indices), 3)
            tok.manual = False

    # Interpolate any untimed tokens smoothly within each line and enforce monotonicity
    for li, ln in enumerate(doc.lines):
        if not ln.tokens or li in fixed:
            continue
        timed_pts = [(i, t.start, t.end) for i, t in enumerate(ln.tokens) if t.start is not None]
        if not timed_pts:
            if ln.anchor_start is not None:
                end_t = ln.anchor_end or min(dur_sec, ln.anchor_start + max(1.5, len(ln.tokens) * 0.22))
                distribute_line_evenly(ln, ln.anchor_start, end_t)
                for t in ln.tokens:
                    t.confidence = 0.35
            continue

        # Clamp outliers wildly outside explicit line anchor
        if ln.anchor_start is not None and ln.anchor_end is not None:
            for t in ln.tokens:
                if t.start is not None and (t.start < ln.anchor_start - 1.2 or t.start > ln.anchor_end + 1.2):
                    t.start = None
                    t.end = None
                    t.confidence = 0.2
            timed_pts = [(i, t.start, t.end) for i, t in enumerate(ln.tokens) if t.start is not None]
            if not timed_pts:
                distribute_line_evenly(ln, ln.anchor_start, ln.anchor_end)
                continue

        # Fill leading untimed tokens
        first_i, first_s, _ = timed_pts[0]
        if first_i > 0:
            lead_start = ln.anchor_start if (ln.anchor_start is not None and ln.anchor_start < first_s) else max(0.0, first_s - first_i * 0.16)
            step = (first_s - lead_start) / first_i
            for k in range(first_i):
                ln.tokens[k].start = round(lead_start + k * step, 3)
                ln.tokens[k].end = round(lead_start + (k + 1) * step, 3)
                ln.tokens[k].confidence = 0.4

        # Fill interior gaps
        for (i0, s0, e0), (i1, s1, _) in zip(timed_pts, timed_pts[1:]):
            gap_n = i1 - i0 - 1
            if gap_n > 0:
                g_start = max(s0 + 0.04, min(e0 or s0 + 0.12, s1))
                step = max(0.02, (s1 - g_start) / gap_n)
                for off in range(1, gap_n + 1):
                    ln.tokens[i0 + off].start = round(min(s1, g_start + (off - 1) * step), 3)
                    ln.tokens[i0 + off].end = round(min(s1, g_start + off * step), 3)
                    ln.tokens[i0 + off].confidence = 0.4

        # Fill trailing untimed tokens
        last_i, last_s, last_e = timed_pts[-1]
        if last_i < len(ln.tokens) - 1:
            rem = len(ln.tokens) - 1 - last_i
            t_start = last_e or (last_s + 0.18)
            t_end = ln.anchor_end if (ln.anchor_end is not None and ln.anchor_end > t_start) else min(dur_sec, t_start + rem * 0.18)
            step = max(0.04, (t_end - t_start) / rem)
            for off in range(1, rem + 1):
                ln.tokens[last_i + off].start = round(t_start + (off - 1) * step, 3)
                ln.tokens[last_i + off].end = round(t_start + off * step, 3)
                ln.tokens[last_i + off].confidence = 0.4

        # Ensure contiguous monotonic boundaries inside line
        for k in range(len(ln.tokens)):
            cur_t = ln.tokens[k]
            if k > 0 and ln.tokens[k - 1].start is not None and cur_t.start is not None:
                if cur_t.start < ln.tokens[k - 1].start + 0.02:
                    cur_t.start = round(ln.tokens[k - 1].start + 0.02, 3)
            if k + 1 < len(ln.tokens) and ln.tokens[k + 1].start is not None and cur_t.start is not None:
                cur_t.end = round(max(cur_t.start + 0.02, ln.tokens[k + 1].start), 3)
            elif cur_t.start is not None and (cur_t.end is None or cur_t.end <= cur_t.start):
                cur_t.end = round(min(dur_sec, cur_t.start + 0.28), 3)

    check_cancel()
    # Ordinary separation and the backing-vocal workflow name the lead differently.
    if Path(audio_path).stem.casefold() in {"vocals", "lead_vocals"}:
        _refine_vocal_tails(doc, samples, matches)
    rep(100, "AI 逐字打轴初稿生成完成！")
    return doc


def auto_align(
    doc: TimedDocument | str,
    audio_path: str | Path,
    *,
    lang: str = "auto",
    en_unit: str = "word",
    snap_onsets: bool = True,
    progress: Callable[[int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> TimedDocument:
    """Unified multilingual (auto / ja / zh / en / ko) offline forced alignment entry point."""
    import multilang_align as mla

    return mla.align_multilang(
        doc,
        audio_path,
        lang=lang,
        en_unit=en_unit,
        snap_onsets=snap_onsets,
        progress=progress,
        cancelled=cancelled,
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Utatsumugi (歌紡ぎ) 本地多语种自动逐字打轴 CLI（支持日/中/英/韩）")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("align", help="自动生成逐字/逐词时间轴 LRC（支持日/中/英/韩）")
    sp.add_argument("lyrics", type=Path)
    sp.add_argument("audio", type=Path)
    sp.add_argument("--output", type=Path, default=None)
    sp.add_argument("--lang", default="auto", choices=("auto", "ja", "zh", "en", "ko"), help="语种（默认自动识别）")
    sp.add_argument("--en-unit", default="word", choices=("word", "syllable"), help="英文切分粒度：word(默认) 或 syllable")
    args = p.parse_args(argv)
    try:
        import multilang_align as mla

        raw, _ = lyrics.read_draft(args.lyrics)
        eff_lang = mla.detect_language(raw) if args.lang == "auto" else args.lang
        doc = parse_lrc_document(raw, lang=eff_lang, en_unit=args.en_unit)
        aligned = auto_align(doc, args.audio, lang=eff_lang, en_unit=args.en_unit)
        out_lrc = render_lrc_document(aligned)
        saved = ""
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(out_lrc, encoding="utf-8")
            saved = str(args.output.resolve())
        low_conf_lines = sum(1 for ln in aligned.lines if ln.status in ("review", "partial", "untimed"))
        lrc_arg = saved or str(args.lyrics.resolve())
        aud_arg = str(args.audio.resolve())
        gui_cmd = f'.\\runtime\\python.exe -X utf8 qt_ui\\shell.py --step timing --timed-lrc "{lrc_arg}" --vocals "{aud_arg}"'
        print(
            json.dumps(
                {
                    "ok": True,
                    "lang": eff_lang,
                    "en_unit": args.en_unit,
                    "lines": len(aligned.lines),
                    "review_lines": low_conf_lines,
                    "saved_to": saved,
                    "lrc": out_lrc if not saved else "",
                    "manual_review_required": True,
                    "next_action": "STOP_AND_ASK_USER",
                    "review_prompt": (
                        f"已完成多语种自动逐字打轴初稿（语种：{mla.LANG_LABELS.get(eff_lang, eff_lang)}，共 {len(aligned.lines)} 句，其中 {low_conf_lines} 句建议复核）。"
                        "请先向用户汇报并询问是否需要打开可视打轴窗口手动核对；如用户同意，请执行 gui_command 打开工作台，确认后再继续生成 ASS/成片。"
                    ),
                    "gui_command": gui_cmd,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
