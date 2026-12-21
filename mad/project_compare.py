"""Pure-function structural comparison of normalized MAD timeline projects.

Compares two already-normalized ``utatsumugi.timeline.v1`` project dicts (from
``mad.project_ir.normalize_project`` or ``from_legacy_timeline``) after
save/reopen without mutating inputs, accessing the filesystem, or importing Qt.

Checks stable IDs, ordering, duplicates (never silently overwriting), missing/
added items, broken media references, Windows-equivalent paths, exact frame
numbers, serialization-precision floats, clip properties (speed, scale,
opacity, effects, transitions, locked), audio tracks (sync, gain, mute, solo,
loudness), markers, and review metadata while ignoring save timestamps, caches,
edit logs, and UI state.
"""
from __future__ import annotations

from collections.abc import Mapping
import math
import ntpath
from typing import Any

SCHEMA_VERSION = 1

_COMPAT_SCHEMAS: frozenset[str] = frozenset(
    {"utatsumugi.timeline.v1", "karaokemad.timeline.v1"}
)

# Non-editing top-level keys ignored during save/reopen comparison.
IGNORED_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {
        "updated_at",
        "saved_at",
        "created_at",
        "modified_at",
        "last_opened_at",
        "timestamp",
        "agent_log",
        "ui",
        "ui_state",
        "view_state",
        "viewport",
        "selection",
        "playhead",
        "playhead_frame",
        "zoom",
        "scroll",
        "cache",
        "caches",
        "cache_dir",
        "cache_path",
        "thumbnails",
        "thumbnail_cache",
        "waveform_cache",
        "preview_cache",
        "proxy_cache",
        "disk_mtime_ns",
        "dirty",
    }
)

# Non-editing cache / timestamp / UI keys ignored inside metadata and nested review dicts.
IGNORED_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "source_format",
        "library_json",
        "shots_json",
        "updated_at",
        "saved_at",
        "created_at",
        "modified_at",
        "analyzed_at",
        "last_run_at",
        "cache",
        "caches",
        "cache_dir",
        "cache_path",
        "cache_version",
        "feature_cache",
        "thumbnails",
        "thumbnail_cache",
        "contact_sheets",
        "waveform_cache",
        "preview_cache",
        "proxy_cache",
        "ui",
        "ui_state",
        "view_state",
        "viewport",
        "selection",
        "playhead",
        "playhead_frame",
        "zoom",
        "scroll",
        "panel_state",
        "window_state",
    }
)

# Metadata keys containing path strings or path lists that use Windows path equivalence.
_METADATA_PATH_KEYS: frozenset[str] = frozenset(
    {
        "lyrics_file",
        "path",
        "original",
        "references",
        "avoid_references",
        "bound_sources",
    }
)

# Float comparison tolerances matched to mad/project_ir.py serialization rounding:
# - 4-decimal fields (duration_sec, offset_sec, source_in_sec): half-ULP = 5e-5 -> 6e-5
# - 3-decimal fields (marker time/duration): half-ULP = 5e-4 -> 6e-4
# - 2-decimal fields (gain_db, lufs, true_peak_dbtp, sync_confidence): half-ULP = 5e-3 -> 6e-3
# - unrounded float fields (fps, scale, opacity, speed, bpm, effect_params): 1e-4
_TOL_SEC_4 = 6e-5
_TOL_SEC_3 = 6e-4
_TOL_DB_2 = 6e-3
_TOL_FLOAT = 1e-4


def _normalize_win_path(value: Any) -> str:
    """Pure string Windows path spelling normalization (no disk I/O, never basename-only)."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if text.startswith("\\\\?\\UNC\\") or text.startswith("\\\\?\\unc\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    text = text.replace("/", "\\")
    norm = ntpath.normpath(text)
    if norm == "." and text not in (".", ".\\"):
        return ""
    return norm.casefold()


def _json_safe(value: Any) -> Any:
    """Convert any value to a JSON-compatible copy without mutating inputs."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


def _is_number(value: Any) -> bool:
    return type(value) in (int, float)


def _floats_equal(a: Any, b: Any, tol: float) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    if not (_is_number(a) and _is_number(b)):
        return a == b
    fa, fb = float(a), float(b)
    if not (math.isfinite(fa) and math.isfinite(fb)):
        return False
    return abs(fa - fb) <= tol


def _ints_equal(a: Any, b: Any) -> bool:
    if a is None and b is None:
        return True
    if type(a) is int and type(b) is int:
        return a == b
    return False


def _bools_equal(a: Any, b: Any) -> bool:
    return type(a) is bool and type(b) is bool and a == b


def _add_change(
    changes: list[dict[str, Any]],
    *,
    kind: str,
    object_id: str,
    path: str,
    before: Any,
    after: Any,
    summary: str,
) -> None:
    changes.append(
        {
            "kind": kind,
            "object_id": object_id,
            "path": path,
            "before": _json_safe(before),
            "after": _json_safe(after),
            "summary": summary,
        }
    )


