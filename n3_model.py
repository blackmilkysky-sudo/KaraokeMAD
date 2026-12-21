"""Bidirectional NicoKara Maker 3 (.n3proj) data model, presets, and serializer.

Supports:
- Lossless import of real NicoKara Maker 3 Ver 13.x .n3proj ZIP archives (and minimal test projects).
- Editing 6-brush multi-stop linear gradients (before/after x fill/edge1/edge2 + decor),
  dual outlines (EdgeSize + UseEdge2 + EdgeSize2), main/ruby font tiers, shadow/decor,
  and dual-row staggered / centered / single-bottom layout settings.
- Lossless template-cloning export (preserving untouched ZIP members and extra fields)
  AND standalone from-scratch .n3proj creation when no template exists.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import karaoke
import layout as n3_layout
import lyrics
from ruby_positions import format_tick

APP_VER = "Ver 13.90"
ZERO_TIME = "0001-01-01T00:00:00"

# Canonical brush key -> (NicoKara BrushInfos index, Chinese label, N3 SettingsName)
BRUSH_SLOTS: tuple[tuple[str, int, str, str], ...] = (
    ("before_fill", 4, "走字前 · 文字", "走字前 / 文字颜色"),
    ("before_edge1", 5, "走字前 · 第一描边", "描边颜色"),
    ("before_edge2", 6, "走字前 · 第二描边", "描边 2 颜色"),
    ("after_fill", 0, "走字后 · 文字", "走字后 / 文字颜色"),
    ("after_edge1", 1, "走字后 · 第一描边", "描边颜色"),
    ("after_edge2", 2, "走字后 · 第二描边", "描边 2 颜色"),
)

ALL_BRUSH_SLOTS: tuple[tuple[str, int, str, str], ...] = (
    ("after_fill", 0, "走字后 · 文字", "走字后 / 文字颜色"),
    ("after_edge1", 1, "走字后 · 第一描边", "描边颜色"),
    ("after_edge2", 2, "走字后 · 第二描边", "描边 2 颜色"),
    ("after_decor", 3, "走字后 · 阴影/装饰", "装饰颜色"),
    ("before_fill", 4, "走字前 · 文字", "走字前 / 文字颜色"),
    ("before_edge1", 5, "走字前 · 第一描边", "描边颜色"),
    ("before_edge2", 6, "走字前 · 第二描边", "描边 2 颜色"),
    ("before_decor", 7, "走字前 · 阴影/装饰", "装饰颜色"),
)

LAYOUT_MODES: tuple[tuple[str, str], ...] = (
    ("dual_stagger", "双行上下错落（左/右）"),
    ("dual_center", "双行居中上下"),
    ("single_bottom", "单行水平居中"),
)

_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def normalize_hex(value: str, fallback: str = "#FFFFFF") -> str:
    text = str(value or "").strip()
    if text and not text.startswith("#") and len(text) == 6:
        text = "#" + text
    if _HEX_RE.fullmatch(text):
        return text.upper()
    return fallback.upper()


def _hex_to_rgb01(hex_color: str) -> tuple[float, float, float]:
    h = normalize_hex(hex_color)
    return (
        int(h[1:3], 16) / 255.0,
        int(h[3:5], 16) / 255.0,
        int(h[5:7], 16) / 255.0,
    )


def _rgb01_to_hex(color: dict | None, fallback: str = "#FFFFFF") -> str:
    if not isinstance(color, dict):
        return normalize_hex(fallback)
    try:
        r = max(0.0, min(1.0, float(color["R"])))
        g = max(0.0, min(1.0, float(color["G"])))
        b = max(0.0, min(1.0, float(color["B"])))
        return f"#{round(r * 255):02X}{round(g * 255):02X}{round(b * 255):02X}"
    except (KeyError, TypeError, ValueError):
        return normalize_hex(fallback)


def _make_dx_color(hex_color: str, alpha: float = 1.0) -> dict:
    r, g, b = _hex_to_rgb01(hex_color)
    total = r + g + b
    return {
        "R": round(r, 8),
        "G": round(g, 8),
        "B": round(b, 8),
        "A": round(max(0.0, min(1.0, float(alpha))), 8),
        "SumRGB": round(total, 8),
        "Average": round(total / 3.0, 8),
        "Luma": round(0.299 * r + 0.587 * g + 0.114 * b, 8),
    }


def _make_solid_color_obj(hex_color: str) -> dict:
    h = normalize_hex(hex_color)
    return {
        "DxColor": _make_dx_color(h, 1.0),
        "Web16": h[1:],
        "Guid": str(uuid4()),
        "LastModified": ZERO_TIME,
        "CreateAppVer": APP_VER,
        "ModifyAppVer": "",
    }


def _make_size_obj(size: int, reference: int = 1080) -> dict:
    ref = max(1, int(reference))
    sz = max(0, int(size))
    return {
        "Size": sz,
        "Reference": ref,
        "Ratio": sz / ref,
    }


def _read_size_px(setting: dict | None, default: int, ref_height: int = 1080) -> int:
    if not isinstance(setting, dict):
        return default
    size = setting.get("Size")
    ref = setting.get("Reference")
    ratio = setting.get("Ratio")
    if isinstance(ref, (int, float)) and ref > 0 and isinstance(size, (int, float)):
        return max(0, round(float(size) * ref_height / float(ref)))
    if isinstance(ratio, (int, float)) and math.isfinite(ratio) and ratio >= 0:
        return max(0, round(float(ratio) * ref_height))
    if isinstance(size, (int, float)) and size >= 0:
        return max(0, round(float(size)))
    return default


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class GradientStop:
    position: float
    color: str

    def __post_init__(self) -> None:
        pos = float(self.position)
        if not math.isfinite(pos):
            pos = 0.0
        self.position = max(0.0, min(1.0, pos))
        self.color = normalize_hex(self.color)

    def to_dict(self) -> dict:
        return {"position": round(self.position, 6), "color": self.color}

    @classmethod
    def from_dict(cls, data: dict) -> "GradientStop":
        return cls(
            position=float(data.get("position", 0.0)),
            color=str(data.get("color", "#FFFFFF")),
        )


@dataclass
class BrushSpec:
    mode: str = "solid"  # "solid" | "gradient"
    solid_color: str = "#FFFFFF"
    stops: list[GradientStop] = field(default_factory=list)
    angle: float = 90.0  # 90 = top-to-bottom (NicoKara Maker 3 native vertical gradient)

    def __post_init__(self) -> None:
        self.mode = "gradient" if self.mode == "gradient" else "solid"
        self.solid_color = normalize_hex(self.solid_color)
        self.stops = sorted(
            [s if isinstance(s, GradientStop) else GradientStop.from_dict(s) for s in self.stops],
            key=lambda s: s.position,
        )
        if not self.stops:
            self.stops = [
                GradientStop(0.0, self.solid_color),
                GradientStop(1.0, self.solid_color),
            ]
        elif len(self.stops) == 1:
            self.stops.append(GradientStop(1.0, self.stops[0].color))
        angle = float(self.angle)
        self.angle = angle % 360.0 if math.isfinite(angle) else 90.0

    def representative_color(self) -> str:
        """Return a single hex color representing this brush (for ASS fallback / chips)."""
        if self.mode == "gradient" and self.stops:
            mid = self.stops[len(self.stops) // 2]
            return mid.color
        return self.solid_color

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "solid_color": self.solid_color,
            "stops": [s.to_dict() for s in self.stops],
            "angle": round(self.angle, 2),
        }

    @classmethod
    def from_dict(cls, data: dict | None, fallback_color: str = "#FFFFFF") -> "BrushSpec":
        if not isinstance(data, dict):
            return cls(mode="solid", solid_color=fallback_color)
        return cls(
            mode=str(data.get("mode", "solid")),
            solid_color=str(data.get("solid_color", fallback_color)),
            stops=[GradientStop.from_dict(s) for s in data.get("stops") or []],
            angle=float(data.get("angle", 90.0)),
        )

    @classmethod
    def from_n3_brush(cls, n3_brush: dict | None, fallback_color: str = "#FFFFFF") -> "BrushSpec":
        if not isinstance(n3_brush, dict):
            return cls(mode="solid", solid_color=fallback_color)
        solid_obj = n3_brush.get("SolidColor")
        if isinstance(solid_obj, dict) and isinstance(solid_obj.get("DxColor"), dict):
            solid = _rgb01_to_hex(solid_obj["DxColor"], fallback_color)
        elif isinstance(solid_obj, dict) and solid_obj.get("Web16"):
            solid = normalize_hex(str(solid_obj["Web16"]), fallback_color)
        elif isinstance(n3_brush.get("Color"), dict):
            solid = _rgb01_to_hex(n3_brush["Color"], fallback_color)
        else:
            solid = normalize_hex(fallback_color)

        stops: list[GradientStop] = []
        for raw_stop in n3_brush.get("GradientStops") or []:
            if not isinstance(raw_stop, dict):
                continue
            pos = raw_stop.get("Position")
            col = raw_stop.get("Color")
            if pos is None or not isinstance(col, dict):
                continue
            stops.append(GradientStop(float(pos), _rgb01_to_hex(col, solid)))

        mode = "gradient" if n3_brush.get("SelectedBrushTypeIndex") == 1 and stops else "solid"
        return cls(mode=mode, solid_color=solid, stops=stops, angle=90.0)

    def apply_to_n3_brush(self, n3_brush: dict, settings_name: str, index: int = 0) -> dict:
        out = deepcopy(n3_brush) if isinstance(n3_brush, dict) else {}
        out["SelectedBrushTypeIndex"] = 1 if self.mode == "gradient" else 0
        solid_obj = out.get("SolidColor")
        if isinstance(solid_obj, dict):
            solid_obj["DxColor"] = _make_dx_color(self.solid_color, 1.0)
            solid_obj["Web16"] = normalize_hex(self.solid_color)[1:]
        else:
            out["SolidColor"] = _make_solid_color_obj(self.solid_color)
        out["GradientStops"] = [
            {"Position": round(s.position, 6), "Color": _make_dx_color(s.color, 1.0)}
            for s in sorted(self.stops, key=lambda x: x.position)
        ]
        out.setdefault("BitmapPath", "")
        out.setdefault("BitmapScale", 100)
        out.setdefault("SettingsName", settings_name)
        out.setdefault("Index", index)
        out.setdefault("Synchronize", False)
        out.setdefault("SynchronizedTime", ZERO_TIME)
        out.setdefault("Guid", str(uuid4()))
        out.setdefault("LastModified", ZERO_TIME)
        out.setdefault("CreateAppVer", APP_VER)
        out["ModifyAppVer"] = APP_VER
        return out


@dataclass
class FontTierSpec:
    font_name: str = "Meiryo UI"
    face_name: str = "Bold"  # "Regular" | "Bold"
    size: int = 76
    edge1: int = 5
    use_edge2: bool = True
    edge2: int = 4
    x_scale: int = 100
    kana_font_name: str = ""
    latin_font_name: str = ""

    def __post_init__(self) -> None:
        self.font_name = (self.font_name or "Meiryo UI").strip()
        self.face_name = "Bold" if "bold" in (self.face_name or "").lower() else "Regular"
        self.size = max(12, min(220, int(self.size)))
        self.edge1 = max(0, min(36, int(self.edge1)))
        self.use_edge2 = bool(self.use_edge2)
        self.edge2 = max(0, min(36, int(self.edge2)))
        self.x_scale = max(50, min(150, int(self.x_scale or 100)))
        self.kana_font_name = (self.kana_font_name or "").strip()
        self.latin_font_name = (self.latin_font_name or "").strip()

    def to_dict(self) -> dict:
        return {
            "font_name": self.font_name,
            "face_name": self.face_name,
            "size": self.size,
            "edge1": self.edge1,
            "use_edge2": self.use_edge2,
            "edge2": self.edge2,
            "x_scale": self.x_scale,
            "kana_font_name": self.kana_font_name,
            "latin_font_name": self.latin_font_name,
        }

    @classmethod
    def from_dict(cls, data: dict | None, *, default_size: int = 76, default_edge1: int = 5) -> "FontTierSpec":
        if not isinstance(data, dict):
            return cls(size=default_size, edge1=default_edge1)
        return cls(
            font_name=str(data.get("font_name", "Meiryo UI")),
            face_name=str(data.get("face_name", "Bold")),
            size=int(data.get("size", default_size)),
            edge1=int(data.get("edge1", default_edge1)),
            use_edge2=bool(data.get("use_edge2", True)),
            edge2=int(data.get("edge2", 4)),
            x_scale=int(data.get("x_scale", 100)),
            kana_font_name=str(data.get("kana_font_name", "")),
            latin_font_name=str(data.get("latin_font_name", "")),
        )


def _default_brushes() -> dict[str, BrushSpec]:
    return {
        "before_fill": BrushSpec(
            mode="gradient",
            solid_color="#FFFFFF",
            stops=[
                GradientStop(0.0, "#FFFFFF"),
                GradientStop(0.45, "#FFFFFF"),
                GradientStop(1.0, "#AEEBFF"),
            ],
            angle=90.0,
        ),
        "before_edge1": BrushSpec(
            mode="gradient",
            solid_color="#0D1F4B",
            stops=[
                GradientStop(0.0, "#122961"),
                GradientStop(0.55, "#0A173B"),
                GradientStop(1.0, "#050B1F"),
            ],
            angle=90.0,
        ),
        "before_edge2": BrushSpec(
            mode="solid",
            solid_color="#D9F6FF",
            stops=[GradientStop(0.0, "#EBFBFF"), GradientStop(1.0, "#9CE4FF")],
            angle=90.0,
        ),
        "before_decor": BrushSpec(mode="solid", solid_color="#000000"),
        "after_fill": BrushSpec(
            mode="gradient",
            solid_color="#6BD8FF",
            stops=[
                GradientStop(0.0, "#9BF1FF"),
                GradientStop(0.55, "#74C7FF"),
                GradientStop(1.0, "#EA90FF"),
            ],
            angle=90.0,
        ),
        "after_edge1": BrushSpec(
            mode="solid",
            solid_color="#FFFFFF",
            stops=[GradientStop(0.0, "#FFFFFF"), GradientStop(1.0, "#E4ECFF")],
            angle=90.0,
        ),
        "after_edge2": BrushSpec(
            mode="gradient",
            solid_color="#2A4C9E",
            stops=[GradientStop(0.0, "#3D6CE0"), GradientStop(1.0, "#7C3BC4")],
            angle=90.0,
        ),
        "after_decor": BrushSpec(mode="solid", solid_color="#000000"),
    }


@dataclass
class NicoStylePreset:
    name: str = "晴空蓝紫"
    main_font: FontTierSpec = field(
        default_factory=lambda: FontTierSpec(
            font_name="Meiryo UI", face_name="Bold", size=76, edge1=5, use_edge2=True, edge2=3
        )
    )
    ruby_font: FontTierSpec = field(
        default_factory=lambda: FontTierSpec(
            font_name="Meiryo UI", face_name="Bold", size=34, edge1=3, use_edge2=True, edge2=2
        )
    )
    romaji_font: FontTierSpec = field(
        default_factory=lambda: FontTierSpec(
            font_name="Meiryo UI", face_name="Regular", size=30, edge1=3, use_edge2=False, edge2=2
        )
    )
    ruby_sweep: bool = True
    ruby_color_mode: str = "follow"  # "follow" | "custom"
    ruby_before_color: str = "#FFFFFF"
    ruby_after_color: str = "#6BD8FF"
    ruby_edge_color: str = "#102445"
    romaji_sweep: bool = True
    romaji_color_mode: str = "follow"  # "follow" | "custom"
    romaji_before_color: str = "#FFFFFF"
    romaji_after_color: str = "#6BD8FF"
    romaji_edge_color: str = "#102445"
    romaji_case: str = "lower"  # "lower" | "title" | "upper"
    brushes: dict[str, BrushSpec] = field(default_factory=_default_brushes)
    decor_kind: int = 2  # 0 = none, 2 = drop shadow
    decor_size: int = 7
    blur_level: int = 0

    def __post_init__(self) -> None:
        self.name = (self.name or "默认样式").strip()
        defaults = _default_brushes()
        merged: dict[str, BrushSpec] = {}
        for key, default_brush in defaults.items():
            raw = self.brushes.get(key)
            if isinstance(raw, BrushSpec):
                merged[key] = raw
            elif isinstance(raw, dict):
                merged[key] = BrushSpec.from_dict(raw, default_brush.solid_color)
            else:
                merged[key] = deepcopy(default_brush)
        self.brushes = merged
        self.ruby_sweep = bool(self.ruby_sweep)
        self.ruby_color_mode = "custom" if self.ruby_color_mode == "custom" else "follow"
        self.ruby_before_color = normalize_hex(self.ruby_before_color, "#FFFFFF")
        self.ruby_after_color = normalize_hex(self.ruby_after_color, "#6BD8FF")
        self.ruby_edge_color = normalize_hex(self.ruby_edge_color, "#102445")
        self.romaji_sweep = bool(self.romaji_sweep)
        self.romaji_color_mode = "custom" if self.romaji_color_mode == "custom" else "follow"
        self.romaji_before_color = normalize_hex(self.romaji_before_color, "#FFFFFF")
        self.romaji_after_color = normalize_hex(self.romaji_after_color, "#6BD8FF")
        self.romaji_edge_color = normalize_hex(self.romaji_edge_color, "#102445")
        if self.romaji_case not in ("lower", "title", "upper"):
            self.romaji_case = "lower"
        self.decor_kind = int(self.decor_kind)
        self.decor_size = max(0, min(32, int(self.decor_size)))
        self.blur_level = max(0, min(20, int(self.blur_level)))

    def brush(self, key: str) -> BrushSpec:
        return self.brushes[key]

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "main_font": self.main_font.to_dict(),
            "ruby_font": self.ruby_font.to_dict(),
            "romaji_font": self.romaji_font.to_dict(),
            "ruby_sweep": self.ruby_sweep,
            "ruby_color_mode": self.ruby_color_mode,
            "ruby_before_color": self.ruby_before_color,
            "ruby_after_color": self.ruby_after_color,
            "ruby_edge_color": self.ruby_edge_color,
            "romaji_sweep": self.romaji_sweep,
            "romaji_color_mode": self.romaji_color_mode,
            "romaji_before_color": self.romaji_before_color,
            "romaji_after_color": self.romaji_after_color,
            "romaji_edge_color": self.romaji_edge_color,
            "romaji_case": self.romaji_case,
            "brushes": {k: v.to_dict() for k, v in self.brushes.items()},
            "decor_kind": self.decor_kind,
            "decor_size": self.decor_size,
            "blur_level": self.blur_level,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "NicoStylePreset":
        ruby_f = FontTierSpec.from_dict(data.get("ruby_font"), default_size=34, default_edge1=3)
        raw_rom = data.get("romaji_font")
        romaji_f = (
            FontTierSpec.from_dict(raw_rom, default_size=30, default_edge1=3)
            if isinstance(raw_rom, dict)
            else FontTierSpec(
                font_name=ruby_f.font_name,
                face_name="Regular",
                size=max(16, round(ruby_f.size * 0.9)),
                edge1=max(1, ruby_f.edge1),
                use_edge2=False,
                edge2=ruby_f.edge2,
            )
        )
        return cls(
            name=str(data.get("name", "默认样式")),
            main_font=FontTierSpec.from_dict(data.get("main_font"), default_size=76, default_edge1=5),
            ruby_font=ruby_f,
            romaji_font=romaji_f,
            ruby_sweep=bool(data.get("ruby_sweep", True)),
            ruby_color_mode=str(data.get("ruby_color_mode", "follow")),
            ruby_before_color=str(data.get("ruby_before_color", "#FFFFFF")),
            ruby_after_color=str(data.get("ruby_after_color", "#6BD8FF")),
            ruby_edge_color=str(data.get("ruby_edge_color", "#102445")),
            romaji_sweep=bool(data.get("romaji_sweep", True)),
            romaji_color_mode=str(data.get("romaji_color_mode", "follow")),
            romaji_before_color=str(data.get("romaji_before_color", "#FFFFFF")),
            romaji_after_color=str(data.get("romaji_after_color", "#6BD8FF")),
            romaji_edge_color=str(data.get("romaji_edge_color", "#102445")),
            romaji_case=str(data.get("romaji_case", "lower")),
            brushes={
                k: BrushSpec.from_dict(v)
                for k, v in (data.get("brushes") or {}).items()
                if isinstance(k, str)
            },
            decor_kind=int(data.get("decor_kind", 2)),
            decor_size=int(data.get("decor_size", 7)),
            blur_level=int(data.get("blur_level", 0)),
        )

    @classmethod
    def from_n3_preset(cls, n3_preset: dict, fallback_name: str = "导入预设") -> "NicoStylePreset":
        fonts = list(n3_preset.get("FontInfos") or [])
        f0 = fonts[0] if len(fonts) > 0 and isinstance(fonts[0], dict) else {}
        f1 = fonts[1] if len(fonts) > 1 and isinstance(fonts[1], dict) else {}
        f2 = fonts[2] if len(fonts) > 2 and isinstance(fonts[2], dict) else {}
        # Ruby: NicoKara typically puts kana ruby in index 4 (fallback index 3 -> index 0)
        f3 = fonts[3] if len(fonts) > 3 and isinstance(fonts[3], dict) else {}
        f4 = fonts[4] if len(fonts) > 4 and isinstance(fonts[4], dict) else {}

        main_name = (f0.get("FontName") or f1.get("FontName") or "Meiryo UI").strip()
        main_face = (f0.get("FontFaceName") or f1.get("FontFaceName") or "Bold").strip() or "Regular"
        main_size = _read_size_px(f0.get("CharSize"), 76) or 76
        main_edge1 = _read_size_px(f0.get("EdgeSize"), 5)
        main_use_e2 = bool(f0.get("UseEdge2", False))
        main_edge2 = _read_size_px(f0.get("EdgeSize2"), 4)
        main_xscale = int(f0.get("XScale") or 100)

        ruby_name = (f4.get("FontName") or f3.get("FontName") or main_name).strip()
        ruby_face = (f4.get("FontFaceName") or f3.get("FontFaceName") or main_face).strip() or "Regular"
        ruby_size = _read_size_px(f4.get("CharSize"), 0) or _read_size_px(f3.get("CharSize"), 0) or max(20, round(main_size * 0.48))
        ruby_edge1 = _read_size_px(f4.get("EdgeSize"), -1)
        if ruby_edge1 <= 0:
            ruby_edge1 = _read_size_px(f3.get("EdgeSize"), max(2, main_edge1 - 2))
        ruby_use_e2 = bool(f4.get("UseEdge2", f3.get("UseEdge2", main_use_e2)))
        ruby_edge2 = _read_size_px(f4.get("EdgeSize2"), 0) or _read_size_px(f3.get("EdgeSize2"), max(1, main_edge2 - 1))

        main_spec = FontTierSpec(
            font_name=main_name,
            face_name=main_face,
            size=main_size,
            edge1=main_edge1,
            use_edge2=main_use_e2,
            edge2=main_edge2,
            x_scale=main_xscale,
            kana_font_name=(f1.get("FontName") or "").strip(),
            latin_font_name=(f2.get("FontName") or "").strip(),
        )
        ruby_spec = FontTierSpec(
            font_name=ruby_name,
            face_name=ruby_face,
            size=ruby_size,
            edge1=ruby_edge1,
            use_edge2=ruby_use_e2,
            edge2=ruby_edge2,
            x_scale=int(f4.get("XScale") or f3.get("XScale") or 100),
        )

        raw_brushes = list(n3_preset.get("BrushInfos") or [])
        defaults = _default_brushes()
        brushes: dict[str, BrushSpec] = {}
        for key, idx, _, _ in ALL_BRUSH_SLOTS:
            n3_b = raw_brushes[idx] if idx < len(raw_brushes) else None
            brushes[key] = BrushSpec.from_n3_brush(n3_b, defaults[key].solid_color)

        decor_kind = int(n3_preset.get("DecorKind", 2))
        decor_size = _read_size_px(n3_preset.get("DecorSize"), 7)
        blur_level = int(n3_preset.get("BlurLevel", 0))

        return cls(
            name=(n3_preset.get("SettingsName") or fallback_name).strip(),
            main_font=main_spec,
            ruby_font=ruby_spec,
            brushes=brushes,
            decor_kind=decor_kind,
            decor_size=decor_size,
            blur_level=blur_level,
        )

    def apply_to_n3_preset(self, n3_preset: dict | None, index: int = 0) -> dict:
        out = deepcopy(n3_preset) if isinstance(n3_preset, dict) else {}
        existing_fonts = list(out.get("FontInfos") or [])
        tier_meta = [
            ("歌词 / 汉字", "默认字体", self.main_font, self.main_font.font_name, True),
            ("歌词 / 假名", "歌词 / 汉字", self.main_font, self.main_font.kana_font_name or self.main_font.font_name, False),
            ("歌词 / 英数", "歌词 / 汉字", self.main_font, self.main_font.latin_font_name or self.main_font.font_name, False),
            ("注音 / 汉字", "歌词 / 汉字", self.ruby_font, self.ruby_font.font_name if self.ruby_font.font_name != self.main_font.font_name else "", False),
            ("注音 / 假名", "注音 / 汉字", self.ruby_font, self.ruby_font.font_name if self.ruby_font.font_name != self.main_font.font_name else "", False),
            ("注音 / 英数", "注音 / 汉字", self.ruby_font, self.ruby_font.font_name if self.ruby_font.font_name != self.main_font.font_name else "", False),
        ]
        new_fonts = []
        for i, (sname, fallback, spec, fname, is_primary) in enumerate(tier_meta):
            base = deepcopy(existing_fonts[i]) if i < len(existing_fonts) and isinstance(existing_fonts[i], dict) else {}
            base["FontName"] = fname
            base["FontFaceName"] = spec.face_name if (is_primary or fname) else base.get("FontFaceName", "")
            base["CharSize"] = _make_size_obj(spec.size, 1080)
            base["XScale"] = spec.x_scale if is_primary else int(base.get("XScale", 0) or 0)
            base["EdgeSize"] = _make_size_obj(spec.edge1, 1080)
            base["UseEdge2"] = bool(spec.use_edge2)
            base["EdgeSize2"] = _make_size_obj(spec.edge2, 1080)
            base.setdefault("FallbackName", fallback)
            base.setdefault("SettingsName", sname)
            base.setdefault("Index", 0)
            base.setdefault("Synchronize", False)
            base.setdefault("SynchronizedTime", ZERO_TIME)
            base.setdefault("Guid", str(uuid4()))
            base["LastModified"] = _utc_now_iso()
            base.setdefault("CreateAppVer", APP_VER)
            base["ModifyAppVer"] = APP_VER
            new_fonts.append(base)
        out["FontInfos"] = new_fonts

        existing_brushes = list(out.get("BrushInfos") or [])
        while len(existing_brushes) < 8:
            existing_brushes.append({})
        for key, idx, _, sname in ALL_BRUSH_SLOTS:
            existing_brushes[idx] = self.brushes[key].apply_to_n3_brush(existing_brushes[idx], sname, index=0)
        out["BrushInfos"] = existing_brushes

        out["DecorKind"] = self.decor_kind
        out["DecorSize"] = _make_size_obj(self.decor_size, 1080)
        out["BlurLevel"] = self.blur_level
        out["SettingsName"] = self.name
        out.setdefault("Index", index)
        out.setdefault("Synchronize", False)
        out.setdefault("SynchronizedTime", ZERO_TIME)
        out.setdefault("Guid", str(uuid4()))
        out["LastModified"] = _utc_now_iso()
        out.setdefault("CreateAppVer", APP_VER)
        out["ModifyAppVer"] = APP_VER
        return out


@dataclass
class NicoLayoutSpec:
    mode: str = "dual_stagger"  # "dual_stagger" | "dual_center" | "single_bottom"
    vertical_align: int = 2  # 0=top, 1=center, 2=bottom
    horizontal_margin: int = 72
    vertical_margin: int = 44
    line_space: int = 56
    lyrics_interval: int = 0
    ruby_interval: int = 0
    lyrics_ruby_gap: int = 4
    lyrics_romaji_gap: int = 8
    preroll_sec: float = 1.5
    postroll_sec: float = 0.55
    fade_in_ms: int = 250
    fade_out_ms: int = 250
    auto_fit: bool = True

    def __post_init__(self) -> None:
        valid_modes = {k for k, _ in LAYOUT_MODES}
        if self.mode not in valid_modes:
            self.mode = "dual_stagger"
        self.vertical_align = max(0, min(2, int(self.vertical_align)))
        self.horizontal_margin = max(10, min(400, int(self.horizontal_margin)))
        self.vertical_margin = max(10, min(400, int(self.vertical_margin)))
        self.line_space = max(8, min(260, int(self.line_space)))
        self.lyrics_interval = max(-10, min(40, int(self.lyrics_interval)))
        self.ruby_interval = max(-6, min(24, int(self.ruby_interval)))
        self.lyrics_ruby_gap = max(-12, min(40, int(self.lyrics_ruby_gap)))
        self.lyrics_romaji_gap = max(-12, min(50, int(self.lyrics_romaji_gap)))
        self.preroll_sec = max(0.0, min(6.0, float(self.preroll_sec)))
        self.postroll_sec = max(0.0, min(4.0, float(self.postroll_sec)))
        self.fade_in_ms = max(0, min(1200, int(self.fade_in_ms)))
        self.fade_out_ms = max(0, min(1200, int(self.fade_out_ms)))
        self.auto_fit = bool(self.auto_fit)

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "vertical_align": self.vertical_align,
            "horizontal_margin": self.horizontal_margin,
            "vertical_margin": self.vertical_margin,
            "line_space": self.line_space,
            "lyrics_interval": self.lyrics_interval,
            "ruby_interval": self.ruby_interval,
            "lyrics_ruby_gap": self.lyrics_ruby_gap,
            "lyrics_romaji_gap": self.lyrics_romaji_gap,
            "preroll_sec": round(self.preroll_sec, 3),
            "postroll_sec": round(self.postroll_sec, 3),
            "fade_in_ms": self.fade_in_ms,
            "fade_out_ms": self.fade_out_ms,
            "auto_fit": self.auto_fit,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "NicoLayoutSpec":
        if not isinstance(data, dict):
            return cls()
        return cls(
            mode=str(data.get("mode", "dual_stagger")),
            vertical_align=int(data.get("vertical_align", 2)),
            horizontal_margin=int(data.get("horizontal_margin", 72)),
            vertical_margin=int(data.get("vertical_margin", 44)),
            line_space=int(data.get("line_space", 56)),
            lyrics_interval=int(data.get("lyrics_interval", 0)),
            ruby_interval=int(data.get("ruby_interval", 0)),
            lyrics_ruby_gap=int(data.get("lyrics_ruby_gap", 4)),
            lyrics_romaji_gap=int(data.get("lyrics_romaji_gap", 8)),
            preroll_sec=float(data.get("preroll_sec", 1.5)),
            postroll_sec=float(data.get("postroll_sec", 0.55)),
            fade_in_ms=int(data.get("fade_in_ms", 250)),
            fade_out_ms=int(data.get("fade_out_ms", 250)),
            auto_fit=bool(data.get("auto_fit", True)),
        )

    @classmethod
    def from_n3_layout(cls, n3_lay: dict | None) -> "NicoLayoutSpec":
        if not isinstance(n3_lay, dict):
            return cls()
        h_aligns = n3_lay.get("HorizontalAlignments") or []
        if len(h_aligns) >= 2:
            a0 = h_aligns[0].get("HorizontalLayoutAlignment", 1) if isinstance(h_aligns[0], dict) else 1
            a1 = h_aligns[1].get("HorizontalLayoutAlignment", 1) if isinstance(h_aligns[1], dict) else 1
            mode = "dual_stagger" if (a0 == 0 and a1 == 2) else "dual_center"
        elif len(h_aligns) == 1:
            mode = "single_bottom"
        else:
            mode = "dual_stagger"
        return cls(
            mode=mode,
            vertical_align=int(n3_lay.get("SelectedVerticalAlignmentIndex", 2)),
            horizontal_margin=_read_size_px(n3_lay.get("HorizontalMargin"), 72),
            vertical_margin=_read_size_px(n3_lay.get("VerticalMargin"), 44),
            line_space=_read_size_px(n3_lay.get("LineSpace"), 56),
            lyrics_interval=_read_size_px(n3_lay.get("LyricsInterval"), 0),
            ruby_interval=_read_size_px(n3_lay.get("RubyInterval"), 0),
            lyrics_ruby_gap=_read_size_px(n3_lay.get("LyricsAndRubyInterval"), 4),
        )

    def apply_to_n3_layout(self, n3_lay: dict | None, index: int = 0) -> dict:
        out = deepcopy(n3_lay) if isinstance(n3_lay, dict) else {}
        out["SelectedVerticalAlignmentIndex"] = self.vertical_align
        out["LineSpace"] = _make_size_obj(self.line_space, 1080)
        out["SmartHorizon"] = 2 if self.mode == "dual_stagger" else 0
        out["VerticalMargin"] = _make_size_obj(self.vertical_margin, 1080)
        out["HorizontalMargin"] = _make_size_obj(self.horizontal_margin, 1080)
        if self.mode == "dual_stagger":
            aligns = [0, 2]
            sname = "底部 2 行（错落）"
        elif self.mode == "dual_center":
            aligns = [1, 1]
            sname = "底部 2 行（居中）"
        else:
            aligns = [1]
            sname = "底部 1 行"
        out["HorizontalAlignments"] = [
            {
                "HorizontalLayoutAlignment": a,
                "Guid": str(uuid4()),
                "LastModified": ZERO_TIME,
                "CreateAppVer": APP_VER,
                "ModifyAppVer": "",
            }
            for a in aligns
        ]
        out["LyricsInterval"] = _make_size_obj(max(0, self.lyrics_interval), 1080)
        out.setdefault("AllowBiting", False)
        out["RubyInterval"] = _make_size_obj(max(0, self.ruby_interval), 1080)
        out.setdefault("RubyAlignment", 0)
        out["LyricsAndRubyInterval"] = _make_size_obj(max(0, self.lyrics_ruby_gap), 1080)
        out.setdefault("SettingsName", sname)
        out.setdefault("Index", index)
        out.setdefault("Synchronize", False)
        out.setdefault("SynchronizedTime", ZERO_TIME)
        out.setdefault("Guid", str(uuid4()))
        out["LastModified"] = _utc_now_iso()
        out.setdefault("CreateAppVer", APP_VER)
        out["ModifyAppVer"] = APP_VER
        return out


def builtin_presets() -> list[NicoStylePreset]:
    """Return curated high-aesthetic NicoKara-grade gradient + dual-outline presets."""
    return [
        NicoStylePreset(
            name="晴空蓝紫",
            main_font=FontTierSpec("Meiryo UI", "Bold", 76, edge1=5, use_edge2=True, edge2=3),
            ruby_font=FontTierSpec("Meiryo UI", "Bold", 34, edge1=3, use_edge2=True, edge2=2),
            brushes=_default_brushes(),
            decor_kind=2,
            decor_size=7,
        ),
        NicoStylePreset(
            name="冰蓝澄空",
            main_font=FontTierSpec("Meiryo UI", "Bold", 78, edge1=5, use_edge2=True, edge2=3),
            ruby_font=FontTierSpec("Meiryo UI", "Bold", 34, edge1=3, use_edge2=True, edge2=2),
            brushes={
                "before_fill": BrushSpec(
                    "gradient", "#FFFFFF",
                    [GradientStop(0.0, "#FFFFFF"), GradientStop(0.65, "#F2FBFF"), GradientStop(1.0, "#CBEFFF")],
                ),
                "before_edge1": BrushSpec("solid", "#102445"),
                "before_edge2": BrushSpec("solid", "#D6F4FF"),
                "before_decor": BrushSpec("solid", "#000000"),
                "after_fill": BrushSpec(
                    "gradient", "#3BB8FF",
                    [GradientStop(0.0, "#8EE8FF"), GradientStop(0.5, "#36B7FF"), GradientStop(1.0, "#1D6EF5")],
                ),
                "after_edge1": BrushSpec("solid", "#FFFFFF"),
                "after_edge2": BrushSpec("solid", "#0D2B6B"),
                "after_decor": BrushSpec("solid", "#000000"),
            },
            decor_kind=2,
            decor_size=6,
        ),
        NicoStylePreset(
            name="樱花流光",
            main_font=FontTierSpec("Meiryo UI", "Bold", 76, edge1=5, use_edge2=True, edge2=3),
            ruby_font=FontTierSpec("Meiryo UI", "Bold", 34, edge1=3, use_edge2=True, edge2=2),
            brushes={
                "before_fill": BrushSpec(
                    "gradient", "#FFF8FA",
                    [GradientStop(0.0, "#FFFFFF"), GradientStop(0.55, "#FFF2F6"), GradientStop(1.0, "#FFD4E5")],
                ),
                "before_edge1": BrushSpec(
                    "gradient", "#4A1533",
                    [GradientStop(0.0, "#661F47"), GradientStop(1.0, "#2E0C20")],
                ),
                "before_edge2": BrushSpec("solid", "#FFE6F0"),
                "before_decor": BrushSpec("solid", "#1A0510"),
                "after_fill": BrushSpec(
                    "gradient", "#FF6FA8",
                    [GradientStop(0.0, "#FFB8D5"), GradientStop(0.5, "#FF6BA6"), GradientStop(1.0, "#FF9A62")],
                ),
                "after_edge1": BrushSpec("solid", "#FFFFFF"),
                "after_edge2": BrushSpec("solid", "#9E2558"),
                "after_decor": BrushSpec("solid", "#1A0510"),
            },
            decor_kind=2,
            decor_size=7,
        ),
        NicoStylePreset(
            name="星夜流金",
            main_font=FontTierSpec("Meiryo UI", "Bold", 76, edge1=5, use_edge2=True, edge2=3),
            ruby_font=FontTierSpec("Meiryo UI", "Bold", 34, edge1=3, use_edge2=True, edge2=2),
            brushes={
                "before_fill": BrushSpec(
                    "gradient", "#FFFDF2",
                    [GradientStop(0.0, "#FFFFFF"), GradientStop(0.5, "#FFF8DC"), GradientStop(1.0, "#FFE4A3")],
                ),
                "before_edge1": BrushSpec("solid", "#2B1B09"),
                "before_edge2": BrushSpec("solid", "#FFEEC2"),
                "before_decor": BrushSpec("solid", "#000000"),
                "after_fill": BrushSpec(
                    "gradient", "#FFB830",
                    [GradientStop(0.0, "#FFF299"), GradientStop(0.45, "#FFC43D"), GradientStop(1.0, "#F07A18")],
                ),
                "after_edge1": BrushSpec("solid", "#FFFFFF"),
                "after_edge2": BrushSpec("solid", "#6E3506"),
                "after_decor": BrushSpec("solid", "#000000"),
            },
            decor_kind=2,
            decor_size=7,
        ),
        NicoStylePreset(
            name="翠羽清新",
            main_font=FontTierSpec("Meiryo UI", "Bold", 76, edge1=5, use_edge2=True, edge2=3),
            ruby_font=FontTierSpec("Meiryo UI", "Bold", 34, edge1=3, use_edge2=True, edge2=2),
            brushes={
                "before_fill": BrushSpec(
                    "gradient", "#FFFFFF",
                    [GradientStop(0.0, "#FFFFFF"), GradientStop(0.55, "#F0FFF9"), GradientStop(1.0, "#BDF7E2")],
                ),
                "before_edge1": BrushSpec("solid", "#0E3B2E"),
                "before_edge2": BrushSpec("solid", "#D6FFF0"),
                "before_decor": BrushSpec("solid", "#000000"),
                "after_fill": BrushSpec(
                    "gradient", "#2DD49F",
                    [GradientStop(0.0, "#9EFFD6"), GradientStop(0.5, "#2FD49D"), GradientStop(1.0, "#0F98B8")],
                ),
                "after_edge1": BrushSpec("solid", "#FFFFFF"),
                "after_edge2": BrushSpec("solid", "#0D5446"),
                "after_decor": BrushSpec("solid", "#000000"),
            },
            decor_kind=2,
            decor_size=7,
        ),
    ]


@dataclass
class NicoKaraConfig:
    presets: list[NicoStylePreset] = field(default_factory=builtin_presets)
    active_preset_index: int = 0
    layout: NicoLayoutSpec = field(default_factory=NicoLayoutSpec)
    reading: str = "kana"  # "none" | "kana" | "romaji" | "both"
    auto_cue_dots: bool = True
    cue_gap_sec: float = 4.0
    cue_dot_count: int = 3
    cue_dot_char: str = "●"
    cue_font_file: str = ""
    source_n3proj: str = ""
    width: int = 1920
    height: int = 1080
    fps: float = 60.0

    def __post_init__(self) -> None:
        if not self.presets:
            self.presets = builtin_presets()
        self.active_preset_index = max(0, min(len(self.presets) - 1, int(self.active_preset_index)))
        if self.reading not in karaoke.READINGS:
            self.reading = "kana"
        self.auto_cue_dots = bool(self.auto_cue_dots)
        self.cue_gap_sec = max(1.0, min(30.0, float(self.cue_gap_sec)))
        self.cue_dot_count = max(1, min(6, int(self.cue_dot_count)))
        self.cue_dot_char = (self.cue_dot_char or "●")[0]
        self.cue_font_file = str(self.cue_font_file or "")
        self.source_n3proj = str(self.source_n3proj or "")
        self.width = max(320, min(7680, int(self.width)))
        self.height = max(180, min(4320, int(self.height)))
        self.fps = max(12.0, min(120.0, float(self.fps)))

    @property
    def active_preset(self) -> NicoStylePreset:
        idx = max(0, min(len(self.presets) - 1, self.active_preset_index))
        return self.presets[idx]

    def fingerprint(self) -> str:
        payload = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> dict:
        return {
            "version": 1,
            "presets": [p.to_dict() for p in self.presets],
            "active_preset_index": self.active_preset_index,
            "layout": self.layout.to_dict(),
            "reading": self.reading,
            "auto_cue_dots": self.auto_cue_dots,
            "cue_gap_sec": round(self.cue_gap_sec, 3),
            "cue_dot_count": self.cue_dot_count,
            "cue_dot_char": self.cue_dot_char,
            "cue_font_file": self.cue_font_file,
            "source_n3proj": self.source_n3proj,
            "width": self.width,
            "height": self.height,
            "fps": round(self.fps, 3),
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "NicoKaraConfig":
        if not isinstance(data, dict):
            return cls()
        raw_presets = data.get("presets")
        presets = (
            [NicoStylePreset.from_dict(p) for p in raw_presets if isinstance(p, dict)]
            if isinstance(raw_presets, list) and raw_presets
            else builtin_presets()
        )
        return cls(
            presets=presets,
            active_preset_index=int(data.get("active_preset_index", 0)),
            layout=NicoLayoutSpec.from_dict(data.get("layout")),
            reading=str(data.get("reading", "kana")),
            auto_cue_dots=bool(data.get("auto_cue_dots", True)),
            cue_gap_sec=float(data.get("cue_gap_sec", 4.0)),
            cue_dot_count=int(data.get("cue_dot_count", 3)),
            cue_dot_char=str(data.get("cue_dot_char", "●")),
            cue_font_file=str(data.get("cue_font_file", "")),
            source_n3proj=str(data.get("source_n3proj", "")),
            width=int(data.get("width", 1920)),
            height=int(data.get("height", 1080)),
            fps=float(data.get("fps", 60.0)),
        )


def default_config() -> NicoKaraConfig:
    return NicoKaraConfig()


def config_to_karaoke_style(config: NicoKaraConfig) -> karaoke.Style:
    """Convert active NicoKaraConfig preset to a compatible karaoke.Style for ASS/AE export."""
    p = config.active_preset
    size = max(24, min(128, int(p.main_font.size)))
    outline = max(0, min(12, int(p.main_font.edge1)))
    return karaoke.Style(
        font=p.main_font.font_name,
        size=size,
        outline=outline,
        before=p.brush("before_fill").representative_color(),
        after=p.brush("after_fill").representative_color(),
        edge=p.brush("before_edge1").representative_color(),
        fit=config.layout.auto_fit,
        reading=config.reading,
    )


def apply_karaoke_style(config: NicoKaraConfig, style: karaoke.Style) -> NicoKaraConfig:
    """Sync simple ASS style edits into the active preset without discarding gradient stops."""
    p = config.active_preset
    p.main_font.font_name = style.font
    p.main_font.size = style.size
    p.main_font.edge1 = style.outline
    config.layout.auto_fit = bool(style.fit)
    config.reading = style.reading
    if p.brush("before_fill").mode == "solid":
        p.brush("before_fill").solid_color = normalize_hex(style.before)
    if p.brush("after_fill").mode == "solid":
        p.brush("after_fill").solid_color = normalize_hex(style.after)
    if p.brush("before_edge1").mode == "solid":
        p.brush("before_edge1").solid_color = normalize_hex(style.edge)
    return config


def load_n3proj(path: str | Path) -> NicoKaraConfig:
    """Import a NicoKara Maker 3 .n3proj file into a NicoKaraConfig."""
    src = Path(path).resolve(strict=True)
    with ZipFile(src, "r") as archive:
        if "0" not in archive.namelist():
            raise ValueError("该 .n3proj 压缩包中缺少主配置项 '0'。")
        project = json.loads(archive.read("0").decode("utf-8-sig"))
    if not isinstance(project, dict):
        raise ValueError("无效的 .n3proj 项目结构。")

    raw_fonts = project.get("LyricsFonts") or []
    if not isinstance(raw_fonts, list) or not raw_fonts:
        raise ValueError("项目中未找到任何字体与画刷预设 (LyricsFonts)。")

    presets = [
        NicoStylePreset.from_n3_preset(item, f"预设 {i + 1}")
        for i, item in enumerate(raw_fonts)
        if isinstance(item, dict)
    ]

    # Pick the preset actually used by lyrics lines, or first gradient preset, or 0.
    active_font_idx = 0
    active_layout_idx = 0
    try:
        active_font_idx, active_layout_idx = n3_layout.primary(project)
    except Exception:
        active_font_idx = next(
            (
                i
                for i, p in enumerate(presets)
                if any(p.brush(k).mode == "gradient" for k, _, _, _ in BRUSH_SLOTS)
            ),
            0,
        )
        active_layout_idx = 0

    raw_layouts = project.get("LyricsLayouts") or []
    chosen_layout = (
        raw_layouts[active_layout_idx]
        if isinstance(raw_layouts, list) and 0 <= active_layout_idx < len(raw_layouts)
        else (raw_layouts[0] if raw_layouts else None)
    )
    layout_spec = NicoLayoutSpec.from_n3_layout(chosen_layout)

    # Read fade timing from first lyric line if available
    for sli in project.get("SourceLyricsInfos") or []:
        if not isinstance(sli, dict):
            continue
        for li in sli.get("LineInfos") or []:
            if isinstance(li, dict) and li.get("Kind") == 1:
                sas = li.get("SubtitleActionSettings") or {}
                if isinstance(sas, dict):
                    if isinstance(sas.get("FadeInTime"), (int, float)):
                        layout_spec.fade_in_ms = max(0, min(1200, int(sas["FadeInTime"])))
                    if isinstance(sas.get("FadeOutTime"), (int, float)):
                        layout_spec.fade_out_ms = max(0, min(1200, int(sas["FadeOutTime"])))
                break

    src_info = project.get("SourceInfo") or {}
    width = int(src_info.get("BackgroundWidth") or 1920)
    height = int(src_info.get("BackgroundHeight") or 1080)
    fps = float(src_info.get("Fps") or 60.0)

    # Detect whether @Ruby tags or ruby chars exist so reading mode defaults accurately
    has_ruby = False
    for sli in project.get("SourceLyricsInfos") or []:
        if not isinstance(sli, dict):
            continue
        if "@Ruby" in str(sli.get("AtTagsForSave") or ""):
            has_ruby = True
            break
        for li in sli.get("LineInfos") or []:
            if isinstance(li, dict) and any(
                isinstance(ci, dict) and ci.get("IsRuby")
                for ci in (li.get("LyricsCharInfos") or [])
            ):
                has_ruby = True
                break
        if has_ruby:
            break

    return NicoKaraConfig(
        presets=presets,
        active_preset_index=max(0, min(len(presets) - 1, active_font_idx)),
        layout=layout_spec,
        reading="kana" if has_ruby else "none",
        source_n3proj=str(src),
        width=width,
        height=height,
        fps=fps,
    )


def _relpath_safe(target: Path, base_dir: Path) -> str:
    try:
        return os.path.relpath(target, base_dir)
    except ValueError:
        return str(target)


def _resolve_role_font_presets(
    config: NicoKaraConfig,
    lyrics_fonts: list[dict],
    singer_roles: dict | None,
    lines: list[karaoke.Line],
) -> tuple[list[dict], dict[int, int], int | None, list[str]]:
    """Append NicoKara FontPreset entries for singer_roles and return per-line FontIndex map."""
    if not isinstance(singer_roles, dict):
        return lyrics_fonts, {}, None, []
    roles = singer_roles.get("roles")
    assignments = singer_roles.get("assignments")
    if not isinstance(roles, list):
        roles = []
    if not isinstance(assignments, dict):
        assignments = {}

    out_fonts = list(lyrics_fonts)
    role_index: dict[str, int] = {}
    role_meta: dict[str, dict] = {}
    for role in roles:
        if isinstance(role, dict) and role.get("id"):
            role_meta[str(role["id"])] = role

    line_nums = {ln.number for ln in lines}
    role_by_line: dict[int, int] = {}
    notes: list[str] = []

    def _add_role_preset(name: str, before_hex: str, after_hex: str) -> int:
        p = deepcopy(config.active_preset)
        p.name = name
        p.brushes["before_fill"] = BrushSpec(mode="solid", solid_color=normalize_hex(before_hex, "#FFFFFF"))
        p.brushes["after_fill"] = BrushSpec(mode="solid", solid_color=normalize_hex(after_hex, "#FF3366"))
        idx = len(out_fonts)
        out_fonts.append(p.apply_to_n3_preset(None, index=idx))
        return idx

    for rid, rmeta in role_meta.items():
        b_col = str(rmeta.get("before") or "")
        a_col = str(rmeta.get("after") or "")
        if b_col and a_col:
            rname = f"声部 · {rmeta.get('name') or rid}"
            role_index[rid] = _add_role_preset(rname, b_col, a_col)

    for raw_ln, raw_rid in assignments.items():
        try:
            ln_no = int(raw_ln)
        except (TypeError, ValueError):
            continue
        rid = str(raw_rid or "")
        if ln_no in line_nums and rid in role_index:
            role_by_line[ln_no] = role_index[rid]

    harmony_idx: int | None = None
    ih = singer_roles.get("inline_harmony")
    if isinstance(ih, dict) and ih.get("enabled") and ih.get("before") and ih.get("after"):
        harmony_idx = _add_role_preset("声部 · 行内和声", str(ih["before"]), str(ih["after"]))

    if role_index or harmony_idx is not None:
        notes.append(f"已同步导出 {len(role_index) + (1 if harmony_idx is not None else 0)} 组声部配色画刷预设")
    return out_fonts, role_by_line, harmony_idx, notes


def _build_line_infos(
    lrc_text: str,
    config: NicoKaraConfig,
    font_index: int,
    layout_index: int,
    exemplar: dict | None = None,
    separator: dict | None = None,
    role_font_by_line: dict[int, int] | None = None,
    harmony_font_index: int | None = None,
) -> tuple[list[dict], str, list[str]]:
    lines, notes = karaoke.parse_lrc(lrc_text)
    if any("跳过" in n for n in notes):
        raise ValueError("有歌词行缺少起始时间，请先修正时间轴后再导出 .n3proj。")

    import main_kana
    at_tags = main_kana.nico_tags(lrc_text, notes)
    import hentaigana_font
    if any(hentaigana_font.contains(line.text) for line in lines):
        # NicoKara Maker's LyricsCharInfo Char field represents UTF-16
        # character data, not a guaranteed supplementary Unicode glyph.
        raise ValueError("外部 NicoKara .n3proj 尚未验证变体假名；请使用内置 Nico 渲染或导出 ASS。")

    page_size = 1 if config.layout.mode == "single_bottom" else 2
    preroll_cs = round(config.layout.preroll_sec * 100)
    postroll_cs = round(config.layout.postroll_sec * 100)

    def _window(i: int, line: karaoke.Line) -> tuple[int, int]:
        prev_end = lines[i - page_size].end if i >= page_size else 0
        begin = max(0, line.start - preroll_cs, prev_end)
        if begin > line.start:
            begin = line.start
        nxt_start = lines[i + page_size].start if i + page_size < len(lines) else line.end + postroll_cs
        end = min(line.end + postroll_cs, max(line.end, nxt_start))
        return begin, end

    rows: list[dict] = []
    for i, line in enumerate(lines):
        if i > 0 and i % page_size == 0:
            br = deepcopy(separator) if isinstance(separator, dict) else {}
            br.update(
                Kind=2,
                LyricsCharInfos=[],
                ShowBeginTime=-1,
                ShowEndTime=-1,
                LayoutIndex=-1,
                Raw="",
                Guid=str(uuid4()),
                LastModified=ZERO_TIME,
                CreateAppVer=APP_VER,
                ModifyAppVer="",
            )
            rows.append(br)

        begin, end = _window(i, line)
        line_font_idx = (role_font_by_line or {}).get(line.number, font_index)
        harmony_positions: set[int] = set()
        if harmony_font_index is not None:
            for s0, s1 in karaoke.bracket_harmony_spans(line.text):
                harmony_positions.update(range(s0, s1))
        chars: list[dict] = []
        raw_parts: list[str] = []
        char_pos = 0
        for a, b, word in line.runs:
            raw_parts.append(format_tick(a) + word)
            for j, ch in enumerate(word):
                ch_font = harmony_font_index if (harmony_font_index is not None and char_pos in harmony_positions) else line_font_idx
                chars.append(
                    {
                        "Kind": 0,
                        "Char": ch,
                        "BeginTime": a * 10 if j == 0 else -1,
                        "EndTime": b * 10 if j + 1 == len(word) else -1,
                        "FontIndex": ch_font,
                        "IsRuby": False,
                    }
                )
                char_pos += 1
        row = deepcopy(exemplar) if isinstance(exemplar, dict) else {}
        row.update(
            Kind=1,
            LyricsCharInfos=chars,
            ShowBeginTime=begin * 10,
            ShowEndTime=end * 10,
            SubtitleActionId="SHINTA.LineFadeInFadeOut",
            SubtitleActionSettings={
                "$type": "SubtitleActionSettingsModel",
                "FadeInTime": config.layout.fade_in_ms,
                "FadeOutTime": config.layout.fade_out_ms,
                "CreateAppVer": APP_VER,
                "ModifyAppVer": "",
            },
            LayoutIndex=layout_index,
            Raw="".join(raw_parts) + format_tick(line.end),
            Guid=str(uuid4()),
            LastModified=ZERO_TIME,
            CreateAppVer=APP_VER,
            ModifyAppVer="",
        )
        rows.append(row)

    return rows, at_tags, notes


def _build_fresh_project(
    config: NicoKaraConfig,
    lrc_path: Path | None,
    lrc_text: str,
    out_path: Path,
    video_path: str,
    audio_path: str,
    singer_roles: dict | None = None,
) -> tuple[dict, list[str]]:
    now = _utc_now_iso()
    out_dir = out_path.parent

    lyrics_fonts = [
        preset.apply_to_n3_preset(None, index=i)
        for i, preset in enumerate(config.presets)
    ]
    font_index = config.active_preset_index
    lyrics_layouts = [config.layout.apply_to_n3_layout(None, index=0)]

    parsed_lines, _ = karaoke.parse_lrc(lrc_text)
    lyrics_fonts, role_font_by_line, harmony_idx, role_notes = _resolve_role_font_presets(
        config, lyrics_fonts, singer_roles, parsed_lines
    )

    line_infos, at_tags, notes = _build_line_infos(
        lrc_text,
        config,
        font_index=font_index,
        layout_index=0,
        role_font_by_line=role_font_by_line,
        harmony_font_index=harmony_idx,
    )
    notes.extend(role_notes)

    movie_p = Path(video_path).resolve() if video_path and Path(video_path).is_file() else None
    audio_p = Path(audio_path).resolve() if audio_path and Path(audio_path).is_file() else None

    sound_tracks = []
    if audio_p is not None:
        sound_tracks.append(
            {
                "Path": str(audio_p),
                "RelativePath": _relpath_safe(audio_p, out_dir),
                "AudioStreamIndex": 0,
                "Name": None,
                "Guid": str(uuid4()),
                "LastModified": ZERO_TIME,
                "CreateAppVer": APP_VER,
                "ModifyAppVer": "",
            }
        )
    else:
        sound_tracks.append(
            {
                "Path": "",
                "RelativePath": "",
                "AudioStreamIndex": 0,
                "Name": None,
                "Guid": str(uuid4()),
                "LastModified": ZERO_TIME,
                "CreateAppVer": APP_VER,
                "ModifyAppVer": "",
            }
        )

    source_info = {
        "SourceKind": 0 if movie_p is not None else 2,
        "MoviePath": str(movie_p) if movie_p is not None else None,
        "MovieRelativePath": _relpath_safe(movie_p, out_dir) if movie_p is not None else None,
        "MoviePlusSound": False,
        "BackgroundColor": _make_solid_color_obj("#000000"),
        "BackgroundWidth": config.width,
        "BackgroundHeight": config.height,
        "ImagePath": None,
        "ImageRelativePath": None,
        "Fps": int(round(config.fps)),
        "SoundTrackList": sound_tracks,
        "SoundPath": None,
        "Guid": str(uuid4()),
        "LastModified": now,
        "CreateAppVer": APP_VER,
        "ModifyAppVer": APP_VER,
    }

    lrc_mtime = (
        datetime.fromtimestamp(lrc_path.stat().st_mtime).astimezone().isoformat()
        if lrc_path and lrc_path.is_file()
        else now
    )
    source_lyrics = {
        "SourceLyricsPath": str(lrc_path) if lrc_path else "",
        "SourceLyricsRelativePath": _relpath_safe(lrc_path, out_dir) if lrc_path else "",
        "SourceLyricsLastModified": lrc_mtime,
        "AtTagsForSave": at_tags,
        "LineInfos": line_infos,
        "SettingsName": "主歌词",
        "Index": 0,
        "Synchronize": False,
        "SynchronizedTime": ZERO_TIME,
        "Guid": str(uuid4()),
        "LastModified": now,
        "CreateAppVer": APP_VER,
        "ModifyAppVer": APP_VER,
    }

    dest_mp4 = out_path.with_suffix(".mp4")
    project = {
        "SourceInfo": source_info,
        "SourceLyricsInfos": [source_lyrics],
        "TitleInfos": [],
        "LyricsFonts": lyrics_fonts,
        "LyricsLayouts": lyrics_layouts,
        "DestPath": str(dest_mp4),
        "DestFormat": 1,
        "Mp4SettingsIndex": 0,
        "DoubleFrame": config.fps >= 59.0,
        "SettingsName": out_path.stem,
        "Index": 0,
        "Synchronize": False,
        "SynchronizedTime": ZERO_TIME,
        "Guid": str(uuid4()),
        "LastModified": now,
        "CreateAppVer": APP_VER,
        "ModifyAppVer": APP_VER,
    }
    return project, notes


def save_n3proj(
    config: NicoKaraConfig,
    lrc_path: str | Path,
    output_path: str | Path,
    *,
    template_path: str | Path | None = None,
    video_path: str | Path = "",
    audio_path: str | Path = "",
    singer_roles: dict | None = None,
    overwrite: bool = False,
) -> tuple[Path, list[str]]:
    """Export a full NicoKara Maker 3 compatible .n3proj archive.

    - If ``template_path`` is supplied, clones the template archive without mutating it,
      preserves untouched ZIP members and extra project fields, and writes updated fonts,
      6-brush gradients, layout, media paths, and timed lyrics into the new copy.
    - If ``template_path`` is omitted, builds a complete standalone Ver 13.90 .n3proj
      from scratch.
    """
    out = Path(output_path).resolve()
    if out.suffix.lower() != ".n3proj":
        raise ValueError("导出文件必须以 .n3proj 结尾。")
    if out.exists() and not overwrite:
        raise FileExistsError(f"目标 .n3proj 已存在，请更换文件名：{out}")

    lrc_p = Path(lrc_path).resolve(strict=True)
    lrc_text = lyrics.read_text(lrc_p)[0]

    vid_str = str(Path(video_path).resolve()) if video_path and Path(video_path).is_file() else ""
    aud_str = str(Path(audio_path).resolve()) if audio_path and Path(audio_path).is_file() else ""

    extra_members: list[tuple[str, bytes]] = []
    zip_comment = b""
    use_bom = True

    tpl = Path(template_path).resolve() if template_path and Path(template_path).is_file() else None
    if tpl is not None:
        if tpl == out:
            raise ValueError("不能覆盖原模板 .n3proj，请另存为新文件名。")
        with ZipFile(tpl, "r") as zin:
            raw_zero = zin.read("0")
            use_bom = raw_zero.startswith(b"\xef\xbb\xbf")
            project = json.loads(raw_zero.decode("utf-8-sig"))
            zip_comment = zin.comment
            for member in zin.infolist():
                if member.filename != "0":
                    extra_members.append((member.filename, zin.read(member)))

        # Update LyricsFonts preserving template length where possible
        tpl_fonts = list(project.get("LyricsFonts") or [])
        font_index = config.active_preset_index
        if len(config.presets) >= len(tpl_fonts):
            project["LyricsFonts"] = [
                preset.apply_to_n3_preset(tpl_fonts[i] if i < len(tpl_fonts) else None, index=i)
                for i, preset in enumerate(config.presets)
            ]
        else:
            # Merge active preset into template's primary slot
            try:
                primary_font_idx, _ = n3_layout.primary(project)
            except Exception:
                primary_font_idx = 0
            font_index = max(0, min(len(tpl_fonts) - 1, primary_font_idx))
            tpl_fonts[font_index] = config.active_preset.apply_to_n3_preset(tpl_fonts[font_index], index=font_index)
            project["LyricsFonts"] = tpl_fonts

        tpl_layouts = list(project.get("LyricsLayouts") or [{}])
        try:
            _, layout_index = n3_layout.primary(project)
        except Exception:
            layout_index = 0
        layout_index = max(0, min(len(tpl_layouts) - 1, layout_index))
        tpl_layouts[layout_index] = config.layout.apply_to_n3_layout(tpl_layouts[layout_index], index=layout_index)
        project["LyricsLayouts"] = tpl_layouts

        parsed_lines, _ = karaoke.parse_lrc(lrc_text)
        project["LyricsFonts"], role_font_by_line, harmony_idx, role_notes = _resolve_role_font_presets(
            config, project["LyricsFonts"], singer_roles, parsed_lines
        )

        sli_list = project.get("SourceLyricsInfos") or [{}]
        main = sli_list[0]
        old_rows = main.get("LineInfos") or []
        exemplar = next((r for r in old_rows if isinstance(r, dict) and r.get("Kind") == 1), None)
        separator = next((r for r in old_rows if isinstance(r, dict) and r.get("Kind") == 2), None)
        line_infos, at_tags, notes = _build_line_infos(
            lrc_text,
            config,
            font_index=font_index,
            layout_index=layout_index,
            exemplar=exemplar,
            separator=separator,
            role_font_by_line=role_font_by_line,
            harmony_font_index=harmony_idx,
        )
        notes.extend(role_notes)
        main["LineInfos"] = line_infos
        main["SourceLyricsPath"] = str(lrc_p)
        main["SourceLyricsRelativePath"] = _relpath_safe(lrc_p, out.parent)
        main["SourceLyricsLastModified"] = datetime.fromtimestamp(lrc_p.stat().st_mtime).astimezone().isoformat()
        main["AtTagsForSave"] = at_tags
        project["SourceLyricsInfos"] = sli_list

        src_info = project.setdefault("SourceInfo", {})
        src_info["BackgroundWidth"] = config.width
        src_info["BackgroundHeight"] = config.height
        src_info["Fps"] = int(round(config.fps))
        if vid_str:
            src_info["SourceKind"] = 0
            src_info["MoviePath"] = vid_str
            src_info["MovieRelativePath"] = _relpath_safe(Path(vid_str), out.parent)
            src_info["MoviePlusSound"] = False
        if aud_str:
            tracks = src_info.get("SoundTrackList") or [{}]
            t0 = dict(tracks[0]) if isinstance(tracks[0], dict) else {}
            t0.update(
                Path=aud_str,
                RelativePath=_relpath_safe(Path(aud_str), out.parent),
                AudioStreamIndex=0,
                Name=None,
                Guid=str(uuid4()),
            )
            src_info["SoundTrackList"] = [t0]

        project["DestPath"] = str(out.with_suffix(".mp4"))
        project["Guid"] = str(uuid4())
        project["LastModified"] = _utc_now_iso()
        project["ModifyAppVer"] = APP_VER
    else:
        project, notes = _build_fresh_project(
            config, lrc_p, lrc_text, out, vid_str, aud_str, singer_roles=singer_roles
        )

    encoding = "utf-8-sig" if use_bom else "utf-8"
    encoded = json.dumps(project, ensure_ascii=True, separators=(",", ":")).encode(encoding)

    out.parent.mkdir(parents=True, exist_ok=True)
    mode = "wb" if overwrite else "xb"
    with out.open(mode) as fh:
        try:
            with ZipFile(fh, "w", compression=ZIP_DEFLATED) as zout:
                zout.comment = zip_comment
                zout.writestr("0", encoded)
                for member_name, member_bytes in extra_members:
                    zout.writestr(member_name, member_bytes)
        except BaseException:
            out.unlink(missing_ok=True)
            raise

    if config.layout.lyrics_interval < 0:
        notes.append("N3 导出时正文字距已按 0 px 写入，工作站仍保留负字距。")
    return out, notes
