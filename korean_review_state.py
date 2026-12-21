"""Persist and restore per-occurrence Korean "keep Hangul" review decisions.

This module serializes unresolved ``korean_mixed.Occurrence`` items that the
user explicitly chose to keep as Hangul, and restores them strictly against the
current song's review occurrences when reopening a project.

It never modifies lyrics or runs Hanja conversion.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from korean_mixed import Occurrence

SCHEMA_VERSION = 1

_Signature = tuple[int, int, str, str, tuple[str, ...], str]


def _is_int(value: Any) -> bool:
    return type(value) is int


def _valid_options(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, (list, tuple)) or not value:
        return None
    opts: list[str] = []
    for opt in value:
        if not isinstance(opt, str) or not opt:
            return None
        opts.append(opt)
    return tuple(opts)


def _occurrence_signature(item: Any) -> _Signature | None:
    """Return a canonical match signature for an unresolved Occurrence, or None."""
    if not isinstance(item, Occurrence):
        return None
    if not isinstance(item.chosen, str) or item.chosen != "":
        return None
    if not _is_int(item.row) or item.row < 1:
        return None
    if not _is_int(item.offset) or item.offset < 0:
        return None
    if not isinstance(item.word, str) or not item.word:
        return None
    if not isinstance(item.stem, str) or not item.stem:
        return None
    if not item.word.startswith(item.stem):
        return None
    options = _valid_options(item.options)
    if options is None:
        return None
    if not isinstance(item.context, str):
        return None
    return (item.row, item.offset, item.word, item.stem, options, item.context)


def _record_signature(entry: Any) -> _Signature | None:
    """Validate a serialized kept-Hangul record and return its signature, or None."""
    if not isinstance(entry, Mapping):
        return None
    if "chosen" in entry:
        chosen = entry["chosen"]
        if not isinstance(chosen, str) or chosen != "":
            return None
    row = entry.get("row")
    offset = entry.get("offset")
    word = entry.get("word")
    stem = entry.get("stem")
    options = _valid_options(entry.get("options"))
    context = entry.get("context")
    if not _is_int(row) or row < 1:
        return None
    if not _is_int(offset) or offset < 0:
        return None
    if not isinstance(word, str) or not word:
        return None
    if not isinstance(stem, str) or not stem:
        return None
    if not word.startswith(stem):
        return None
    if options is None:
        return None
    if not isinstance(context, str):
        return None
    return (row, offset, word, stem, options, context)


def dump_kept(items: Iterable[Occurrence] | None) -> dict[str, Any]:
    """Export kept-Hangul occurrences as a versioned, deduplicated, stably sorted JSON dict.

    Only unresolved ``Occurrence`` entries (``chosen == ""``) are exported.
    Only the minimal fields needed for strict per-occurrence matching are saved;
    full lyrics are never stored.
    """
    unique: set[_Signature] = set()
    if items is not None:
        for item in items:
            sig = _occurrence_signature(item)
            if sig is not None:
                unique.add(sig)

    ordered = sorted(unique)
    kept = [
        {
            "row": row,
            "offset": offset,
            "word": word,
            "stem": stem,
            "options": list(options),
            "context": context,
        }
        for row, offset, word, stem, options, context in ordered
    ]
    return {
        "version": SCHEMA_VERSION,
        "kept": kept,
    }


def restore_kept(
    payload: Any,
    current_items: Iterable[Occurrence] | None,
) -> set[Occurrence]:
    """Restore kept-Hangul decisions matching ``current_items`` strictly per occurrence.

    Returns a set containing the exact ``Occurrence`` instances from
    ``current_items`` whose row, plain-text offset, surface word, stem,
    candidate options, and adjacent-word context all match a saved record and
    which remain unresolved (``chosen == ""``).

    Missing/unknown schema versions, malformed payloads, corrupted entries,
    stale positions, resolved/chosen items, and disambiguated items are safely
    skipped without raising.
    """
    if not isinstance(payload, Mapping):
        return set()
    version = payload.get("version")
    if not _is_int(version) or version != SCHEMA_VERSION:
        return set()
    records = payload.get("kept")
    if not isinstance(records, list):
        return set()
    if current_items is None:
        return set()

    current_by_sig: dict[_Signature, Occurrence] = {}
    for item in current_items:
        sig = _occurrence_signature(item)
        if sig is not None:
            current_by_sig.setdefault(sig, item)

    if not current_by_sig:
        return set()

    restored: set[Occurrence] = set()
    for entry in records:
        sig = _record_signature(entry)
        if sig is None:
            continue
        matched = current_by_sig.get(sig)
        if matched is not None:
            restored.add(matched)
    return restored