def _compare_path_field(
    changes: list[dict[str, Any]],
    *,
    object_id: str,
    path: str,
    before: Any,
    after: Any,
    label: str,
) -> None:
    if _normalize_win_path(before) != _normalize_win_path(after):
        _add_change(
            changes,
            kind="modified",
            object_id=object_id,
            path=path,
            before=before,
            after=after,
            summary=f"{label}路径变化：{before!r} -> {after!r}",
        )


def _compare_int_field(
    changes: list[dict[str, Any]],
    *,
    object_id: str,
    path: str,
    before: Any,
    after: Any,
    label: str,
) -> None:
    if not _ints_equal(before, after):
        _add_change(
            changes,
            kind="modified",
            object_id=object_id,
            path=path,
            before=before,
            after=after,
            summary=f"{label}变化：{before} -> {after}",
        )


def _compare_float_field(
    changes: list[dict[str, Any]],
    *,
    object_id: str,
    path: str,
    before: Any,
    after: Any,
    tol: float,
    label: str,
) -> None:
    if not _floats_equal(before, after, tol):
        _add_change(
            changes,
            kind="modified",
            object_id=object_id,
            path=path,
            before=before,
            after=after,
            summary=f"{label}变化：{before} -> {after}",
        )


def _compare_bool_field(
    changes: list[dict[str, Any]],
    *,
    object_id: str,
    path: str,
    before: Any,
    after: Any,
    label: str,
) -> None:
    if not _bools_equal(before, after):
        _add_change(
            changes,
            kind="modified",
            object_id=object_id,
            path=path,
            before=before,
            after=after,
            summary=f"{label}变化：{before} -> {after}",
        )


def _compare_str_field(
    changes: list[dict[str, Any]],
    *,
    object_id: str,
    path: str,
    before: Any,
    after: Any,
    label: str,
) -> None:
    sb = "" if before is None else str(before)
    sa = "" if after is None else str(after)
    if sb != sa:
        _add_change(
            changes,
            kind="modified",
            object_id=object_id,
            path=path,
            before=sb,
            after=sa,
            summary=f"{label}变化：{sb!r} -> {sa!r}",
        )


def _is_only_ignored(value: Any, ignored_keys: frozenset[str]) -> bool:
    """Return True when ``value`` is a Mapping containing only ignored cache/UI keys."""
    if not isinstance(value, Mapping):
        return False
    for key, subval in value.items():
        if str(key) in ignored_keys:
            continue
        if not _is_only_ignored(subval, ignored_keys):
            return False
    return True


def _compare_generic(
    changes: list[dict[str, Any]],
    *,
    object_id: str,
    path: str,
    before: Any,
    after: Any,
    label: str,
    ignored_keys: frozenset[str] = frozenset(),
    path_keys: frozenset[str] = frozenset(),
    tol: float = _TOL_FLOAT,
) -> None:
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        keys = sorted(
            (set(before.keys()) | set(after.keys())) - set(ignored_keys),
            key=str,
        )
        for key in keys:
            k_str = str(key)
            sub_path = f"{path}.{k_str}"
            in_b = key in before
            in_a = key in after
            if not in_b:
                if _is_only_ignored(after[key], ignored_keys):
                    continue
                _add_change(
                    changes,
                    kind="added",
                    object_id=object_id,
                    path=sub_path,
                    before=None,
                    after=after[key],
                    summary=f"{label}新增字段 {k_str}",
                )
            elif not in_a:
                if _is_only_ignored(before[key], ignored_keys):
                    continue
                _add_change(
                    changes,
                    kind="removed",
                    object_id=object_id,
                    path=sub_path,
                    before=before[key],
                    after=None,
                    summary=f"{label}缺失字段 {k_str}",
                )
            elif k_str in path_keys:
                bv, av = before[key], after[key]
                if isinstance(bv, list) and isinstance(av, list):
                    nb = [_normalize_win_path(x) for x in bv]
                    na = [_normalize_win_path(x) for x in av]
                    if nb != na:
                        _add_change(
                            changes,
                            kind="modified",
                            object_id=object_id,
                            path=sub_path,
                            before=bv,
                            after=av,
                            summary=f"{label}.{k_str} 路径列表变化",
                        )
                elif isinstance(bv, str) and isinstance(av, str):
                    _compare_path_field(
                        changes,
                        object_id=object_id,
                        path=sub_path,
                        before=bv,
                        after=av,
                        label=f"{label}.{k_str}",
                    )
                else:
                    _compare_generic(
                        changes,
                        object_id=object_id,
                        path=sub_path,
                        before=bv,
                        after=av,
                        label=f"{label}.{k_str}",
                        ignored_keys=ignored_keys,
                        path_keys=path_keys,
                        tol=tol,
                    )
            else:
                _compare_generic(
                    changes,
                    object_id=object_id,
                    path=sub_path,
                    before=before[key],
                    after=after[key],
                    label=f"{label}.{k_str}",
                    ignored_keys=ignored_keys,
                    path_keys=path_keys,
                    tol=tol,
                )
        return

    if isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            _add_change(
                changes,
                kind="modified",
                object_id=object_id,
                path=path,
                before=before,
                after=after,
                summary=f"{label}列表长度变化：{len(before)} -> {len(after)}",
            )
            return
        for idx, (bv, av) in enumerate(zip(before, after)):
            _compare_generic(
                changes,
                object_id=object_id,
                path=f"{path}[{idx}]",
                before=bv,
                after=av,
                label=f"{label}[{idx}]",
                ignored_keys=ignored_keys,
                path_keys=path_keys,
                tol=tol,
            )
        return

    if _is_number(before) and _is_number(after):
        if not _floats_equal(before, after, tol):
            _add_change(
                changes,
                kind="modified",
                object_id=object_id,
                path=path,
                before=before,
                after=after,
                summary=f"{label}变化：{before} -> {after}",
            )
        return

    if type(before) is not type(after) or before != after:
        _add_change(
            changes,
            kind="modified",
            object_id=object_id,
            path=path,
            before=before,
            after=after,
            summary=f"{label}变化：{before!r} -> {after!r}",
        )


