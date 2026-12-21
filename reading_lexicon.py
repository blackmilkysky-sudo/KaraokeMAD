"""Offline personal reading lexicon validator & lyric proofreading suggestions (Task J · reading_lexicon).

Pure read-only offline tool:
- Validates user lexicon JSON entries (``surface``, ``kana``, optional ``left_context``,
  ``right_context``, ``source``, ``note``) and reports duplicates, same-context reading
  conflicts, context-disambiguated homographs, and overlapping/shadowed entries.
- ``find_suggestions(text, entries)`` inspects timed or plain lyrics without ever
  modifying the LRC file:
  - Preserves original 1-based line numbers and 0-based visible plain-text character
    offsets across interleaved LRC/Rhythmica time tags and half-width spaces.
  - Protects existing manual ``@Ruby``, ``@KMReading=`` local entries, and valid
    ``[kana:]`` embedded headers.
  - Prioritizes explicit context matches and longer words (handles jukujikun,
    okurigana alignment hints, homographs, repeated choruses, and overlapping entries).
  - Never fabricates readings; ambiguous matches list all candidates for human choice.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import lyrics
import readings
import ruby_positions as rp

_KANA_WITH_SPACES_RE = re.compile(r"^[\u3041-\u3096\u30A1-\u30F6ー\s　・･]+$")


@dataclass(frozen=True)
class NormalizedEntry:
    index: int
    surface: str
    kana: str
    left_context: str
    right_context: str
    source: str
    note: str

    @property
    def context_len(self) -> int:
        return len(self.left_context) + len(self.right_context)

    @property
    def has_context(self) -> bool:
        return self.context_len > 0

    def to_candidate_dict(self) -> dict[str, Any]:
        return {
            "kana": self.kana,
            "entry_index": self.index,
            "left_context": self.left_context,
            "right_context": self.right_context,
            "source": self.source,
            "note": self.note,
        }


def _unwrap_entries(entries: Any) -> list[Any]:
    if isinstance(entries, dict) and isinstance(entries.get("entries"), list):
        return list(entries["entries"])
    if isinstance(entries, list):
        return list(entries)
    raise ValueError("词典须为词条列表，或包含 entries 列表的 JSON 对象。")


def _normalize_kana(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    # Normalize katakana -> hiragana while keeping internal spaces for multi-part names (e.g. "そらかど あお")
    parts = [readings._hiragana(p) for p in re.split(r"[\s　]+", cleaned) if p]
    return " ".join(parts)


def validate_lexicon(entries: Any) -> dict[str, Any]:
    """Validate lexicon entries and return normalized entries plus error/conflict/info reports."""
    raw_list = _unwrap_entries(entries)
    valid: list[NormalizedEntry] = []
    errors: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    overlaps: list[dict[str, Any]] = []
    homographs: list[dict[str, Any]] = []

    by_exact: dict[tuple[str, str, str, str], list[int]] = defaultdict(list)
    by_ctx_key: dict[tuple[str, str, str], list[NormalizedEntry]] = defaultdict(list)
    by_surface: dict[str, list[NormalizedEntry]] = defaultdict(list)

    for idx, item in enumerate(raw_list):
        if not isinstance(item, dict):
            errors.append({"entry_index": idx, "code": "invalid_type", "message": f"第 {idx + 1} 条词条不是对象"})
            continue
        surface = str(item.get("surface") or item.get("表记") or "").strip()
        kana_raw = str(item.get("kana") or item.get("假名") or "").strip()
        left_ctx = str(item.get("left_context") or item.get("左文") or "")
        right_ctx = str(item.get("right_context") or item.get("右文") or "")
        source = str(item.get("source") or item.get("来源") or "").strip()
        note = str(item.get("note") or item.get("备注") or "").strip()

        if not surface:
            errors.append({"entry_index": idx, "code": "empty_surface", "message": f"第 {idx + 1} 条词条缺少表记 (surface)"})
            continue
        if "\n" in surface or "\r" in surface or lyrics.TAG.search(surface):
            errors.append(
                {"entry_index": idx, "code": "invalid_surface", "message": f"第 {idx + 1} 条表记「{surface}」含换行或时间标签"}
            )
            continue
        if not kana_raw or not _KANA_WITH_SPACES_RE.fullmatch(kana_raw):
            errors.append(
                {"entry_index": idx, "code": "invalid_kana", "message": f"第 {idx + 1} 条词条「{surface}」的假名「{kana_raw}」无效"}
            )
            continue

        kana = _normalize_kana(kana_raw)
        if not kana or not readings.KANA.fullmatch(kana.replace(" ", "")):
            errors.append(
                {"entry_index": idx, "code": "invalid_kana", "message": f"第 {idx + 1} 条词条「{surface}」的假名无法规范化"}
            )
            continue

        norm = NormalizedEntry(
            index=idx,
            surface=surface,
            kana=kana,
            left_context=left_ctx,
            right_context=right_ctx,
            source=source,
            note=note,
        )
        exact_key = (surface, left_ctx, right_ctx, kana)
        if exact_key in by_exact:
            duplicates.append(
                {
                    "surface": surface,
                    "kana": kana,
                    "left_context": left_ctx,
                    "right_context": right_ctx,
                    "indices": [*by_exact[exact_key], idx],
                    "message": f"重复词条：「{surface}」→「{kana}」",
                }
            )
            by_exact[exact_key].append(idx)
            continue
        by_exact[exact_key].append(idx)
        valid.append(norm)
        by_ctx_key[(surface, left_ctx, right_ctx)].append(norm)
        by_surface[surface].append(norm)

    # Same-surface + same-context reading conflicts
    for (surf, lctx, rctx), group in by_ctx_key.items():
        distinct_kana = sorted({e.kana for e in group})
        if len(distinct_kana) > 1:
            conflicts.append(
                {
                    "surface": surf,
                    "left_context": lctx,
                    "right_context": rctx,
                    "readings": distinct_kana,
                    "indices": [e.index for e in group],
                    "message": f"同语境读音冲突：「{surf}」对应多个读音 {' / '.join(distinct_kana)}",
                }
            )

    # Context-separated homographs (informational)
    for surf, group in by_surface.items():
        distinct_kana = sorted({e.kana for e in group})
        if len(distinct_kana) > 1:
            homographs.append(
                {
                    "surface": surf,
                    "readings": distinct_kana,
                    "count": len(group),
                    "has_context_rules": any(e.has_context for e in group),
                }
            )

    # Overlapping surface prefixes/substrings (longer word shadows shorter word)
    surfaces = sorted(by_surface.keys(), key=lambda s: (-len(s), s))
    for i, longer in enumerate(surfaces):
        for shorter in surfaces[i + 1 :]:
            if len(shorter) < len(longer) and shorter in longer:
                overlaps.append(
                    {
                        "longer": longer,
                        "shorter": shorter,
                        "message": f"词条重叠：「{longer}」包含「{shorter}」，匹配时默认优先长词与更明确上下文",
                    }
                )

    return {
        "valid_count": len(valid),
        "total_input": len(raw_list),
        "valid_entries": valid,
        "errors": errors,
        "conflicts": conflicts,
        "duplicates": duplicates,
        "homographs": homographs,
        "overlaps": overlaps,
    }


def _collect_existing_protections(text: str) -> dict[int, dict[int, str]]:
    """Map ``row_number -> {char_offset: existing_reading}`` from manual @Ruby, @KMReading=, and [kana:]."""
    protected: dict[int, dict[int, str]] = defaultdict(dict)

    # 1. Existing @Ruby (time-scoped or global) and @KMReading= local entries via ruby_positions.index_text
    try:
        _lines_map, words = rp.index_text(text)
        for w in words:
            if w.reading:
                for pos in range(w.offset, w.offset + len(w.base)):
                    protected[w.row][pos] = w.reading
    except ValueError:
        pass

    # 2. Valid embedded [kana:] header readings via readings.embedded_readings
    headers: list[str] = []
    bodies: list[str] = []
    body_rows: list[int] = []
    for line_no, raw in enumerate(text.splitlines(), 1):
        b = lyrics.plain(raw)
        if readings.KANA_HEADER.match(b):
            headers.append(b)
        elif b.strip() and not b.lstrip().startswith("@") and not lyrics.META.fullmatch(b):
            bodies.append(b)
            body_rows.append(line_no)
    if headers:
        ev = readings.embedded_readings(headers, bodies, lambda _msg: None)
        for _base, by_reading in ev.items():
            for reading_val, spans in by_reading.items():
                for body_idx, start, end in spans:
                    if 0 <= body_idx < len(body_rows):
                        real_row = body_rows[body_idx]
                        for pos in range(start, end):
                            protected[real_row].setdefault(pos, reading_val)

    return protected


def _compute_okurigana_alignment(surface: str, kana: str) -> list[dict[str, Any]]:
    """Check if ``surface`` contains okurigana that cleanly aligns to Han runs via ``readings._align``."""
    compact_kana = kana.replace(" ", "")
    if not readings.HAN.search(surface):
        return []
    if readings.HAN.fullmatch(surface):
        return [{"start": 0, "end": len(surface), "kanji": surface, "kana": kana, "kind": "whole_kanji"}]
    parts = readings._align(surface, compact_kana)
    if not parts:
        return [{"start": 0, "end": len(surface), "kanji": surface, "kana": kana, "kind": "jukujikun_or_phrase"}]
    return [
        {"start": a, "end": b, "kanji": surface[a:b], "kana": k, "kind": "okurigana_aligned"}
        for a, b, k in parts
    ]


def find_suggestions(text: str, entries: Any) -> list[dict[str, Any]]:
    """Find offline reading suggestions in ``text`` using lexicon ``entries`` (read-only).

    Never modifies ``text`` or writes back to LRC. Returns a list of suggestion dicts with:
    ``line`` (1-based original line number), ``offset`` (0-based visible char index),
    ``end``, ``surface``, ``candidates``, ``status`` (``"suggest"`` | ``"ambiguous"`` | ``"skipped"``),
    ``adopted_kana``, ``existing_reading``, ``alignment``, and ``reason``.
    """
    validation = validate_lexicon(entries)
    valid_entries: list[NormalizedEntry] = validation["valid_entries"]
    if not valid_entries:
        return []

    protected = _collect_existing_protections(text)
    suggestions: list[dict[str, Any]] = []

    for row_num, body, _times in rp.lyric_rows(text):
        # Gather all context-satisfied entry hits keyed by exact character span (start, end)
        hits_by_span: dict[tuple[int, int], list[NormalizedEntry]] = defaultdict(list)
        for entry in valid_entries:
            s_len = len(entry.surface)
            pos = 0
            while True:
                found = body.find(entry.surface, pos)
                if found < 0:
                    break
                end = found + s_len
                left_ok = (not entry.left_context) or body[:found].endswith(entry.left_context)
                right_ok = (not entry.right_context) or body[end:].startswith(entry.right_context)
                if left_ok and right_ok:
                    hits_by_span[(found, end)].append(entry)
                pos = found + 1

        if not hits_by_span:
            continue

        # Rank spans: explicit context match > greater context length > longer surface > earlier offset
        def _span_rank(span: tuple[int, int]) -> tuple[int, int, int, int]:
            s0, s1 = span
            grp = hits_by_span[span]
            best_has_ctx = 1 if any(e.has_context for e in grp) else 0
            best_ctx_len = max(e.context_len for e in grp)
            return (-best_has_ctx, -best_ctx_len, -(s1 - s0), s0)

        ordered_spans = sorted(hits_by_span.keys(), key=_span_rank)
        claimed: dict[int, tuple[tuple[int, int], str]] = {}
        line_results: list[dict[str, Any]] = []
        row_prot = protected.get(row_num, {})

        for span in ordered_spans:
            s0, s1 = span
            surface = body[s0:s1]
            grp = hits_by_span[span]

            # Within the same exact span, keep only highest context-specificity tier
            max_ctx = max((1 if e.has_context else 0, e.context_len) for e in grp)
            top_entries = [e for e in grp if (1 if e.has_context else 0, e.context_len) == max_ctx]
            # Deduplicate candidates by kana preserving first entry metadata
            cand_by_kana: dict[str, NormalizedEntry] = {}
            for e in top_entries:
                cand_by_kana.setdefault(e.kana, e)
            candidates = [e.to_candidate_dict() for e in cand_by_kana.values()]

            # Check whether this span overlaps a higher-priority already claimed span
            shadowing = next((claimed[p] for p in range(s0, s1) if p in claimed), None)
            if shadowing is not None:
                win_span, win_surf = shadowing
                line_results.append(
                    {
                        "line": row_num,
                        "offset": s0,
                        "end": s1,
                        "surface": surface,
                        "candidates": candidates,
                        "status": "skipped",
                        "adopted_kana": None,
                        "existing_reading": None,
                        "alignment": [],
                        "reason": f"被更优先的长词或语境词条「{win_surf}」（{win_span[0]}–{win_span[1]}）覆盖",
                    }
                )
                continue

            # Check protection by existing manual @Ruby / @KMReading= / [kana:]
            # Preserve exact source character order rather than sorting alphabetically.
            existing_ordered: list[str] = []
            for p in range(s0, s1):
                if p in row_prot:
                    val = row_prot[p]
                    if not existing_ordered or existing_ordered[-1] != val:
                        existing_ordered.append(val)
            if existing_ordered:
                existing_str = "/".join(existing_ordered)
                # Claim span so shorter sub-entries don't suggest under protected word either
                for p in range(s0, s1):
                    claimed[p] = (span, surface)
                line_results.append(
                    {
                        "line": row_num,
                        "offset": s0,
                        "end": s1,
                        "surface": surface,
                        "candidates": candidates,
                        "status": "skipped",
                        "adopted_kana": None,
                        "existing_reading": existing_str,
                        "alignment": [],
                        "reason": f"已有人工 @Ruby 或既有注音「{existing_str}」保护，保持现有读音优先",
                    }
                )
                continue

            # Claim characters for this winning span
            for p in range(s0, s1):
                claimed[p] = (span, surface)

            if len(cand_by_kana) == 1:
                winner = next(iter(cand_by_kana.values()))
                why = (
                    f"命中语境词条（左文「{winner.left_context}」/右文「{winner.right_context}」）"
                    if winner.has_context
                    else "命中词典唯一候选"
                )
                if winner.source:
                    why += f" · 来源：{winner.source}"
                line_results.append(
                    {
                        "line": row_num,
                        "offset": s0,
                        "end": s1,
                        "surface": surface,
                        "candidates": candidates,
                        "status": "suggest",
                        "adopted_kana": winner.kana,
                        "existing_reading": None,
                        "alignment": _compute_okurigana_alignment(surface, winner.kana),
                        "reason": why,
                    }
                )
            else:
                line_results.append(
                    {
                        "line": row_num,
                        "offset": s0,
                        "end": s1,
                        "surface": surface,
                        "candidates": candidates,
                        "status": "ambiguous",
                        "adopted_kana": None,
                        "existing_reading": None,
                        "alignment": [],
                        "reason": f"同语境下存在 {len(cand_by_kana)} 个候选读音，需人工确认，禁止自动猜读",
                    }
                )

        line_results.sort(key=lambda r: (r["offset"], -(r["end"] - r["offset"])))
        suggestions.extend(line_results)

    return suggestions


def analyze_lyrics(text: str, entries: Any) -> dict[str, Any]:
    """Run lexicon validation and suggestion discovery together, returning JSON-serializable report."""
    val = validate_lexicon(entries)
    sugs = find_suggestions(text, entries)
    return {
        "lexicon": {
            "total_input": val["total_input"],
            "valid_count": val["valid_count"],
            "errors": val["errors"],
            "conflicts": val["conflicts"],
            "duplicates": val["duplicates"],
            "homographs": val["homographs"],
            "overlaps": val["overlaps"],
        },
        "summary": {
            "total_matches": len(sugs),
            "suggest": sum(1 for s in sugs if s["status"] == "suggest"),
            "ambiguous": sum(1 for s in sugs if s["status"] == "ambiguous"),
            "skipped": sum(1 for s in sugs if s["status"] == "skipped"),
        },
        "suggestions": sugs,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="歌紡ぎ · 个人读音词典校验与离线歌词读音校对建议（只读，禁止写回 LRC）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="校验个人读音词典并输出冲突与重叠报告")
    p_val.add_argument("lexicon", type=Path, help="个人读音词典 JSON 路径")
    p_val.add_argument("--output", type=Path, default=None, help="可选：另存 JSON 报告至新文件")

    p_chk = sub.add_parser("check", help="对照词典与歌词生成离线校对建议 JSON（不修改 LRC）")
    p_chk.add_argument("lexicon", type=Path, help="个人读音词典 JSON 路径")
    p_chk.add_argument("lyrics_file", type=Path, help="歌词或 LRC 文件路径（只读）")
    p_chk.add_argument("--output", type=Path, default=None, help="可选：另存 JSON 建议至新文件")

    args = parser.parse_args(argv)
    try:
        if args.output is not None and args.output.exists():
            raise FileExistsError(f"输出路径已存在，拒绝覆盖：{args.output}")
        lex_path = args.lexicon.resolve()
        if not lex_path.is_file():
            raise FileNotFoundError(f"找不到词典文件：{lex_path}")
        lex_data = json.loads(lex_path.read_text(encoding="utf-8-sig"))

        if args.command == "validate":
            res = validate_lexicon(lex_data)
            res.pop("valid_entries", None)
        else:
            lrc_path = args.lyrics_file.resolve()
            if not lrc_path.is_file():
                raise FileNotFoundError(f"找不到歌词文件：{lrc_path}")
            text = lyrics.read_text(lrc_path)[0]
            res = analyze_lyrics(text, lex_data)

        payload = json.dumps(res, ensure_ascii=False, indent=2)
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as fh:
                fh.write(payload + "\n")
        print(payload)
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
