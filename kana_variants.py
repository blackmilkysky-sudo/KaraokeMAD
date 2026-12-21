"""Hentaigana candidate enumeration and per-occurrence glyph overrides.

Extends ``main_kana`` beyond the four global ``あ`` variants to all unambiguous
unvoiced kana in ``main_kana`` while keeping ``main_kana.HENTAI_A`` global modes,
time tags, source offsets, ruby boundaries, and conversion counts intact.

Only single-reading ``HENTAIGANA LETTER <SYLLABLE>-<N>`` characters inside the
bundled NINJAL Hentaigana range are exposed. Multi-reading or uncertain forms
(such as ``A-WO`` or ``N-MU-MO-1/2``) and archaic non-Hentaigana code points are
excluded, and kanji source labels are never fabricated when unknown.
"""
from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any
import unicodedata

import hentaigana_font
import lyrics
import main_kana

_UNVOICED_KANA = (
    "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほ"
    "まみむめもやゆよらりるれろわゐゑを"
)
_UNVOICED_NAMES = (
    "A I U E O KA KI KU KE KO SA SI SU SE SO TA TI TU TE TO "
    "NA NI NU NE NO HA HI HU HE HO MA MI MU ME MO YA YU YO "
    "RA RI RU RE RO WA WI WE WO"
).split()

_NAME_TO_KANA: dict[str, str] = dict(zip(_UNVOICED_NAMES, _UNVOICED_KANA, strict=True))
_DEFAULT: dict[str, str] = {
    kana: unicodedata.lookup(f"HENTAIGANA LETTER {name}-1")
    for kana, name in zip(_UNVOICED_KANA, _UNVOICED_NAMES, strict=True)
}
_HENTAIGANA_NAME_RE = re.compile(r"^HENTAIGANA LETTER ([A-Z]+)-([1-9][0-9]*)$")

# Verified kanji source (jibo) labels already established in main_kana.
# Unknown sources are intentionally omitted rather than fabricated.
KNOWN_LABELS: dict[str, str] = {
    main_kana.HENTAI_A[mode]: label
    for mode, label in main_kana.HENTAI_LABELS.items()
}


def _build_candidates() -> dict[str, tuple[str, ...]]:
    grouped: dict[str, list[tuple[bool, int, str, int, str]]] = {
        kana: [] for kana in _UNVOICED_KANA
    }
    for cp in range(hentaigana_font.FIRST, hentaigana_font.LAST + 1):
        ch = chr(cp)
        name = unicodedata.name(ch, "")
        match = _HENTAIGANA_NAME_RE.fullmatch(name)
        if match is None:
            continue
        syllable, index_str = match.group(1), match.group(2)
        kana = _NAME_TO_KANA.get(syllable)
        if kana is None:
            continue
        default_glyph = _DEFAULT[kana]
        grouped[kana].append((ch != default_glyph, int(index_str), name, cp, ch))

    result: dict[str, tuple[str, ...]] = {}
    for kana, entries in grouped.items():
        if not entries:
            continue
        entries.sort()
        result[kana] = tuple(entry[4] for entry in entries)
    return result


_CANDIDATES: dict[str, tuple[str, ...]] = _build_candidates()
_CANDIDATE_SETS: dict[str, frozenset[str]] = {
    kana: frozenset(glyphs) for kana, glyphs in _CANDIDATES.items()
}


def candidates(kana: str) -> tuple[str, ...]:
    """Return stably ordered Hentaigana candidates for an unvoiced hiragana ``kana``.

    The default representative glyph (``HENTAIGANA LETTER <NAME>-1``) is always
    first, followed by remaining single-reading candidates ordered by Unicode
    character name and numeric suffix/code point. Unsupported, voiced, small,
    multi-character, or non-string inputs return an empty tuple.
    """
    if not isinstance(kana, str):
        return ()
    return _CANDIDATES.get(kana, ())


def glyph_label(glyph: str) -> str:
    """Return a known kanji source label for ``glyph``, or ``""`` when unknown."""
    if not isinstance(glyph, str):
        return ""
    return KNOWN_LABELS.get(glyph, "")


def project_variants(
    raw: str,
    mode: str,
    choices: Mapping[int, Any] | None = None,
) -> main_kana.Projection:
    """Project one lyric line with per-offset Hentaigana variant overrides.

    ``choices`` maps plain-text character offsets (after stripping time tags
    via ``lyrics.plain(raw)``) to ``(source_kana, target_glyph)`` 2-tuples/lists.

    Reuses ``main_kana.project(raw, mode)`` and its ``edges`` mapping:
    - Non-Hentaigana modes keep the original ``main_kana.project`` result.
    - Existing global ``あ`` modes in ``main_kana.HENTAI_A`` continue to apply
      to every non-overridden position.
    - Only positions actually converted by the base projection and matching
      ``source_kana`` with a valid ``target_glyph in candidates(source_kana)``
      are overridden; protected spans, combining dakuten/handakuten, small-kana
      digraph fallbacks, directives, and invalid choices keep the base output.
    - Time tags, source-to-display ``edges``, ``count``, and ``fallback`` stay
      consistent with the base projection.
    """
    base = main_kana.project(raw, mode)
    if mode not in main_kana.HENTAI_A or base.count <= 0:
        return base
    if not choices or not isinstance(choices, Mapping):
        return base

    plain = lyrics.plain(raw)
    plain_len = len(plain)
    edges = base.edges
    if len(edges) != plain_len + 1:
        return base

    main_chars = list(base.main)
    changed = False
    for offset, spec in choices.items():
        if type(offset) is not int or offset < 0 or offset >= plain_len:
            continue
        if not isinstance(spec, (tuple, list)) or len(spec) != 2:
            continue
        src_kana, target_glyph = spec
        if not isinstance(src_kana, str) or not isinstance(target_glyph, str):
            continue
        if len(src_kana) != 1 or len(target_glyph) != 1:
            continue
        if plain[offset] != src_kana:
            continue
        allowed = _CANDIDATE_SETS.get(src_kana)
        if allowed is None or target_glyph not in allowed:
            continue
        expected_default = (
            main_kana.HENTAI_A[mode] if src_kana == "あ" else _DEFAULT[src_kana]
        )
        start = edges[offset]
        stop = edges[offset + 1]
        if stop - start != 1 or base.main[start:stop] != expected_default:
            continue
        if main_chars[start] != target_glyph:
            main_chars[start] = target_glyph
            changed = True

    if not changed:
        return base

    main = "".join(main_chars)
    if raw != plain:
        chunks: list[str] = []
        last = cursor = 0
        for tag in main_kana._CLOCKS.finditer(raw):
            stop = cursor + tag.start() - last
            chunks.extend((main[edges[cursor]:edges[stop]], tag[0]))
            last, cursor = tag.end(), stop
        projected_raw = "".join(chunks) + main[edges[cursor]:]
    else:
        projected_raw = main

    return main_kana.Projection(
        projected_raw,
        main,
        tuple(edges),
        base.count,
        base.fallback,
    )