def _index_by_id(
    items: Any,
    *,
    collection_path: str,
    side_label: str,
    changes: list[dict[str, Any]],
) -> tuple[list[str], dict[str, list[tuple[int, Mapping[str, Any]]]]]:
    """Index a sequence of dict objects by ``id`` without silently overwriting duplicates."""
    order: list[str] = []
    grouped: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    if not isinstance(items, list):
        _add_change(
            changes,
            kind="invalid_reference",
            object_id=collection_path,
            path=collection_path,
            before=side_label if side_label == "before" else None,
            after=side_label if side_label == "after" else None,
            summary=f"{side_label} 的 {collection_path} 不是列表",
        )
        return order, grouped

    for pos, item in enumerate(items):
        if not isinstance(item, Mapping):
            _add_change(
                changes,
                kind="missing_id",
                object_id=f"{collection_path}[{pos}]",
                path=f"{collection_path}[{pos}]",
                before=item if side_label == "before" else None,
                after=item if side_label == "after" else None,
                summary=f"{side_label} 的 {collection_path}[{pos}] 不是对象",
            )
            continue
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            _add_change(
                changes,
                kind="missing_id",
                object_id=f"{collection_path}[{pos}]",
                path=f"{collection_path}[{pos}].id",
                before=raw_id if side_label == "before" else None,
                after=raw_id if side_label == "after" else None,
                summary=f"{side_label} 的 {collection_path}[{pos}] 缺少有效 id",
            )
            continue
        oid = raw_id
        order.append(oid)
        grouped.setdefault(oid, []).append((pos, item))

    for oid, entries in grouped.items():
        if len(entries) > 1:
            indices = [pos for pos, _ in entries]
            _add_change(
                changes,
                kind="duplicate_id",
                object_id=oid,
                path=collection_path,
                before=indices if side_label == "before" else None,
                after=indices if side_label == "after" else None,
                summary=f"{side_label} 的 {collection_path} 存在重复 id {oid!r}（索引 {indices}）",
            )

    return order, grouped


