"""Versioned subtitle style presets and cross-song reuse for Utatsumugi (歌紡ぎ).

Provides strict v1 JSON preset extraction (from ProjectContext.to_dict() or
karaoke.Style), validation (with zero silent version downgrade), and read-only
import diff/compatibility preview without touching workstation settings.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, is_dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable

import karaoke

SCHEMA = "utatsumugi.style_preset.v1"
SCHEMA_VERSION = 1
SUPPORTED_VERSIONS: tuple[int, ...] = (1,)

HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
INVALID_FONT_CHARS_RE = re.compile(r"[,\r\n{}\x00]")
CONTROL_CHARS_RE = re.compile(r"[\r\n\x00-\x08\x0b\x0c\x0e-\x1f]")
INVALID_ROLE_ID_RE = re.compile(r"[\r\n{}\x00]")

SIZE_MIN = 24
SIZE_MAX = 128
OUTLINE_MIN = 0
OUTLINE_MAX = 12

STYLE_FIELDS: tuple[str, ...] = (
    "font",
    "size",
    "outline",
    "before",
    "after",
    "edge",
    "fit",
    "reading",
)

STYLE_FIELD_LABELS: dict[str, str] = {
    "font": "字体",
    "size": "字号",
    "outline": "描边宽度",
    "before": "未唱颜色",
    "after": "已唱扫色",
    "edge": "描边颜色",
    "fit": "长行自动缩放",
    "reading": "注音模式",
}

ALLOWED_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {"schema", "version", "name", "description", "style", "singer_roles", "inline_harmony_role"}
)

ALLOWED_ROLE_KEYS: frozenset[str] = frozenset({"id", "name", "before", "after"})

# Song-specific / path / assignment keys that must NEVER survive inside a reusable preset.
FORBIDDEN_RESIDUE_KEYS: frozenset[str] = frozenset(
    {
        "assignments",
        "lyrics",
        "lyrics_text",
        "lyrics_file",
        "timed_lrc",
        "source_audio",
        "instrumental_audio",
        "vocals_audio",
        "chorus_audio",
        "song_title",
        "project_dir",
        "project_file",
        "project_id",
        "mad_videos",
        "mad_work_dir",
        "mad_project_file",
        "export_dir",
        "exports",
        "nicokara_project",
        "reference_json",
        "cue_font_file",
        "audio_sync",
        "notes",
        "extras",
        "lines",
        "runs",
        "path",
        "file_path",
    }
)


class PresetValidationError(ValueError):
    """Raised when a subtitle style preset fails schema, version, or field validation."""

    def __init__(self, message: str, *, code: str = "validation_error", errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.errors = list(errors) if errors else [message]


def default_style_dict() -> dict[str, Any]:
    """Return canonical karaoke.Style default values as a plain JSON-safe dict."""
    base = karaoke.Style()
    return {
        "font": base.font,
        "size": int(base.size),
        "outline": int(base.outline),
        "before": base.before.upper(),
        "after": base.after.upper(),
        "edge": base.edge.upper(),
        "fit": bool(base.fit),
        "reading": base.reading,
    }


def _normalize_color(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise PresetValidationError(
            f"{field_name} 必须是 #RRGGBB 颜色字符串，收到 {type(value).__name__}",
            code="invalid_color",
        )
    cleaned = value.strip()
    if not HEX_COLOR_RE.fullmatch(cleaned):
        raise PresetValidationError(
            f"{field_name} 颜色格式非法: {value!r}（必须为 #RRGGBB）",
            code="invalid_color",
        )
    return cleaned.upper()


def _validate_int_range(value: Any, field_name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PresetValidationError(
            f"{field_name} 必须是整数（{low}–{high}），收到 {value!r}",
            code="invalid_range",
        )
    if not (low <= value <= high):
        raise PresetValidationError(
            f"{field_name} 超出允许范围 {low}–{high}：收到 {value}",
            code="invalid_range",
        )
    return int(value)


def _normalize_text_meta(value: Any, field_name: str, *, max_len: int = 200) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise PresetValidationError(
            f"{field_name} 必须是字符串，收到 {type(value).__name__}",
            code="invalid_metadata",
        )
    cleaned = value.strip()
    if CONTROL_CHARS_RE.search(cleaned):
        raise PresetValidationError(
            f"{field_name} 包含非法控制字符或换行符",
            code="invalid_metadata",
        )
    if len(cleaned) > max_len:
        raise PresetValidationError(
            f"{field_name} 长度超过上限 {max_len} 字符",
            code="invalid_metadata",
        )
    return cleaned


def validate_style(
    raw_style: karaoke.Style | dict[str, Any] | None,
    *,
    fill_defaults: bool = True,
    strict_keys: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    """Validate and normalize subtitle style fields against karaoke.Style and karaoke.READINGS.

    Returns ``(normalized_style_dict, defaulted_fields)``.
    """
    defaults = default_style_dict()
    if raw_style is None:
        if fill_defaults:
            return dict(defaults), list(STYLE_FIELDS)
        raise PresetValidationError("缺少 style 对象", code="missing_style")

    if isinstance(raw_style, karaoke.Style):
        data: dict[str, Any] = asdict(raw_style)
    elif is_dataclass(raw_style) and not isinstance(raw_style, type):
        data = asdict(raw_style)
    elif isinstance(raw_style, dict):
        data = dict(raw_style)
    else:
        raise PresetValidationError(
            f"style 必须是对象或 karaoke.Style，收到 {type(raw_style).__name__}",
            code="invalid_style",
        )

    if strict_keys:
        unknown = sorted(set(data.keys()) - set(STYLE_FIELDS))
        if unknown:
            forbidden_hit = [k for k in unknown if k in FORBIDDEN_RESIDUE_KEYS]
            if forbidden_hit:
                raise PresetValidationError(
                    f"style 中包含禁止带入预设的歌曲/工程残留字段: {', '.join(forbidden_hit)}",
                    code="forbidden_residue",
                )
            raise PresetValidationError(
                f"style 包含未知字段: {', '.join(unknown)}",
                code="unknown_style_field",
            )

    defaulted: list[str] = []
    out: dict[str, Any] = {}

    def _pick(key: str) -> Any:
        if key not in data or data[key] is None:
            if not fill_defaults:
                raise PresetValidationError(f"style 缺少必需字段: {key}", code="missing_style_field")
            defaulted.append(key)
            return defaults[key]
        return data[key]

    # font
    font_val = _pick("font")
    if not isinstance(font_val, str) or not font_val.strip() or INVALID_FONT_CHARS_RE.search(font_val):
        raise PresetValidationError(
            f"字体名无效: {font_val!r}（不能为空且不可含逗号、大括号或换行）",
            code="invalid_font",
        )
    out["font"] = font_val.strip()

    # size & outline
    out["size"] = _validate_int_range(_pick("size"), "size", SIZE_MIN, SIZE_MAX)
    out["outline"] = _validate_int_range(_pick("outline"), "outline", OUTLINE_MIN, OUTLINE_MAX)

    # colors
    out["before"] = _normalize_color(_pick("before"), "before")
    out["after"] = _normalize_color(_pick("after"), "after")
    out["edge"] = _normalize_color(_pick("edge"), "edge")

    # fit
    fit_val = _pick("fit")
    if not isinstance(fit_val, bool):
        raise PresetValidationError(
            f"fit 必须是布尔值 (true/false)，收到 {fit_val!r}",
            code="invalid_fit",
        )
    out["fit"] = fit_val

    # reading
    reading_val = _pick("reading")
    if not isinstance(reading_val, str) or reading_val not in karaoke.READINGS:
        raise PresetValidationError(
            f"注音模式无效: {reading_val!r}（允许值: {', '.join(karaoke.READINGS)}）",
            code="invalid_reading",
        )
    out["reading"] = reading_val

    return out, defaulted


def validate_singer_roles(
    raw_roles: Any,
    *,
    strict_keys: bool = True,
) -> list[dict[str, str]] | None:
    """Validate optional reusable singer role palettes (strictly NO line assignments)."""
    if raw_roles is None:
        return None
    if isinstance(raw_roles, dict):
        if "assignments" in raw_roles:
            raise PresetValidationError(
                "singer_roles 不允许包含单曲行号分配（assignments），预设仅保留声部配色列表",
                code="forbidden_residue",
            )
        raise PresetValidationError(
            "singer_roles 必须是声部配色对象列表或 null，收到 dict",
            code="invalid_singer_roles",
        )
    if not isinstance(raw_roles, list):
        raise PresetValidationError(
            f"singer_roles 必须是列表或 null，收到 {type(raw_roles).__name__}",
            code="invalid_singer_roles",
        )

    seen_ids: set[str] = set()
    cleaned: list[dict[str, str]] = []
    for idx, entry in enumerate(raw_roles):
        if not isinstance(entry, dict):
            raise PresetValidationError(
                f"singer_roles[{idx}] 必须是对象",
                code="invalid_singer_roles",
            )
        if strict_keys:
            extra = sorted(set(entry.keys()) - ALLOWED_ROLE_KEYS)
            if extra:
                forbidden_hit = [k for k in extra if k in FORBIDDEN_RESIDUE_KEYS]
                if forbidden_hit:
                    raise PresetValidationError(
                        f"singer_roles[{idx}] 包含禁止带入预设的字段: {', '.join(forbidden_hit)}",
                        code="forbidden_residue",
                    )
                raise PresetValidationError(
                    f"singer_roles[{idx}] 包含未知字段: {', '.join(extra)}",
                    code="unknown_role_field",
                )

        role_id = entry.get("id")
        if not isinstance(role_id, str) or not role_id.strip() or INVALID_ROLE_ID_RE.search(role_id):
            raise PresetValidationError(
                f"singer_roles[{idx}].id 无效: {role_id!r}",
                code="invalid_role_id",
            )
        role_id = role_id.strip()
        if role_id in seen_ids:
            raise PresetValidationError(
                f"singer_roles 存在重复声部 ID: {role_id!r}",
                code="duplicate_role_id",
            )
        seen_ids.add(role_id)

        role_name = entry.get("name")
        if not isinstance(role_name, str) or not role_name.strip() or CONTROL_CHARS_RE.search(role_name):
            raise PresetValidationError(
                f"singer_roles[{idx}].name 无效: {role_name!r}",
                code="invalid_role_name",
            )

        before = _normalize_color(entry.get("before"), f"singer_roles[{idx}].before")
        after = _normalize_color(entry.get("after"), f"singer_roles[{idx}].after")

        cleaned.append(
            {
                "id": role_id,
                "name": role_name.strip(),
                "before": before,
                "after": after,
            }
        )
    return cleaned


def build_preset(
    style: karaoke.Style | dict[str, Any] | None = None,
    *,
    name: str = "",
    description: str = "",
    singer_roles: list[dict[str, Any]] | None = None,
    inline_harmony_role: str | None = None,
) -> dict[str, Any]:
    """Create and validate a canonical version 1 subtitle style preset dict."""
    norm_style, _ = validate_style(style, fill_defaults=True, strict_keys=True)
    norm_roles = validate_singer_roles(singer_roles, strict_keys=True)
    norm_inline = ""
    if inline_harmony_role is not None and inline_harmony_role != "":
        if not isinstance(inline_harmony_role, str) or INVALID_ROLE_ID_RE.search(inline_harmony_role):
            raise PresetValidationError(
                f"inline_harmony_role 无效: {inline_harmony_role!r}",
                code="invalid_role_id",
            )
        norm_inline = inline_harmony_role.strip()
        valid_ids = {r["id"] for r in (norm_roles or [])}
        if norm_inline not in valid_ids:
            raise PresetValidationError(
                f"inline_harmony_role 引用了不存在的声部 ID: {norm_inline!r}",
                code="invalid_role_id",
            )
    preset: dict[str, Any] = {
        "schema": SCHEMA,
        "version": SCHEMA_VERSION,
        "name": _normalize_text_meta(name, "name", max_len=120),
        "description": _normalize_text_meta(description, "description", max_len=300),
        "style": norm_style,
    }
    if norm_roles is not None:
        preset["singer_roles"] = norm_roles
    if norm_inline:
        preset["inline_harmony_role"] = norm_inline
    return preset


def extract_preset_from_project(
    project_dict: dict[str, Any],
    *,
    name: str = "",
    description: str = "",
    include_singer_roles: bool = True,
) -> dict[str, Any]:
    """Extract a clean cross-song v1 style preset from ProjectContext.to_dict().

    Reads ONLY ``extras.ass_style`` (filling missing fields with karaoke.Style
    defaults) and optionally ``extras.singer_roles["roles"]``. Explicitly strips
    all line ``assignments``, lyrics, paths, project identifiers, audio files,
    notes, and exports so zero song-specific residue ever enters the preset.
    """
    if not isinstance(project_dict, dict):
        raise PresetValidationError("工程清单必须是 JSON 对象", code="invalid_project")

    extras = project_dict.get("extras")
    if extras is None:
        extras = {}
    elif not isinstance(extras, dict):
        raise PresetValidationError("工程清单的 extras 字段必须是对象", code="invalid_project")

    raw_style = extras.get("ass_style")
    if raw_style is None:
        filtered_style: dict[str, Any] = {}
    elif isinstance(raw_style, dict):
        # Strictly pick only reusable karaoke.Style fields, discarding any stray keys.
        filtered_style = {k: raw_style[k] for k in STYLE_FIELDS if k in raw_style}
    else:
        raise PresetValidationError("extras.ass_style 必须是对象", code="invalid_style")

    norm_style, _ = validate_style(filtered_style, fill_defaults=True, strict_keys=True)

    extracted_roles: list[dict[str, str]] | None = None
    extracted_inline: str | None = None
    if include_singer_roles and "singer_roles" in extras and extras["singer_roles"] is not None:
        sr = extras["singer_roles"]
        if not isinstance(sr, dict):
            raise PresetValidationError("extras.singer_roles 必须是对象", code="invalid_singer_roles")
        sr_ver = sr.get("version")
        if isinstance(sr_ver, bool) or sr_ver != 1:
            raise PresetValidationError(
                f"不支持的声部配置版本: {sr_ver!r}（仅支持 version 1，禁止静默降级）",
                code="unsupported_version",
            )
        raw_role_list = sr.get("roles")
        if not isinstance(raw_role_list, list):
            raise PresetValidationError("extras.singer_roles.roles 必须是列表", code="invalid_singer_roles")
        # Copy ONLY reusable palette attributes; NEVER include assignments or extra keys.
        stripped_roles = [
            {k: item[k] for k in ("id", "name", "before", "after") if k in item}
            if isinstance(item, dict)
            else item
            for item in raw_role_list
        ]
        extracted_roles = validate_singer_roles(stripped_roles, strict_keys=True)
        if sr.get("inline_harmony_role"):
            extracted_inline = sr["inline_harmony_role"]

    return build_preset(
        norm_style,
        name=name,
        description=description,
        singer_roles=extracted_roles,
        inline_harmony_role=extracted_inline,
    )


def validate_preset(preset_data: Any) -> dict[str, Any]:
    """Strictly validate a parsed JSON preset object.

    Refuses unknown/unsupported versions without silent downgrade and rejects
    song-specific residue fields such as line assignments, lyrics, or paths.
    """
    if not isinstance(preset_data, dict):
        raise PresetValidationError(
            f"预设根节点必须是 JSON 对象，收到 {type(preset_data).__name__}",
            code="invalid_root",
        )

    # 1. Version check FIRST — never silently downgrade unknown versions!
    if "version" not in preset_data:
        raise PresetValidationError("预设缺少必需的 version 字段", code="missing_version")
    ver = preset_data["version"]
    if isinstance(ver, bool) or not isinstance(ver, int):
        raise PresetValidationError(
            f"预设 version 必须是整数，收到 {ver!r}",
            code="invalid_version",
        )
    if ver not in SUPPORTED_VERSIONS:
        raise PresetValidationError(
            f"不支持的预设版本 {ver}（当前仅支持版本 {SUPPORTED_VERSIONS[0]}，禁止静默降级）",
            code="unsupported_version",
        )

    # 2. Schema check if supplied
    if "schema" in preset_data and preset_data["schema"] != SCHEMA:
        raise PresetValidationError(
            f"未知预设 schema: {preset_data['schema']!r}（预期 {SCHEMA!r}）",
            code="unsupported_schema",
        )

    # 3. Forbid unknown / song-specific top-level keys
    extra_top = sorted(set(preset_data.keys()) - ALLOWED_TOP_LEVEL_KEYS)
    if extra_top:
        residue = [k for k in extra_top if k in FORBIDDEN_RESIDUE_KEYS]
        if residue:
            raise PresetValidationError(
                f"预设包含禁止携带的歌曲/工程残留字段: {', '.join(residue)}",
                code="forbidden_residue",
            )
        raise PresetValidationError(
            f"预设包含不支持的顶层字段: {', '.join(extra_top)}",
            code="unknown_top_level_field",
        )

    if "style" not in preset_data:
        raise PresetValidationError("预设缺少必需的 style 对象", code="missing_style")

    norm_style, _ = validate_style(preset_data["style"], fill_defaults=True, strict_keys=True)
    norm_roles = validate_singer_roles(preset_data.get("singer_roles"), strict_keys=True)

    return build_preset(
        norm_style,
        name=_normalize_text_meta(preset_data.get("name", ""), "name", max_len=120),
        description=_normalize_text_meta(preset_data.get("description", ""), "description", max_len=300),
        singer_roles=norm_roles,
        inline_harmony_role=preset_data.get("inline_harmony_role"),
    )


def style_from_preset(preset_data: Any) -> karaoke.Style:
    """Validate a preset and construct a karaoke.Style dataclass instance."""
    clean = validate_preset(preset_data)
    st = clean["style"]
    return karaoke.Style(
        font=st["font"],
        size=st["size"],
        outline=st["outline"],
        before=st["before"],
        after=st["after"],
        edge=st["edge"],
        fit=st["fit"],
        reading=st["reading"],
    )


def check_font_available(
    font_name: str,
    *,
    font_checker: Callable[[str], bool] | None = None,
) -> bool:
    """Read-only check whether a font family resolves locally (via layout._find_font)."""
    if font_checker is not None:
        return bool(font_checker(font_name))
    try:
        import layout  # local read-only font lookup

        return layout._find_font(font_name, "Regular", 48) is not None
    except Exception:
        return False


def _normalize_current_roles(
    current_singer_roles: dict[str, Any] | list[dict[str, Any]] | None,
) -> tuple[list[dict[str, str]], dict[str, str]]:
    if current_singer_roles is None:
        return [], {}
    if isinstance(current_singer_roles, list):
        roles = [
            {
                "id": str(r.get("id", "")).strip(),
                "name": str(r.get("name", "")).strip(),
                "before": str(r.get("before", "")).strip().upper(),
                "after": str(r.get("after", "")).strip().upper(),
            }
            for r in current_singer_roles
            if isinstance(r, dict) and r.get("id")
        ]
        return roles, {}
    if isinstance(current_singer_roles, dict):
        raw_roles = current_singer_roles.get("roles")
        raw_assign = current_singer_roles.get("assignments")
        roles_list = _normalize_current_roles(raw_roles)[0] if isinstance(raw_roles, list) else []
        assign_map = (
            {str(k): str(v) for k, v in raw_assign.items()}
            if isinstance(raw_assign, dict)
            else {}
        )
        return roles_list, assign_map
    return [], {}


def preview_import(
    preset_data: Any,
    *,
    current_style: karaoke.Style | dict[str, Any] | None = None,
    current_singer_roles: dict[str, Any] | list[dict[str, Any]] | None = None,
    font_checker: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Validate an incoming preset and produce a read-only diff and compatibility preview.

    Never modifies workstation preferences, project files, or caller inputs.
    """
    clean_preset = validate_preset(preset_data)
    incoming_style = clean_preset["style"]

    if current_style is None:
        base_style = default_style_dict()
    else:
        if isinstance(current_style, dict):
            picked = {k: current_style[k] for k in STYLE_FIELDS if k in current_style}
            base_style, _ = validate_style(picked, fill_defaults=True, strict_keys=True)
        else:
            base_style, _ = validate_style(current_style, fill_defaults=True, strict_keys=True)

    style_diff: list[dict[str, Any]] = []
    changed_fields: list[str] = []
    for field in STYLE_FIELDS:
        old_val = base_style[field]
        new_val = incoming_style[field]
        changed = old_val != new_val
        if changed:
            changed_fields.append(field)
        style_diff.append(
            {
                "field": field,
                "label": STYLE_FIELD_LABELS[field],
                "current": old_val,
                "incoming": new_val,
                "changed": changed,
            }
        )

    warnings: list[dict[str, str]] = []
    font_ok = check_font_available(incoming_style["font"], font_checker=font_checker)
    if not font_ok:
        warnings.append(
            {
                "code": "missing_font",
                "severity": "warn",
                "message": (
                    f"本机未找到预设字体「{incoming_style['font']}」，"
                    "导入后字幕宽度估算和 libass 渲染将回退到系统默认字体，建议更换可用字体或核对预览。"
                ),
            }
        )

    incoming_roles = clean_preset.get("singer_roles")
    cur_roles, cur_assignments = _normalize_current_roles(current_singer_roles)
    cur_role_map = {r["id"]: r for r in cur_roles}

    if incoming_roles is None:
        role_diff: dict[str, Any] = {
            "included": False,
            "incoming_count": 0,
            "added": [],
            "updated": [],
            "removed": [],
            "unchanged": [],
            "orphaned_assignment_lines": [],
        }
        new_song_singer_roles = None
    else:
        inc_role_map = {r["id"]: r for r in incoming_roles}
        added = [r for r in incoming_roles if r["id"] not in cur_role_map]
        removed = [r for r in cur_roles if r["id"] not in inc_role_map]
        updated = [
            {"id": r["id"], "current": cur_role_map[r["id"]], "incoming": r}
            for r in incoming_roles
            if r["id"] in cur_role_map and cur_role_map[r["id"]] != r
        ]
        unchanged = [
            r["id"]
            for r in incoming_roles
            if r["id"] in cur_role_map and cur_role_map[r["id"]] == r
        ]
        orphaned_lines = sorted(
            [line_no for line_no, rid in cur_assignments.items() if rid not in inc_role_map],
            key=lambda s: (0, int(s)) if s.isdigit() else (1, s),
        )
        if orphaned_lines:
            warnings.append(
                {
                    "code": "orphaned_role_assignments",
                    "severity": "warn",
                    "message": (
                        f"当前歌曲有 {len(orphaned_lines)} 行歌词绑定了新预设中不存在的声部 ID，"
                        "导入新声部配色后请重新确认这些行的声部分配（预设本身不含任何行号分配）。"
                    ),
                }
            )
        if len(incoming_roles) == 0:
            warnings.append(
                {
                    "code": "empty_singer_roles",
                    "severity": "info",
                    "message": "预设包含空的 singer_roles 列表，将清空默认声部配色定义。",
                }
            )
        role_diff = {
            "included": True,
            "incoming_count": len(incoming_roles),
            "added": added,
            "updated": updated,
            "removed": removed,
            "unchanged": unchanged,
            "orphaned_assignment_lines": orphaned_lines,
        }
        # Clean v1 singer_roles payload for a brand-new song: empty assignments guaranteed.
        new_song_singer_roles: dict[str, Any] = {
            "version": 1,
            "roles": [dict(r) for r in incoming_roles],
            "assignments": {},
        }
        if clean_preset.get("inline_harmony_role"):
            new_song_singer_roles["inline_harmony_role"] = clean_preset["inline_harmony_role"]

    return {
        "schema": "utatsumugi.style_preset_preview.v1",
        "valid": True,
        "preset_version": clean_preset["version"],
        "preset_name": clean_preset["name"],
        "preset_description": clean_preset["description"],
        "has_changes": bool(
            changed_fields
            or (
                role_diff["included"]
                and (role_diff["added"] or role_diff["updated"] or role_diff["removed"])
            )
        ),
        "changed_fields": changed_fields,
        "style_diff": style_diff,
        "role_diff": role_diff,
        "compatibility": {
            "font_name": incoming_style["font"],
            "font_available": font_ok,
            "warnings": warnings,
        },
        "apply_payload": {
            "ass_style": dict(incoming_style),
            "singer_roles_palette": [dict(r) for r in incoming_roles] if incoming_roles is not None else None,
            "new_song_singer_roles": new_song_singer_roles,
        },
        "settings_written": False,
    }


