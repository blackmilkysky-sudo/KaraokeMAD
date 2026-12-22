"""Cross-song transfer for a single selected NicoKara style preset.

Exports, validates, previews, and applies ONLY the currently selected
``NicoStylePreset`` and explicitly allowlisted spacing/margin fields from
``NicoLayoutSpec`` as a versioned JSON sub-object suitable for embedding inside
general presets.

Never carries file paths, project references, lyrics, singer assignments,
history, other presets, video parameters, reading mode, cue dot settings, or
timing settings, and never reads or writes project files or ``.n3proj``.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import math
import re
from typing import Any

from n3_model import (
    BrushSpec,
    FontTierSpec,
    NicoKaraConfig,
    NicoStylePreset,
)

SCHEMA = "utatsumugi.nico_style.v1"
SCHEMA_VERSION = 1
SUPPORTED_VERSIONS: tuple[int, ...] = (1,)

# Explicit allowlists for transferable fields.
ALLOWED_TOP_LEVEL_FIELDS: tuple[str, ...] = (
    "schema",
    "version",
    "style",
    "layout",
)

ALLOWED_STYLE_FIELDS: tuple[str, ...] = (
    "name",
    "main_font",
    "ruby_font",
    "romaji_font",
    "ruby_sweep",
    "ruby_color_mode",
    "ruby_before_color",
    "ruby_after_color",
    "ruby_edge_color",
    "romaji_sweep",
    "romaji_color_mode",
    "romaji_before_color",
    "romaji_after_color",
    "romaji_edge_color",
    "romaji_case",
    "brushes",
    "decor_kind",
    "decor_size",
    "blur_level",
)

ALLOWED_FONT_FIELDS: tuple[str, ...] = (
    "font_name",
    "face_name",
    "size",
    "edge1",
    "use_edge2",
    "edge2",
    "x_scale",
    "kana_font_name",
    "latin_font_name",
)

REQUIRED_BRUSH_SLOTS: tuple[str, ...] = (
    "before_fill",
    "before_edge1",
    "before_edge2",
    "after_fill",
    "after_edge1",
    "after_edge2",
)

OPTIONAL_BRUSH_SLOTS: tuple[str, ...] = (
    "before_decor",
    "after_decor",
)

ALLOWED_BRUSH_SLOTS: tuple[str, ...] = REQUIRED_BRUSH_SLOTS + OPTIONAL_BRUSH_SLOTS

ALLOWED_BRUSH_FIELDS: tuple[str, ...] = (
    "mode",
    "solid_color",
    "stops",
    "angle",
)

ALLOWED_STOP_FIELDS: tuple[str, ...] = (
    "position",
    "color",
)

# Spacing and margin layout fields allowed to travel with the style.
# Timing (preroll_sec, postroll_sec, fade_in_ms, fade_out_ms), alignment/mode,
# and auto_fit remain owned by the target project.
ALLOWED_LAYOUT_FIELDS: tuple[str, ...] = (
    "horizontal_margin",
    "vertical_margin",
    "line_space",
    "lyrics_interval",
    "ruby_interval",
    "lyrics_ruby_gap",
    "lyrics_romaji_gap",
)

_FORBIDDEN_KEY_HINTS: frozenset[str] = frozenset(
    {
        # File paths and project references
        "cue_font_file",
        "source_n3proj",
        "bitmap_path",
        "BitmapPath",
        "path",
        "file_path",
        "project_dir",
        "project_file",
        "project_id",
        "nicokara_project",
        "reference_json",
        "source_audio",
        "instrumental_audio",
        "vocals_audio",
        "chorus_audio",
        "lyrics_file",
        "timed_lrc",
        "mad_videos",
        "mad_work_dir",
        "mad_project_file",
        "export_dir",
        "exports",
        # Lyrics, singer assignments, and history
        "lyrics",
        "lyrics_text",
        "lines",
        "runs",
        "assignments",
        "singer_roles",
        "inline_harmony_role",
        "history",
        "undo",
        "redo",
        "notes",
        "extras",
        "song_title",
        # Target-owned config/video/reading/cue/timing/other-preset fields
        "presets",
        "active_preset_index",
        "reading",
        "auto_cue_dots",
        "cue_gap_sec",
        "cue_dot_count",
        "cue_dot_char",
        "width",
        "height",
        "fps",
        "mode",
        "vertical_align",
        "preroll_sec",
        "postroll_sec",
        "fade_in_ms",
        "fade_out_ms",
        "auto_fit",
    }
)

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_CONTROL_CHARS_RE = re.compile(r"[\r\n\x00-\x08\x0b\x0c\x0e-\x1f]")
_INVALID_FONT_CHARS_RE = re.compile(r"[,\r\n{}\x00]")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_FILE_EXT_RE = re.compile(
    r"\.(?:ttf|otf|ttc|woff2?|n3proj|lrc|krc|yrc|ass|ssa|json|mp3|wav|flac|m4a|mp4|mkv|mov)$",
    re.IGNORECASE,
)

_FONT_TIER_LABELS: dict[str, str] = {
    "main_font": "正文",
    "ruby_font": "注音",
    "romaji_font": "罗马音",
}

_FONT_FIELD_LABELS: dict[str, str] = {
    "font_name": "字体",
    "face_name": "字重",
    "size": "字号",
    "edge1": "第一描边",
    "use_edge2": "启用第二描边",
    "edge2": "第二描边",
    "x_scale": "横向缩放",
    "kana_font_name": "假名字体",
    "latin_font_name": "英数字体",
}

_STYLE_SCALAR_LABELS: dict[str, str] = {
    "name": "样式名称",
    "ruby_sweep": "注音扫色",
    "ruby_color_mode": "注音配色模式",
    "ruby_before_color": "注音未唱颜色",
    "ruby_after_color": "注音已唱颜色",
    "ruby_edge_color": "注音描边颜色",
    "romaji_sweep": "罗马音扫色",
    "romaji_color_mode": "罗马音配色模式",
    "romaji_before_color": "罗马音未唱颜色",
    "romaji_after_color": "罗马音已唱颜色",
    "romaji_edge_color": "罗马音描边颜色",
    "romaji_case": "罗马音大小写",
    "decor_kind": "阴影类型",
    "decor_size": "阴影大小",
    "blur_level": "阴影模糊",
}

_BRUSH_SLOT_LABELS: dict[str, str] = {
    "before_fill": "走字前 · 文字画刷",
    "before_edge1": "走字前 · 第一描边画刷",
    "before_edge2": "走字前 · 第二描边画刷",
    "before_decor": "走字前 · 阴影装饰画刷",
    "after_fill": "走字后 · 文字画刷",
    "after_edge1": "走字后 · 第一描边画刷",
    "after_edge2": "走字后 · 第二描边画刷",
    "after_decor": "走字后 · 阴影装饰画刷",
}

_LAYOUT_FIELD_SPECS: dict[str, tuple[int, int, str]] = {
    "horizontal_margin": (10, 400, "水平边距"),
    "vertical_margin": (10, 400, "垂直边距"),
    "line_space": (8, 260, "行距"),
    "lyrics_interval": (-10, 40, "正文字距"),
    "ruby_interval": (-6, 24, "注音字距"),
    "lyrics_ruby_gap": (-12, 40, "正文与注音间距"),
    "lyrics_romaji_gap": (-12, 50, "正文与罗马音间距"),
}


class NicoStyleValidationError(ValueError):
    """Raised when a Nico style transfer payload or target config is invalid."""

    def __init__(self, message: str, *, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors: list[str] = list(errors) if errors else [message]


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_number(value: Any) -> bool:
    return type(value) in (int, float)


def _check_config(config: Any) -> int:
    if not isinstance(config, NicoKaraConfig):
        raise NicoStyleValidationError(
            f"config: 必须是 NicoKaraConfig 实例，收到 {type(config).__name__}"
        )
    if not isinstance(config.presets, list) or not config.presets:
        raise NicoStyleValidationError("config.presets: 不能为空")
    return max(0, min(len(config.presets) - 1, int(config.active_preset_index)))


def _check_allowed_keys(
    obj: Mapping[str, Any],
    allowed: tuple[str, ...],
    prefix: str,
    errors: list[str],
    *,
    required: tuple[str, ...] | None = None,
) -> None:
    allowed_set = set(allowed)
    for key in sorted(obj.keys(), key=str):
        if not isinstance(key, str):
            errors.append(f"{prefix}: 键名必须是字符串，收到 {key!r}")
            continue
        if key not in allowed_set:
            field_path = f"{prefix}.{key}" if prefix else key
            if key in _FORBIDDEN_KEY_HINTS:
                errors.append(f"{field_path}: 禁止携带该字段")
            else:
                errors.append(f"{field_path}: 不允许的未知字段")
    if required is not None:
        for key in required:
            if key not in obj:
                field_path = f"{prefix}.{key}" if prefix else key
                errors.append(f"{field_path}: 缺少必需字段")


def _validate_int_field(
    value: Any,
    path: str,
    low: int,
    high: int,
    errors: list[str],
) -> int:
    if not _is_int(value):
        errors.append(f"{path}: 必须是整数（{low}–{high}），收到 {value!r}")
        return low
    if not (low <= value <= high):
        errors.append(f"{path}: 超出允许范围 {low}–{high}，收到 {value}")
        return low
    return value


def _validate_bool_field(value: Any, path: str, errors: list[str]) -> bool:
    if type(value) is not bool:
        errors.append(f"{path}: 必须是布尔值 (true/false)，收到 {value!r}")
        return False
    return value


def _validate_enum_field(
    value: Any,
    path: str,
    allowed: tuple[str, ...],
    errors: list[str],
) -> str:
    if not isinstance(value, str) or value not in allowed:
        errors.append(f"{path}: 非法取值 {value!r}（允许值: {', '.join(allowed)}）")
        return allowed[0]
    return value


def _validate_hex_color(value: Any, path: str, errors: list[str]) -> str:
    if not isinstance(value, str):
        errors.append(f"{path}: 必须是 #RRGGBB 颜色字符串，收到 {type(value).__name__}")
        return "#FFFFFF"
    cleaned = value.strip()
    if not _HEX_COLOR_RE.fullmatch(cleaned):
        errors.append(f"{path}: 颜色格式非法 {value!r}（必须为 #RRGGBB）")
        return "#FFFFFF"
    return cleaned.upper()


def _validate_style_name(value: Any, path: str, errors: list[str]) -> str:
    if not isinstance(value, str):
        errors.append(f"{path}: 必须是字符串，收到 {type(value).__name__}")
        return ""
    cleaned = value.strip()
    if not cleaned:
        errors.append(f"{path}: 不能为空")
        return ""
    if len(cleaned) > 120:
        errors.append(f"{path}: 长度超过上限 120 字符")
        return ""
    if _CONTROL_CHARS_RE.search(cleaned):
        errors.append(f"{path}: 包含非法控制字符或换行符")
        return ""
    if "\\" in cleaned or _DRIVE_PREFIX_RE.match(cleaned) or ".." in cleaned or _FILE_EXT_RE.search(cleaned):
        errors.append(f"{path}: 不能包含文件路径或工程文件名")
        return ""
    return cleaned


def _validate_font_name(
    value: Any,
    path: str,
    *,
    allow_empty: bool,
    errors: list[str],
) -> str:
    if not isinstance(value, str):
        errors.append(f"{path}: 必须是字符串，收到 {type(value).__name__}")
        return ""
    cleaned = value.strip()
    if not cleaned:
        if allow_empty:
            return ""
        errors.append(f"{path}: 字体名称不能为空")
        return ""
    if len(cleaned) > 120:
        errors.append(f"{path}: 字体名称长度超过上限 120 字符")
        return ""
    if _CONTROL_CHARS_RE.search(cleaned) or _INVALID_FONT_CHARS_RE.search(cleaned):
        errors.append(f"{path}: 字体名称包含非法字符 {value!r}")
        return ""
    if (
        "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or ".." in cleaned
        or _FILE_EXT_RE.search(cleaned)
    ):
        errors.append(f"{path}: 仅允许字体名称，禁止携带文件路径 {value!r}")
        return ""
    return cleaned


def _validate_font_tier(raw: Any, path: str, errors: list[str]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        errors.append(f"{path}: 必须是对象，收到 {type(raw).__name__}")
        return {}
    _check_allowed_keys(raw, ALLOWED_FONT_FIELDS, path, errors, required=ALLOWED_FONT_FIELDS)
    out: dict[str, Any] = {}
    if "font_name" in raw:
        out["font_name"] = _validate_font_name(
            raw["font_name"], f"{path}.font_name", allow_empty=False, errors=errors
        )
    if "face_name" in raw:
        out["face_name"] = _validate_enum_field(
            raw["face_name"], f"{path}.face_name", ("Regular", "Bold"), errors
        )
    if "size" in raw:
        out["size"] = _validate_int_field(raw["size"], f"{path}.size", 12, 220, errors)
    if "edge1" in raw:
        out["edge1"] = _validate_int_field(raw["edge1"], f"{path}.edge1", 0, 36, errors)
    if "use_edge2" in raw:
        out["use_edge2"] = _validate_bool_field(raw["use_edge2"], f"{path}.use_edge2", errors)
    if "edge2" in raw:
        out["edge2"] = _validate_int_field(raw["edge2"], f"{path}.edge2", 0, 36, errors)
    if "x_scale" in raw:
        out["x_scale"] = _validate_int_field(raw["x_scale"], f"{path}.x_scale", 50, 150, errors)
    if "kana_font_name" in raw:
        out["kana_font_name"] = _validate_font_name(
            raw["kana_font_name"], f"{path}.kana_font_name", allow_empty=True, errors=errors
        )
    if "latin_font_name" in raw:
        out["latin_font_name"] = _validate_font_name(
            raw["latin_font_name"], f"{path}.latin_font_name", allow_empty=True, errors=errors
        )
    return out


def _validate_brush(raw: Any, path: str, errors: list[str]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        errors.append(f"{path}: 必须是对象，收到 {type(raw).__name__}")
        return {}
    _check_allowed_keys(raw, ALLOWED_BRUSH_FIELDS, path, errors, required=ALLOWED_BRUSH_FIELDS)

    mode = (
        _validate_enum_field(raw["mode"], f"{path}.mode", ("solid", "gradient"), errors)
        if "mode" in raw
        else "solid"
    )
    solid_color = (
        _validate_hex_color(raw["solid_color"], f"{path}.solid_color", errors)
        if "solid_color" in raw
        else "#FFFFFF"
    )

    angle = 90.0
    if "angle" in raw:
        raw_angle = raw["angle"]
        if not _is_number(raw_angle) or not math.isfinite(float(raw_angle)):
            errors.append(f"{path}.angle: 必须是 0–360 之间的有限数值，收到 {raw_angle!r}")
        else:
            angle_f = float(raw_angle)
            if not (0.0 <= angle_f <= 360.0):
                errors.append(f"{path}.angle: 超出允许范围 0–360，收到 {raw_angle}")
            else:
                angle = (round(angle_f % 360.0, 2) % 360.0) + 0.0

    norm_stops: list[dict[str, Any]] = []
    if "stops" in raw:
        raw_stops = raw["stops"]
        if not isinstance(raw_stops, list):
            errors.append(f"{path}.stops: 必须是列表，收到 {type(raw_stops).__name__}")
        else:
            if mode == "gradient" and len(raw_stops) < 2:
                errors.append(f"{path}.stops: 渐变模式至少需要 2 个色标，收到 {len(raw_stops)} 个")
            for idx, stop in enumerate(raw_stops):
                stop_path = f"{path}.stops[{idx}]"
                if not isinstance(stop, Mapping):
                    errors.append(f"{stop_path}: 必须是对象，收到 {type(stop).__name__}")
                    continue
                _check_allowed_keys(stop, ALLOWED_STOP_FIELDS, stop_path, errors, required=ALLOWED_STOP_FIELDS)
                if "position" not in stop or "color" not in stop:
                    continue
                raw_pos = stop["position"]
                if not _is_number(raw_pos) or not math.isfinite(float(raw_pos)):
                    errors.append(f"{stop_path}.position: 必须是 0.0–1.0 之间的有限数值，收到 {raw_pos!r}")
                    continue
                pos_f = float(raw_pos)
                if not (0.0 <= pos_f <= 1.0):
                    errors.append(f"{stop_path}.position: 超出允许范围 0.0–1.0，收到 {raw_pos}")
                    continue
                color = _validate_hex_color(stop["color"], f"{stop_path}.color", errors)
                norm_stops.append({"position": round(pos_f + 0.0, 6), "color": color})

    norm_stops.sort(key=lambda item: item["position"])
    if mode == "solid":
        if not norm_stops:
            norm_stops = [
                {"position": 0.0, "color": solid_color},
                {"position": 1.0, "color": solid_color},
            ]
        elif len(norm_stops) == 1:
            norm_stops.append({"position": 1.0, "color": norm_stops[0]["color"]})

    return {
        "mode": mode,
        "solid_color": solid_color,
        "stops": norm_stops,
        "angle": angle,
    }


def validate_style_payload(payload: Any) -> dict[str, Any]:
    """Validate and normalize a versioned Nico style transfer JSON sub-object.

    Shared by ``export_style``, ``preview_style``, and ``apply_style``.
    Raises ``NicoStyleValidationError`` (a ``ValueError`` subclass) listing
    specific field errors on unknown versions, invalid values, forbidden
    fields, or structural corruption.
    """
    if not isinstance(payload, Mapping):
        raise NicoStyleValidationError(
            f"payload: 必须是 JSON 对象，收到 {type(payload).__name__}"
        )

    if "version" not in payload:
        raise NicoStyleValidationError("version: 缺少必需的版本字段")
    version = payload["version"]
    if not _is_int(version):
        raise NicoStyleValidationError(f"version: 必须是整数，收到 {version!r}")
    if version not in SUPPORTED_VERSIONS:
        raise NicoStyleValidationError(
            f"version: 不支持的版本 {version}（仅支持版本 {SUPPORTED_VERSIONS[0]}）"
        )

    if "schema" in payload and payload["schema"] != SCHEMA:
        raise NicoStyleValidationError(
            f"schema: 未知 schema {payload['schema']!r}（预期 {SCHEMA!r}）"
        )

    errors: list[str] = []
    _check_allowed_keys(
        payload,
        ALLOWED_TOP_LEVEL_FIELDS,
        "",
        errors,
        required=("version", "style", "layout"),
    )

    norm_style: dict[str, Any] = {}
    raw_style = payload.get("style")
    if "style" in payload:
        if not isinstance(raw_style, Mapping):
            errors.append(f"style: 必须是对象，收到 {type(raw_style).__name__}")
        else:
            _check_allowed_keys(
                raw_style,
                ALLOWED_STYLE_FIELDS,
                "style",
                errors,
                required=ALLOWED_STYLE_FIELDS,
            )
            if "name" in raw_style:
                norm_style["name"] = _validate_style_name(raw_style["name"], "style.name", errors)
            for tier_key in ("main_font", "ruby_font", "romaji_font"):
                if tier_key in raw_style:
                    norm_style[tier_key] = _validate_font_tier(
                        raw_style[tier_key], f"style.{tier_key}", errors
                    )
            if "ruby_sweep" in raw_style:
                norm_style["ruby_sweep"] = _validate_bool_field(
                    raw_style["ruby_sweep"], "style.ruby_sweep", errors
                )
            if "ruby_color_mode" in raw_style:
                norm_style["ruby_color_mode"] = _validate_enum_field(
                    raw_style["ruby_color_mode"], "style.ruby_color_mode", ("follow", "custom"), errors
                )
            for color_key in ("ruby_before_color", "ruby_after_color", "ruby_edge_color"):
                if color_key in raw_style:
                    norm_style[color_key] = _validate_hex_color(
                        raw_style[color_key], f"style.{color_key}", errors
                    )
            if "romaji_sweep" in raw_style:
                norm_style["romaji_sweep"] = _validate_bool_field(
                    raw_style["romaji_sweep"], "style.romaji_sweep", errors
                )
            if "romaji_color_mode" in raw_style:
                norm_style["romaji_color_mode"] = _validate_enum_field(
                    raw_style["romaji_color_mode"], "style.romaji_color_mode", ("follow", "custom"), errors
                )
            for color_key in ("romaji_before_color", "romaji_after_color", "romaji_edge_color"):
                if color_key in raw_style:
                    norm_style[color_key] = _validate_hex_color(
                        raw_style[color_key], f"style.{color_key}", errors
                    )
            if "romaji_case" in raw_style:
                norm_style["romaji_case"] = _validate_enum_field(
                    raw_style["romaji_case"], "style.romaji_case", ("lower", "title", "upper"), errors
                )
            if "brushes" in raw_style:
                raw_brushes = raw_style["brushes"]
                if not isinstance(raw_brushes, Mapping):
                    errors.append(f"style.brushes: 必须是对象，收到 {type(raw_brushes).__name__}")
                else:
                    _check_allowed_keys(
                        raw_brushes,
                        ALLOWED_BRUSH_SLOTS,
                        "style.brushes",
                        errors,
                        required=REQUIRED_BRUSH_SLOTS,
                    )
                    norm_brushes: dict[str, dict[str, Any]] = {}
                    for slot in ALLOWED_BRUSH_SLOTS:
                        if slot in raw_brushes:
                            norm_brushes[slot] = _validate_brush(
                                raw_brushes[slot], f"style.brushes.{slot}", errors
                            )
                    norm_style["brushes"] = norm_brushes
            if "decor_kind" in raw_style:
                norm_style["decor_kind"] = _validate_int_field(
                    raw_style["decor_kind"], "style.decor_kind", 0, 2, errors
                )
            if "decor_size" in raw_style:
                norm_style["decor_size"] = _validate_int_field(
                    raw_style["decor_size"], "style.decor_size", 0, 32, errors
                )
            if "blur_level" in raw_style:
                norm_style["blur_level"] = _validate_int_field(
                    raw_style["blur_level"], "style.blur_level", 0, 20, errors
                )

    norm_layout: dict[str, Any] = {}
    raw_layout = payload.get("layout")
    if "layout" in payload:
        if not isinstance(raw_layout, Mapping):
            errors.append(f"layout: 必须是对象，收到 {type(raw_layout).__name__}")
        else:
            _check_allowed_keys(
                raw_layout,
                ALLOWED_LAYOUT_FIELDS,
                "layout",
                errors,
                required=ALLOWED_LAYOUT_FIELDS,
            )
            for field_name in ALLOWED_LAYOUT_FIELDS:
                if field_name in raw_layout:
                    low, high, _label = _LAYOUT_FIELD_SPECS[field_name]
                    norm_layout[field_name] = _validate_int_field(
                        raw_layout[field_name], f"layout.{field_name}", low, high, errors
                    )

    if errors:
        raise NicoStyleValidationError("；".join(errors), errors=errors)

    return {
        "schema": SCHEMA,
        "version": SCHEMA_VERSION,
        "style": norm_style,
        "layout": norm_layout,
    }


def _export_font_tier(spec: FontTierSpec) -> dict[str, Any]:
    return {
        "font_name": spec.font_name,
        "face_name": spec.face_name,
        "size": int(spec.size),
        "edge1": int(spec.edge1),
        "use_edge2": bool(spec.use_edge2),
        "edge2": int(spec.edge2),
        "x_scale": int(spec.x_scale),
        "kana_font_name": spec.kana_font_name,
        "latin_font_name": spec.latin_font_name,
    }


def _export_brush(brush: BrushSpec) -> dict[str, Any]:
    return {
        "mode": brush.mode,
        "solid_color": brush.solid_color,
        "stops": [
            {"position": round(float(s.position), 6), "color": s.color}
            for s in sorted(brush.stops, key=lambda x: x.position)
        ],
        "angle": (round(float(brush.angle) % 360.0, 2) % 360.0) + 0.0,
    }


def export_style(config: NicoKaraConfig) -> dict[str, Any]:
    """Export the active Nico style and allowlisted layout fields as a versioned JSON dict."""
    idx = _check_config(config)
    preset = config.presets[idx]
    layout = config.layout

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "version": SCHEMA_VERSION,
        "style": {
            "name": preset.name,
            "main_font": _export_font_tier(preset.main_font),
            "ruby_font": _export_font_tier(preset.ruby_font),
            "romaji_font": _export_font_tier(preset.romaji_font),
            "ruby_sweep": bool(preset.ruby_sweep),
            "ruby_color_mode": preset.ruby_color_mode,
            "ruby_before_color": preset.ruby_before_color,
            "ruby_after_color": preset.ruby_after_color,
            "ruby_edge_color": preset.ruby_edge_color,
            "romaji_sweep": bool(preset.romaji_sweep),
            "romaji_color_mode": preset.romaji_color_mode,
            "romaji_before_color": preset.romaji_before_color,
            "romaji_after_color": preset.romaji_after_color,
            "romaji_edge_color": preset.romaji_edge_color,
            "romaji_case": preset.romaji_case,
            "brushes": {
                slot: _export_brush(preset.brush(slot))
                for slot in ALLOWED_BRUSH_SLOTS
            },
            "decor_kind": int(preset.decor_kind),
            "decor_size": int(preset.decor_size),
            "blur_level": int(preset.blur_level),
        },
        "layout": {
            field_name: int(getattr(layout, field_name))
            for field_name in ALLOWED_LAYOUT_FIELDS
        },
    }
    return validate_style_payload(payload)


def _format_brush_summary(brush_dict: Mapping[str, Any], *, detailed: bool = False) -> str:
    mode = brush_dict["mode"]
    solid = brush_dict["solid_color"]
    angle = brush_dict["angle"]
    stops = brush_dict["stops"]
    stops_str = ", ".join(f"{s['position']:g}:{s['color']}" for s in stops)
    if mode == "gradient":
        base = f"gradient([{stops_str}], {angle:g}°)"
        return f"{base} (solid={solid})" if detailed else base
    base = f"solid({solid})"
    return f"{base} (stops=[{stops_str}], {angle:g}°)" if detailed else base


def _format_value(value: Any) -> str:
    if isinstance(value, str):
        return value if value != "" else "（空）"
    return str(value)


def preview_style(config: NicoKaraConfig, payload: Any) -> list[str]:
    """Validate ``payload`` and list every field change it would make to ``config``.

    Read-only: never mutates ``config`` or ``payload``. Uses the exact same
    validation rules as ``apply_style``.
    """
    idx = _check_config(config)
    clean = validate_style_payload(payload)
    cur_preset = config.presets[idx]
    cur_layout = config.layout

    changes: list[str] = []
    inc_style = clean["style"]

    if cur_preset.name != inc_style["name"]:
        changes.append(
            f"style.name（{_STYLE_SCALAR_LABELS['name']}）: "
            f"{_format_value(cur_preset.name)} -> {_format_value(inc_style['name'])}"
        )

    for tier_key in ("main_font", "ruby_font", "romaji_font"):
        cur_tier = _export_font_tier(getattr(cur_preset, tier_key))
        inc_tier = inc_style[tier_key]
        tier_label = _FONT_TIER_LABELS[tier_key]
        for field_name in ALLOWED_FONT_FIELDS:
            old_val = cur_tier[field_name]
            new_val = inc_tier[field_name]
            if old_val != new_val:
                changes.append(
                    f"style.{tier_key}.{field_name}（{tier_label}{_FONT_FIELD_LABELS[field_name]}）: "
                    f"{_format_value(old_val)} -> {_format_value(new_val)}"
                )

    for field_name in (
        "ruby_sweep",
        "ruby_color_mode",
        "ruby_before_color",
        "ruby_after_color",
        "ruby_edge_color",
        "romaji_sweep",
        "romaji_color_mode",
        "romaji_before_color",
        "romaji_after_color",
        "romaji_edge_color",
        "romaji_case",
    ):
        old_val = getattr(cur_preset, field_name)
        new_val = inc_style[field_name]
        if old_val != new_val:
            changes.append(
                f"style.{field_name}（{_STYLE_SCALAR_LABELS[field_name]}）: "
                f"{_format_value(old_val)} -> {_format_value(new_val)}"
            )

    inc_brushes = inc_style["brushes"]
    for slot in ALLOWED_BRUSH_SLOTS:
        if slot not in inc_brushes:
            continue
        cur_brush = _export_brush(cur_preset.brush(slot))
        inc_brush = inc_brushes[slot]
        if cur_brush != inc_brush:
            old_desc = _format_brush_summary(cur_brush)
            new_desc = _format_brush_summary(inc_brush)
            if old_desc == new_desc:
                old_desc = _format_brush_summary(cur_brush, detailed=True)
                new_desc = _format_brush_summary(inc_brush, detailed=True)
            changes.append(
                f"style.brushes.{slot}（{_BRUSH_SLOT_LABELS[slot]}）: {old_desc} -> {new_desc}"
            )

    for field_name in ("decor_kind", "decor_size", "blur_level"):
        old_val = int(getattr(cur_preset, field_name))
        new_val = inc_style[field_name]
        if old_val != new_val:
            changes.append(
                f"style.{field_name}（{_STYLE_SCALAR_LABELS[field_name]}）: "
                f"{_format_value(old_val)} -> {_format_value(new_val)}"
            )

    inc_layout = clean["layout"]
    for field_name in ALLOWED_LAYOUT_FIELDS:
        old_val = int(getattr(cur_layout, field_name))
        new_val = inc_layout[field_name]
        if old_val != new_val:
            _low, _high, label = _LAYOUT_FIELD_SPECS[field_name]
            changes.append(
                f"layout.{field_name}（{label}）: {_format_value(old_val)} -> {_format_value(new_val)}"
            )

    return changes


def apply_style(config: NicoKaraConfig, payload: Any) -> NicoKaraConfig:
    """Validate ``payload`` and return an independent copy of ``config`` with the active style updated.

    Only updates ``presets[active_preset_index]`` and ``ALLOWED_LAYOUT_FIELDS``.
    Preserves all other presets, ``active_preset_index``, video parameters,
    reading mode, cue dot settings, timing settings, and file bindings.
    """
    idx = _check_config(config)
    clean = validate_style_payload(payload)

    updated = deepcopy(config)
    cur_preset = updated.presets[idx]
    inc_style = clean["style"]

    new_brushes = {
        slot: deepcopy(cur_preset.brush(slot))
        for slot in ALLOWED_BRUSH_SLOTS
    }
    for slot, brush_dict in inc_style["brushes"].items():
        new_brushes[slot] = BrushSpec.from_dict(brush_dict)

    updated.presets[idx] = NicoStylePreset(
        name=inc_style["name"],
        main_font=FontTierSpec(**inc_style["main_font"]),
        ruby_font=FontTierSpec(**inc_style["ruby_font"]),
        romaji_font=FontTierSpec(**inc_style["romaji_font"]),
        ruby_sweep=inc_style["ruby_sweep"],
        ruby_color_mode=inc_style["ruby_color_mode"],
        ruby_before_color=inc_style["ruby_before_color"],
        ruby_after_color=inc_style["ruby_after_color"],
        ruby_edge_color=inc_style["ruby_edge_color"],
        romaji_sweep=inc_style["romaji_sweep"],
        romaji_color_mode=inc_style["romaji_color_mode"],
        romaji_before_color=inc_style["romaji_before_color"],
        romaji_after_color=inc_style["romaji_after_color"],
        romaji_edge_color=inc_style["romaji_edge_color"],
        romaji_case=inc_style["romaji_case"],
        brushes=new_brushes,
        decor_kind=inc_style["decor_kind"],
        decor_size=inc_style["decor_size"],
        blur_level=inc_style["blur_level"],
    )

    inc_layout = clean["layout"]
    for field_name in ALLOWED_LAYOUT_FIELDS:
        setattr(updated.layout, field_name, inc_layout[field_name])

    return updated


COLLECTION_SCHEMA = "utatsumugi.nico_style_collection.v1"
MAX_COLLECTION_STYLES = 64


def validate_collection(data: Any) -> list[dict[str, Any]]:
    """Accept only existing, allowlisted v1 style objects under one envelope."""
    if (not isinstance(data, Mapping) or set(data) != {"schema", "styles"}
            or data["schema"] != COLLECTION_SCHEMA):
        raise NicoStyleValidationError("不支持的 Nico 样式组格式")
    styles = data["styles"]
    if not isinstance(styles, list) or not 1 <= len(styles) <= MAX_COLLECTION_STYLES:
        raise NicoStyleValidationError("样式组须包含 1–64 个样式")
    items = [validate_style_payload(style) for style in styles]
    if any(item["layout"] != items[0]["layout"] for item in items):
        raise NicoStyleValidationError("样式组中的全局排版须一致")
    return items


def _collection_indices(indices, count):
    selected = list(indices)
    if (not selected or len(selected) > MAX_COLLECTION_STYLES
            or any(type(i) is not int or not 0 <= i < count for i in selected)
            or len(set(selected)) != len(selected)):
        raise NicoStyleValidationError("请选择有效且不重复的样式")
    return sorted(selected)


def export_collection(config, indices):
    _check_config(config)
    snapshot = deepcopy(config)
    items = []
    for index in _collection_indices(indices, len(config.presets)):
        snapshot.active_preset_index = index
        items.append(export_style(snapshot))
    data = {"schema": COLLECTION_SCHEMA, "styles": items}
    validate_collection(data)
    return data


def apply_collection(config, data, indices, *, include_layout=False):
    """Append selected presets without switching or replacing the active preset."""
    active = _check_config(config)
    items = validate_collection(data)
    selected = _collection_indices(indices, len(items))
    result = deepcopy(config)
    # Use the existing transfer contract with a neutral preset, never a target
    # preset, so omitted optional brushes cannot inherit target project state.
    neutral = deepcopy(config)
    neutral.presets = [NicoStylePreset()]
    neutral.active_preset_index = 0
    names = {preset.name.casefold() for preset in result.presets}
    for i in selected:
        incoming = apply_style(neutral, items[i])
        preset = incoming.active_preset
        base = preset.name
        counter = 2
        while preset.name.casefold() in names:
            suffix = f" ({counter})"
            preset.name = base[:120 - len(suffix)] + suffix
            counter += 1
        names.add(preset.name.casefold())
        result.presets.append(preset)
    if include_layout:
        for key, value in items[0]["layout"].items():
            setattr(result.layout, key, value)
    result.active_preset_index = active
    return result