def _compare_id_collection(
    before_items: Any,
    after_items: Any,
    *,
    collection_path: str,
    collection_id: str,
    item_label: str,
    summarize_item: Any,
    compare_pair: Any,
    changes: list[dict[str, Any]],
) -> None:
    b_order, b_map = _index_by_id(
        before_items, collection_path=collection_path, side_label="before", changes=changes
    )
    a_order, a_map = _index_by_id(
        after_items, collection_path=collection_path, side_label="after", changes=changes
    )

    b_seen: list[str] = []
    for oid in b_order:
        if oid not in b_seen:
            b_seen.append(oid)
    a_seen: list[str] = []
    for oid in a_order:
        if oid not in a_seen:
            a_seen.append(oid)

    b_set = set(b_map.keys())
    a_set = set(a_map.keys())

    # Removed items
    for oid in b_seen:
        if oid not in a_set:
            for occ_idx, (_pos, item) in enumerate(b_map[oid]):
                suffix = f"#{occ_idx + 1}" if len(b_map[oid]) > 1 else ""
                _add_change(
                    changes,
                    kind="removed",
                    object_id=oid,
                    path=f"{collection_path}[{oid}{suffix}]",
                    before=summarize_item(item),
                    after=None,
                    summary=f"{item_label} {oid}{suffix} 丢失",
                )

    # Added items
    for oid in a_seen:
        if oid not in b_set:
            for occ_idx, (_pos, item) in enumerate(a_map[oid]):
                suffix = f"#{occ_idx + 1}" if len(a_map[oid]) > 1 else ""
                _add_change(
                    changes,
                    kind="added",
                    object_id=oid,
                    path=f"{collection_path}[{oid}{suffix}]",
                    before=None,
                    after=summarize_item(item),
                    summary=f"新增{item_label} {oid}{suffix}",
                )

    # Order comparison among shared unique IDs
    b_common = [oid for oid in b_seen if oid in a_set]
    a_common = [oid for oid in a_seen if oid in b_set]
    if b_common != a_common:
        _add_change(
            changes,
            kind="reordered",
            object_id=collection_id,
            path=f"{collection_path}.order",
            before=b_common,
            after=a_common,
            summary=f"{item_label}顺序发生变化",
        )

    # Pairwise field comparison for shared IDs (all occurrences preserved, no overwrite)
    for oid in b_common:
        b_list = b_map[oid]
        a_list = a_map[oid]
        shared_len = min(len(b_list), len(a_list))
        multi = len(b_list) > 1 or len(a_list) > 1
        for occ_idx in range(shared_len):
            suffix = f"#{occ_idx + 1}" if multi else ""
            item_path = f"{collection_path}[{oid}{suffix}]"
            compare_pair(oid, item_path, b_list[occ_idx][1], a_list[occ_idx][1])
        for occ_idx in range(shared_len, len(b_list)):
            suffix = f"#{occ_idx + 1}"
            _add_change(
                changes,
                kind="removed",
                object_id=oid,
                path=f"{collection_path}[{oid}{suffix}]",
                before=summarize_item(b_list[occ_idx][1]),
                after=None,
                summary=f"重复{item_label} {oid}{suffix} 丢失",
            )
        for occ_idx in range(shared_len, len(a_list)):
            suffix = f"#{occ_idx + 1}"
            _add_change(
                changes,
                kind="added",
                object_id=oid,
                path=f"{collection_path}[{oid}{suffix}]",
                before=None,
                after=summarize_item(a_list[occ_idx][1]),
                summary=f"新增重复{item_label} {oid}{suffix}",
            )


def _summarize_video_media(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "original": item.get("original"),
        "path": item.get("path"),
        "width": item.get("width"),
        "height": item.get("height"),
        "fps": item.get("fps"),
        "duration_frames": item.get("duration_frames"),
    }


def _summarize_audio_media(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "original": item.get("original"),
        "path": item.get("path"),
        "sample_rate": item.get("sample_rate"),
        "channels": item.get("channels"),
        "duration_sec": item.get("duration_sec"),
    }


def _summarize_clip(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "shot": item.get("shot"),
        "source": item.get("source"),
        "media_id": item.get("media_id"),
        "start": item.get("start"),
        "length": item.get("length"),
        "frame": item.get("frame"),
        "speed": item.get("speed"),
        "scale": item.get("scale"),
        "effect": item.get("effect"),
        "locked": item.get("locked"),
    }


def _summarize_video_track(item: Mapping[str, Any]) -> dict[str, Any]:
    clips = item.get("clips")
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "locked": item.get("locked"),
        "muted": item.get("muted"),
        "clip_count": len(clips) if isinstance(clips, list) else 0,
    }


def _summarize_audio_track(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "role": item.get("role"),
        "path": item.get("path"),
        "original": item.get("original"),
        "offset_sec": item.get("offset_sec"),
        "source_in_sec": item.get("source_in_sec"),
        "duration_sec": item.get("duration_sec"),
        "gain_db": item.get("gain_db"),
        "mute": item.get("mute"),
        "solo": item.get("solo"),
    }


def _summarize_marker(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "time": item.get("time"),
        "duration": item.get("duration"),
        "name": item.get("name"),
        "kind": item.get("kind"),
        "color": item.get("color"),
    }