def load_preset_file(path: str | Path) -> dict[str, Any]:
    """Read and strictly validate a style preset JSON file."""
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PresetValidationError(f"预设文件不存在: {p.name}", code="file_not_found") from exc
    except json.JSONDecodeError as exc:
        raise PresetValidationError(f"预设 JSON 语法错误: {exc.msg}", code="invalid_json") from exc
    except OSError as exc:
        raise PresetValidationError(f"无法读取预设文件: {type(exc).__name__}", code="read_error") from exc
    return validate_preset(raw)


def save_preset_file(preset_data: Any, path: str | Path) -> dict[str, Any]:
    """Validate and save a style preset to a brand-new UTF-8 JSON file (never overwrites)."""
    clean = validate_preset(preset_data)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "x", encoding="utf-8") as fh:
        json.dump(clean, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return clean


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PresetValidationError(f"{label}不存在: {path.name}", code="file_not_found") from exc
    except json.JSONDecodeError as exc:
        raise PresetValidationError(f"{label} JSON 语法错误: {exc.msg}", code="invalid_json") from exc
    except OSError as exc:
        raise PresetValidationError(f"无法读取{label}: {type(exc).__name__}", code="read_error") from exc
    if not isinstance(data, dict):
        raise PresetValidationError(f"{label}必须是 JSON 对象", code="invalid_json")
    return data


def _write_new_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="style_presets",
        description="歌紡ぎ版本化字幕样式预设导出、校验与导入预览工具（纯只读预览，不改写工作站设置）。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_exp = sub.add_parser(
        "export",
        help="从单曲工程清单 JSON（ProjectContext.to_dict()）提取干净的跨歌曲样式预设。",
    )
    p_exp.add_argument("project_json", help="输入单曲工程清单 JSON 文件路径（只读）。")
    p_exp.add_argument("--name", default="", help="预设名称（可选）。")
    p_exp.add_argument("--description", default="", help="预设备注说明（可选，不含歌词或路径）。")
    p_exp.add_argument(
        "--no-singer-roles",
        action="store_true",
        help="不导出声部配色定义（即使原工程包含 singer_roles）。",
    )
    p_exp.add_argument(
        "--output",
        default="",
        help="将预设写入指定新 JSON 文件路径（若已存在则安全拒绝覆盖）。",
    )

    p_val = sub.add_parser("validate", help="严格校验预设 JSON 文件（含版本、色值、范围与残留字段检查）。")
    p_val.add_argument("preset_json", help="要校验的预设 JSON 文件路径。")

    p_pre = sub.add_parser(
        "preview-import",
        help="预览导入预设的差异和本机字体/声部兼容性提示（绝不修改工作站设置或工程）。",
    )
    p_pre.add_argument("preset_json", help="要导入的预设 JSON 文件路径。")
    p_pre.add_argument(
        "--current-project",
        default="",
        help="可选：当前目标歌曲的工程清单 JSON，用于对比现有 ass_style 和 singer_roles。",
    )
    p_pre.add_argument(
        "--current-style",
        default="",
        help="可选：当前样式 JSON 文件（若同时指定 --current-project 则优先用工程中的样式）。",
    )
    p_pre.add_argument(
        "--output",
        default="",
        help="将预览结果写入指定新 JSON 文件路径（若已存在则安全拒绝覆盖）。",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    def _stderr(msg: str) -> None:
        print(f"[style_presets] {msg}", file=sys.stderr)

    try:
        if args.command == "export":
            out_path = Path(args.output) if args.output else None
            if out_path is not None and out_path.exists():
                raise PresetValidationError(
                    "目标输出文件已存在，为防止覆盖已安全中止。",
                    code="output_already_exists",
                )
            _stderr("读取单曲工程清单并提取可复用样式...")
            manifest = _read_json_object(Path(args.project_json), "工程清单")
            preset = extract_preset_from_project(
                manifest,
                name=args.name,
                description=args.description,
                include_singer_roles=not bool(args.no_singer_roles),
            )
            if out_path is not None:
                save_preset_file(preset, out_path)
                _stderr("已写入新预设文件。")
            print(json.dumps({"ok": True, "preset": preset}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "validate":
            _stderr("校验样式预设 JSON...")
            preset = load_preset_file(Path(args.preset_json))
            print(json.dumps({"ok": True, "valid": True, "preset": preset}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "preview-import":
            out_path = Path(args.output) if args.output else None
            if out_path is not None and out_path.exists():
                raise PresetValidationError(
                    "目标输出文件已存在，为防止覆盖已安全中止。",
                    code="output_already_exists",
                )
            _stderr("加载并校验待导入样式预设...")
            preset = load_preset_file(Path(args.preset_json))

            cur_style: dict[str, Any] | None = None
            cur_roles: dict[str, Any] | None = None
            if args.current_project:
                manifest = _read_json_object(Path(args.current_project), "当前工程清单")
                extras = manifest.get("extras") if isinstance(manifest.get("extras"), dict) else {}
                if isinstance(extras.get("ass_style"), dict):
                    cur_style = extras["ass_style"]
                if isinstance(extras.get("singer_roles"), dict):
                    cur_roles = extras["singer_roles"]
            elif args.current_style:
                cur_style = _read_json_object(Path(args.current_style), "当前样式文件")

            _stderr("生成差异预览与兼容性检查...")
            preview = preview_import(
                preset,
                current_style=cur_style,
                current_singer_roles=cur_roles,
            )
            if out_path is not None:
                _write_new_json(out_path, preview)
                _stderr("已写入预览报告。")
            print(json.dumps(preview, ensure_ascii=False, indent=2))
            return 0

        raise PresetValidationError(f"未知命令: {args.command}", code="unknown_command")

    except FileExistsError:
        err = {
            "ok": False,
            "error": "output_already_exists",
            "message": "目标输出文件已存在，为防止覆盖已安全中止。",
        }
        _stderr("错误：目标输出文件已存在，拒绝覆盖。")
        print(json.dumps(err, ensure_ascii=False, indent=2))
        return 2
    except PresetValidationError as exc:
        err = {
            "ok": False,
            "error": exc.code,
            "message": str(exc),
        }
        _stderr(f"错误：{exc}")
        print(json.dumps(err, ensure_ascii=False, indent=2))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