def _check_references(
    project: Mapping[str, Any],
    *,
    side_label: str,
    changes: list[dict[str, Any]],
) -> None:
    """Detect broken clip->media references, missing audio track paths, and cross-track duplicate clip IDs."""
    media = project.get("media") if isinstance(project.get("media"), Mapping) else {}
    videos = media.get("videos") if isinstance(media.get("videos"), list) else []
    video_ids: set[str] = set()
    index_to_id: dict[int, str] = {}
    for idx, v in enumerate(videos):
        if isinstance(v, Mapping) and isinstance(v.get("id"), str) and v["id"]:
            video_ids.add(v["id"])
            index_to_id[idx] = v["id"]

    tracks = project.get("tracks") if isinstance(project.get("tracks"), Mapping) else {}
    vtracks = tracks.get("video") if isinstance(tracks.get("video"), list) else []
    global_clip_locs: dict[str, list[str]] = {}

    for t_idx, vt in enumerate(vtracks):
        if not isinstance(vt, Mapping):
            continue
        tid = str(vt.get("id") or f"V{t_idx + 1}")
        clips = vt.get("clips") if isinstance(vt.get("clips"), list) else []
        for c_idx, clip in enumerate(clips):
            if not isinstance(clip, Mapping):
                continue
            cid = str(clip.get("id") or f"clip#{c_idx}")
            cpath = f"tracks.video[{tid}].clips[{cid}]"
            if isinstance(clip.get("id"), str) and clip["id"]:
                global_clip_locs.setdefault(clip["id"], []).append(f"{tid}[{c_idx}]")

            src = clip.get("source")
            mid = clip.get("media_id")
            src_valid = type(src) is int and 0 <= src < len(videos)
            if not src_valid:
                _add_change(
                    changes,
                    kind="invalid_reference",
                    object_id=cid,
                    path=f"{cpath}.source",
                    before=src if side_label == "before" else None,
                    after=src if side_label == "after" else None,
                    summary=f"{side_label} 片段 {cid} 的素材索引 source={src!r} 越界（共 {len(videos)} 个视频素材）",
                )
            if not isinstance(mid, str) or mid not in video_ids:
                _add_change(
                    changes,
                    kind="invalid_reference",
                    object_id=cid,
                    path=f"{cpath}.media_id",
                    before=mid if side_label == "before" else None,
                    after=mid if side_label == "after" else None,
                    summary=f"{side_label} 片段 {cid} 引用的素材 media_id={mid!r} 不存在",
                )
            elif src_valid and index_to_id.get(src) != mid:
                _add_change(
                    changes,
                    kind="invalid_reference",
                    object_id=cid,
                    path=f"{cpath}.media_id",
                    before={"source": src, "media_id": mid} if side_label == "before" else None,
                    after={"source": src, "media_id": mid} if side_label == "after" else None,
                    summary=(
                        f"{side_label} 片段 {cid} 的 source={src}（对应 {index_to_id.get(src)!r}）"
                        f" 与 media_id={mid!r} 指向不一致"
                    ),
                )

    for cid, locs in global_clip_locs.items():
        tracks_hit = {loc.split("[", 1)[0] for loc in locs}
        if len(tracks_hit) > 1:
            _add_change(
                changes,
                kind="duplicate_id",
                object_id=cid,
                path="tracks.video",
                before=locs if side_label == "before" else None,
                after=locs if side_label == "after" else None,
                summary=f"{side_label} 跨视频轨存在重复片段 id {cid!r}（位置 {locs}）",
            )


def compare_projects(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare two normalized MAD timeline project dicts and return structured diffs.

    Pure function: never modifies ``before`` or ``after``, never reads or writes
    disk, and never imports Qt.
    """
    if not isinstance(before, Mapping):
        raise TypeError(f"before 必须是工程字典，收到 {type(before).__name__}")
    if not isinstance(after, Mapping):
        raise TypeError(f"after 必须是工程字典，收到 {type(after).__name__}")

    changes: list[dict[str, Any]] = []

    # 1. Project-level schema, frame rate, resolution, audio rate, duration, BPM
    b_schema = str(before.get("schema") or "")
    a_schema = str(after.get("schema") or "")
    if b_schema != a_schema and not (b_schema in _COMPAT_SCHEMAS and a_schema in _COMPAT_SCHEMAS):
        _add_change(
            changes,
            kind="modified",
            object_id="project",
            path="schema",
            before=b_schema,
            after=a_schema,
            summary=f"工程 schema 变化：{b_schema!r} -> {a_schema!r}",
        )

    b_fps = before.get("fps") if isinstance(before.get("fps"), Mapping) else {}
    a_fps = after.get("fps") if isinstance(after.get("fps"), Mapping) else {}
    _compare_int_field(
        changes,
        object_id="project",
        path="fps.num",
        before=b_fps.get("num"),
        after=a_fps.get("num"),
        label="工程帧率分子",
    )
    _compare_int_field(
        changes,
        object_id="project",
        path="fps.den",
        before=b_fps.get("den"),
        after=a_fps.get("den"),
        label="工程帧率分母",
    )

    b_res = before.get("resolution") if isinstance(before.get("resolution"), Mapping) else {}
    a_res = after.get("resolution") if isinstance(after.get("resolution"), Mapping) else {}
    _compare_int_field(
        changes,
        object_id="project",
        path="resolution.width",
        before=b_res.get("width"),
        after=a_res.get("width"),
        label="画幅宽度",
    )
    _compare_int_field(
        changes,
        object_id="project",
        path="resolution.height",
        before=b_res.get("height"),
        after=a_res.get("height"),
        label="画幅高度",
    )

    _compare_int_field(
        changes,
        object_id="project",
        path="sample_rate",
        before=before.get("sample_rate"),
        after=after.get("sample_rate"),
        label="采样率",
    )
    _compare_int_field(
        changes,
        object_id="project",
        path="duration_frames",
        before=before.get("duration_frames"),
        after=after.get("duration_frames"),
        label="总帧数",
    )
    _compare_float_field(
        changes,
        object_id="project",
        path="duration_sec",
        before=before.get("duration_sec"),
        after=after.get("duration_sec"),
        tol=_TOL_SEC_4,
        label="总时长(秒)",
    )
    _compare_float_field(
        changes,
        object_id="project",
        path="bpm",
        before=before.get("bpm"),
        after=after.get("bpm"),
        tol=_TOL_FLOAT,
        label="BPM",
    )

    # 2. Media: videos & audios
    b_media = before.get("media") if isinstance(before.get("media"), Mapping) else {}
    a_media = after.get("media") if isinstance(after.get("media"), Mapping) else {}

    def _compare_video_media(oid: str, item_path: str, bv: Mapping[str, Any], av: Mapping[str, Any]) -> None:
        _compare_path_field(
            changes, object_id=oid, path=f"{item_path}.original",
            before=bv.get("original"), after=av.get("original"), label=f"素材 {oid} 原始",
        )
        _compare_path_field(
            changes, object_id=oid, path=f"{item_path}.path",
            before=bv.get("path"), after=av.get("path"), label=f"素材 {oid} 代理/播放",
        )
        _compare_float_field(
            changes, object_id=oid, path=f"{item_path}.fps",
            before=bv.get("fps"), after=av.get("fps"), tol=_TOL_FLOAT, label=f"素材 {oid} 帧率",
        )
        _compare_int_field(
            changes, object_id=oid, path=f"{item_path}.width",
            before=bv.get("width"), after=av.get("width"), label=f"素材 {oid} 宽度",
        )
        _compare_int_field(
            changes, object_id=oid, path=f"{item_path}.height",
            before=bv.get("height"), after=av.get("height"), label=f"素材 {oid} 高度",
        )
        _compare_int_field(
            changes, object_id=oid, path=f"{item_path}.duration_frames",
            before=bv.get("duration_frames"), after=av.get("duration_frames"), label=f"素材 {oid} 帧数",
        )

    _compare_id_collection(
        b_media.get("videos", []),
        a_media.get("videos", []),
        collection_path="media.videos",
        collection_id="media.videos",
        item_label="视频素材",
        summarize_item=_summarize_video_media,
        compare_pair=_compare_video_media,
        changes=changes,
    )

    def _compare_audio_media(oid: str, item_path: str, ba: Mapping[str, Any], aa: Mapping[str, Any]) -> None:
        _compare_path_field(
            changes, object_id=oid, path=f"{item_path}.original",
            before=ba.get("original"), after=aa.get("original"), label=f"音频素材 {oid} 原始",
        )
        _compare_path_field(
            changes, object_id=oid, path=f"{item_path}.path",
            before=ba.get("path"), after=aa.get("path"), label=f"音频素材 {oid} 播放",
        )
        _compare_int_field(
            changes, object_id=oid, path=f"{item_path}.sample_rate",
            before=ba.get("sample_rate"), after=aa.get("sample_rate"), label=f"音频素材 {oid} 采样率",
        )
        _compare_int_field(
            changes, object_id=oid, path=f"{item_path}.channels",
            before=ba.get("channels"), after=aa.get("channels"), label=f"音频素材 {oid} 声道数",
        )
        _compare_float_field(
            changes, object_id=oid, path=f"{item_path}.duration_sec",
            before=ba.get("duration_sec"), after=aa.get("duration_sec"),
            tol=_TOL_SEC_4, label=f"音频素材 {oid} 时长",
        )

    _compare_id_collection(
        b_media.get("audios", []),
        a_media.get("audios", []),
        collection_path="media.audios",
        collection_id="media.audios",
        item_label="音频素材",
        summarize_item=_summarize_audio_media,
        compare_pair=_compare_audio_media,
        changes=changes,
    )

    # 3. Video tracks and clips
    b_tracks = before.get("tracks") if isinstance(before.get("tracks"), Mapping) else {}
    a_tracks = after.get("tracks") if isinstance(after.get("tracks"), Mapping) else {}

    def _compare_clip(cid: str, cpath: str, bc: Mapping[str, Any], ac: Mapping[str, Any]) -> None:
        locked_prefix = "锁定片段 " if (bc.get("locked") is True or ac.get("locked") is True) else "片段 "
        _compare_str_field(
            changes, object_id=cid, path=f"{cpath}.shot",
            before=bc.get("shot"), after=ac.get("shot"), label=f"{locked_prefix}{cid} 镜头号",
        )
        _compare_int_field(
            changes, object_id=cid, path=f"{cpath}.source",
            before=bc.get("source"), after=ac.get("source"), label=f"{locked_prefix}{cid} 素材索引",
        )
        _compare_str_field(
            changes, object_id=cid, path=f"{cpath}.media_id",
            before=bc.get("media_id"), after=ac.get("media_id"), label=f"{locked_prefix}{cid} 素材引用",
        )
        _compare_int_field(
            changes, object_id=cid, path=f"{cpath}.start",
            before=bc.get("start"), after=ac.get("start"), label=f"{locked_prefix}{cid} 时间线起点帧",
        )
        _compare_int_field(
            changes, object_id=cid, path=f"{cpath}.length",
            before=bc.get("length"), after=ac.get("length"), label=f"{locked_prefix}{cid} 长度帧数",
        )
        _compare_int_field(
            changes, object_id=cid, path=f"{cpath}.frame",
            before=bc.get("frame"), after=ac.get("frame"), label=f"{locked_prefix}{cid} 源入点帧",
        )
        _compare_str_field(
            changes, object_id=cid, path=f"{cpath}.effect",
            before=bc.get("effect"), after=ac.get("effect"), label=f"{locked_prefix}{cid} 效果类型",
        )
        _compare_generic(
            changes, object_id=cid, path=f"{cpath}.effect_params",
            before=bc.get("effect_params") if bc.get("effect_params") is not None else {},
            after=ac.get("effect_params") if ac.get("effect_params") is not None else {},
            label=f"{locked_prefix}{cid} 效果参数",
            tol=_TOL_FLOAT,
        )
        _compare_int_field(
            changes, object_id=cid, path=f"{cpath}.transition_in",
            before=bc.get("transition_in"), after=ac.get("transition_in"), label=f"{locked_prefix}{cid} 入场叠化帧",
        )
        _compare_int_field(
            changes, object_id=cid, path=f"{cpath}.transition_out",
            before=bc.get("transition_out"), after=ac.get("transition_out"), label=f"{locked_prefix}{cid} 出场叠化帧",
        )
        _compare_float_field(
            changes, object_id=cid, path=f"{cpath}.scale",
            before=bc.get("scale"), after=ac.get("scale"), tol=_TOL_FLOAT, label=f"{locked_prefix}{cid} 缩放倍率",
        )
        _compare_float_field(
            changes, object_id=cid, path=f"{cpath}.opacity",
            before=bc.get("opacity"), after=ac.get("opacity"), tol=_TOL_FLOAT, label=f"{locked_prefix}{cid} 不透明度",
        )
        _compare_float_field(
            changes, object_id=cid, path=f"{cpath}.speed",
            before=bc.get("speed"), after=ac.get("speed"), tol=_TOL_FLOAT, label=f"{locked_prefix}{cid} 播放速度",
        )
        _compare_str_field(
            changes, object_id=cid, path=f"{cpath}.lyric",
            before=bc.get("lyric"), after=ac.get("lyric"), label=f"{locked_prefix}{cid} 歌词备注",
        )
        _compare_str_field(
            changes, object_id=cid, path=f"{cpath}.note",
            before=bc.get("note"), after=ac.get("note"), label=f"{locked_prefix}{cid} 复核备注",
        )
        _compare_bool_field(
            changes, object_id=cid, path=f"{cpath}.locked",
            before=bc.get("locked"), after=ac.get("locked"), label=f"片段 {cid} 锁定状态",
        )

    def _compare_video_track(tid: str, tpath: str, bt: Mapping[str, Any], at: Mapping[str, Any]) -> None:
        _compare_str_field(
            changes, object_id=tid, path=f"{tpath}.name",
            before=bt.get("name"), after=at.get("name"), label=f"视频轨 {tid} 名称",
        )
        _compare_bool_field(
            changes, object_id=tid, path=f"{tpath}.locked",
            before=bt.get("locked"), after=at.get("locked"), label=f"视频轨 {tid} 锁定状态",
        )
        _compare_bool_field(
            changes, object_id=tid, path=f"{tpath}.muted",
            before=bt.get("muted"), after=at.get("muted"), label=f"视频轨 {tid} 静音状态",
        )
        _compare_id_collection(
            bt.get("clips", []),
            at.get("clips", []),
            collection_path=f"{tpath}.clips",
            collection_id=tid,
            item_label="视频片段",
            summarize_item=_summarize_clip,
            compare_pair=_compare_clip,
            changes=changes,
        )

    _compare_id_collection(
        b_tracks.get("video", []),
        a_tracks.get("video", []),
        collection_path="tracks.video",
        collection_id="tracks.video",
        item_label="视频轨",
        summarize_item=_summarize_video_track,
        compare_pair=_compare_video_track,
        changes=changes,
    )

    # 4. Audio tracks
    def _compare_audio_track(aid: str, apath: str, ba: Mapping[str, Any], aa: Mapping[str, Any]) -> None:
        _compare_str_field(
            changes, object_id=aid, path=f"{apath}.name",
            before=ba.get("name"), after=aa.get("name"), label=f"音轨 {aid} 名称",
        )
        _compare_str_field(
            changes, object_id=aid, path=f"{apath}.role",
            before=ba.get("role"), after=aa.get("role"), label=f"音轨 {aid} 角色",
        )
        _compare_path_field(
            changes, object_id=aid, path=f"{apath}.path",
            before=ba.get("path"), after=aa.get("path"), label=f"音轨 {aid} 播放",
        )
        _compare_path_field(
            changes, object_id=aid, path=f"{apath}.original",
            before=ba.get("original"), after=aa.get("original"), label=f"音轨 {aid} 原始",
        )
        _compare_float_field(
            changes, object_id=aid, path=f"{apath}.offset_sec",
            before=ba.get("offset_sec"), after=aa.get("offset_sec"),
            tol=_TOL_SEC_4, label=f"音轨 {aid} 时间偏移",
        )
        _compare_float_field(
            changes, object_id=aid, path=f"{apath}.source_in_sec",
            before=ba.get("source_in_sec"), after=aa.get("source_in_sec"),
            tol=_TOL_SEC_4, label=f"音轨 {aid} 源入点",
        )
        _compare_float_field(
            changes, object_id=aid, path=f"{apath}.duration_sec",
            before=ba.get("duration_sec"), after=aa.get("duration_sec"),
            tol=_TOL_SEC_4, label=f"音轨 {aid} 时长",
        )
        _compare_float_field(
            changes, object_id=aid, path=f"{apath}.gain_db",
            before=ba.get("gain_db"), after=aa.get("gain_db"),
            tol=_TOL_DB_2, label=f"音轨 {aid} 增益(dB)",
        )
        _compare_bool_field(
            changes, object_id=aid, path=f"{apath}.mute",
            before=ba.get("mute"), after=aa.get("mute"), label=f"音轨 {aid} 静音状态",
        )
        _compare_bool_field(
            changes, object_id=aid, path=f"{apath}.solo",
            before=ba.get("solo"), after=aa.get("solo"), label=f"音轨 {aid} 独奏状态",
        )
        _compare_float_field(
            changes, object_id=aid, path=f"{apath}.lufs",
            before=ba.get("lufs"), after=aa.get("lufs"),
            tol=_TOL_DB_2, label=f"音轨 {aid} 响度(LUFS)",
        )
        _compare_float_field(
            changes, object_id=aid, path=f"{apath}.true_peak_dbtp",
            before=ba.get("true_peak_dbtp"), after=aa.get("true_peak_dbtp"),
            tol=_TOL_DB_2, label=f"音轨 {aid} 真峰值(dBTP)",
        )
        _compare_float_field(
            changes, object_id=aid, path=f"{apath}.sync_confidence",
            before=ba.get("sync_confidence"), after=aa.get("sync_confidence"),
            tol=_TOL_DB_2, label=f"音轨 {aid} 同步置信度",
        )

    _compare_id_collection(
        b_tracks.get("audio", []),
        a_tracks.get("audio", []),
        collection_path="tracks.audio",
        collection_id="tracks.audio",
        item_label="音轨",
        summarize_item=_summarize_audio_track,
        compare_pair=_compare_audio_track,
        changes=changes,
    )

    # 5. Markers
    def _compare_marker(mid: str, mpath: str, bm: Mapping[str, Any], am: Mapping[str, Any]) -> None:
        _compare_float_field(
            changes, object_id=mid, path=f"{mpath}.time",
            before=bm.get("time"), after=am.get("time"), tol=_TOL_SEC_3, label=f"标记 {mid} 时间",
        )
        _compare_float_field(
            changes, object_id=mid, path=f"{mpath}.duration",
            before=bm.get("duration"), after=am.get("duration"), tol=_TOL_SEC_3, label=f"标记 {mid} 时长",
        )
        _compare_str_field(
            changes, object_id=mid, path=f"{mpath}.name",
            before=bm.get("name"), after=am.get("name"), label=f"标记 {mid} 名称",
        )
        _compare_str_field(
            changes, object_id=mid, path=f"{mpath}.kind",
            before=bm.get("kind"), after=am.get("kind"), label=f"标记 {mid} 类型",
        )
        _compare_str_field(
            changes, object_id=mid, path=f"{mpath}.color",
            before=bm.get("color"), after=am.get("color"), label=f"标记 {mid} 颜色",
        )

    _compare_id_collection(
        before.get("markers", []),
        after.get("markers", []),
        collection_path="markers",
        collection_id="markers",
        item_label="时间轴标记",
        summarize_item=_summarize_marker,
        compare_pair=_compare_marker,
        changes=changes,
    )

    # 6. Metadata & review fields (excluding cache, timestamp, and UI noise)
    b_meta = before.get("metadata") if isinstance(before.get("metadata"), Mapping) else {}
    a_meta = after.get("metadata") if isinstance(after.get("metadata"), Mapping) else {}
    _compare_generic(
        changes,
        object_id="metadata",
        path="metadata",
        before=b_meta,
        after=a_meta,
        label="工程元数据与复核字段",
        ignored_keys=IGNORED_METADATA_KEYS,
        path_keys=_METADATA_PATH_KEYS,
        tol=_TOL_FLOAT,
    )

    # 7. Reference integrity checks on both snapshots (broken source/media_id, cross-track duplicate clip IDs)
    _check_references(before, side_label="before", changes=changes)
    _check_references(after, side_label="after", changes=changes)

    return {
        "version": SCHEMA_VERSION,
        "equal": len(changes) == 0,
        "changes": changes,
    }
