"""Estimate horizontal lyric extent from NicoKara Maker 3 project settings."""

from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from itertools import groupby
import json
import math
import os
from pathlib import Path
import unicodedata
from zipfile import ZipFile

from PIL import ImageFont

import hentaigana_font


def load_project(path):
    """Read a .n3proj archive without opening it for writing."""
    with ZipFile(path) as archive:
        try:
            project = json.loads(archive.read("0"))
        except KeyError as error:
            raise ValueError("The project archive has no settings member '0'.") from error
    if not isinstance(project, dict):
        raise ValueError("The project settings must be a JSON object.")
    return project


def primary(project):
    rows=[line for entry in project['SourceLyricsInfos'] for line in entry.get('LineInfos',[])]
    fonts=Counter(c.get('FontIndex',0) for row in rows for c in row.get('LyricsCharInfos',[]) if not c.get('IsRuby'))
    layouts=Counter(row.get('LayoutIndex',0) for row in rows)
    def pick(counts,settings):
        return next((i for i,_ in counts.most_common() if isinstance(i,int) and 0<=i<len(settings)),0)
    return pick(fonts,project['LyricsFonts']),pick(layouts,project['LyricsLayouts'])


def _pixels(setting, height, default):
    if not isinstance(setting, dict):
        return default
    if setting.get("Reference") == 0 and not setting.get("Size"):
        return default
    ratio = setting.get("Ratio")
    if ratio is not None:
        return float(ratio) * height
    reference = setting.get("Reference")
    if reference:
        return float(setting.get("Size", 0)) * height / reference
    return default


def _font_key(value):
    return "".join(value.casefold().split())


_WINDOWS_FONTS = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"


@lru_cache(maxsize=256)
def _load_face(filename, index, size):
    try:
        return ImageFont.truetype(str(filename), size, index=index)
    except OSError:
        return None


@lru_cache(maxsize=128)
def _find_font(name, face, size):
    family = _font_key(name)
    face_key = _font_key(face)
    bold = "bold" in face_key
    italic = "italic" in face_key

    if family.startswith(("uddigikyokasho", "udデジタル教科書体")):
        index = {"np": 1, "nk": 2}.get(family[-2:], 0)
        filename = "UDDigiKyokashoN-B.ttc" if bold else "UDDigiKyokashoN-R.ttc"
    elif family in ("meiryo", "meiryoui", "メイリオ"):
        index = (2 if family == "meiryoui" else 0) + int(italic)
        filename = "meiryob.ttc" if bold else "meiryo.ttc"
    elif family in ("yumincho", "游明朝", "遊明朝"):
        index = 0
        filename = "yumindb.ttf" if bold else "yuminl.ttf" if face_key == "light" else "yumin.ttf"
    elif family in ("yugothic", "yugothicui", "游ゴシック", "遊ゴシック"):
        index = int(family == "yugothicui")
        weight = "B" if bold else {"light": "L", "medium": "M"}.get(face_key, "R")
        filename = f"YuGoth{weight}.ttc"
    elif family in ("msgothic", "ｍｓゴシック", "mspgothic", "ｍｓｐゴシック", "msuigothic"):
        index = {"mspgothic": 2, "ｍｓｐゴシック": 2, "msuigothic": 1}.get(family, 0)
        filename = "msgothic.ttc"
    else:
        return _find_registered_font(name, face, size)
    return _load_face(_WINDOWS_FONTS / filename, index, size)


@lru_cache(maxsize=1)
def _registered_fonts():
    try:
        import winreg
    except ImportError:
        return ()

    registry_key = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
    entries = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, registry_key) as key:
                for index in range(winreg.QueryInfoKey(key)[1]):
                    name, filename, kind = winreg.EnumValue(key, index)
                    if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                        entries.append((_font_key(name), Path(os.path.expandvars(filename))))
        except OSError:
            continue
    return tuple(entries)


def _find_registered_font(name, face, size):
    family = _font_key(name)
    face_key = _font_key(face or "Regular")
    fallback = None
    for registry_name, filename in _registered_fonts():
        if family not in registry_name:
            continue
        path = _WINDOWS_FONTS / filename
        # Open faces in TrueType collections until FreeType reports the end.
        for index in range(32 if path.suffix.lower() in (".ttc", ".otc") else 1):
            font = _load_face(path, index, size)
            if font is None:
                break
            family_name, style_name = map(_font_key, font.getname())
            if family_name != family:
                continue
            if style_name == face_key:
                return font
            if fallback is None or style_name in ("regular", "normal"):
                fallback = font
    return fallback


@lru_cache(maxsize=4096)
def _script(character):
    point = ord(character)
    if 0x3040 <= point <= 0x30FF or 0x31F0 <= point <= 0x31FF or 0xFF66 <= point <= 0xFF9F:
        return 1
    if point < 0x80 or 0xFF01 <= point <= 0xFF5E or "LATIN" in unicodedata.name(character, ""):
        return 2
    return 0


@dataclass(frozen=True)
class _Face:
    font: ImageFont.FreeTypeFont | None
    size: int
    scale: float
    edge: float


@lru_cache(maxsize=16384)
def _measure(face, text):
    if face.font is not None:
        return face.font.getlength(text) * face.scale
    units = sum(
        1 if unicodedata.east_asian_width(char) in ("W", "F", "A") else 0.6
        for char in text
        if not unicodedata.combining(char)
    )
    return units * face.size * face.scale


def _pick(settings, index, label):
    if index < 0 or index >= len(settings):
        raise ValueError(f"{label} index {index} is out of range (0 to {len(settings) - 1}).")
    return settings[index]


class Layout:
    """Measure plain lyric text against the selected style and layout.

    Width and height refer to the output canvas. Margin and size overrides are
    output pixels, and reserve is a fraction of the writable width.
    """

    def __init__(self, project=None, style=0, layout=0, width=1920, height=1080,
                 margin=None, size=None, reserve=0.05):
        if not all(math.isfinite(value) and value > 0 for value in (width, height)):
            raise ValueError("Canvas width and height must be positive.")
        if not math.isfinite(reserve) or not 0 <= reserve < 1:
            raise ValueError("Reserve must be at least 0 and less than 1.")
        if margin is not None and (not math.isfinite(margin) or margin < 0):
            raise ValueError("Margin must be nonnegative.")
        if size is not None and (not math.isfinite(size) or size <= 0):
            raise ValueError("Font size must be positive.")

        self.warnings = []
        fonts = []
        settings = {}
        label = "通用估算"
        if project is not None:
            style_data = _pick(project.get("LyricsFonts") or [], style, "Font style")
            settings = _pick(project.get("LyricsLayouts") or [], layout, "Lyric layout")
            fonts = style_data.get("FontInfos") or []
            label = (f"{style_data.get('SettingsName') or f'Style {style}'} / "
                     f"{settings.get('SettingsName') or f'Layout {layout}'}")

        if margin is None:
            margin = _pixels(settings.get("HorizontalMargin"), height, 30 * height / 1080)
        if not 0 <= margin < width / 2:
            raise ValueError("Horizontal margins leave no space for lyrics.")
        self.limit = (width - 2 * margin) * (1 - reserve)
        self._spacing = _pixels(settings.get("LyricsInterval"), height, 0)
        self._ruby_spacing = _pixels(settings.get("RubyInterval"), height, 0)
        base_size = _pixels(fonts[0].get("CharSize"), height, 0) if fonts else 0
        base_size = base_size or 75 * height / 1080
        size_factor = size / base_size if size is not None else 1
        self._faces = self._make_faces(fonts, height, base_size, size_factor)
        self.description = (
            f"{label} · {width:g}×{height:g} · {self._faces[0].size:g}px · "
            f"左右边距 {margin:g}px"
        )

    def _make_faces(self, fonts, height, base_size, size_factor):
        infos = list(fonts[:6])
        infos.extend({} for _ in range(6 - len(infos)))
        names = {info.get("SettingsName"): index for index, info in enumerate(infos)
                 if info.get("SettingsName")}
        resolved = {}

        def resolve(index, trail=()):
            if index in resolved:
                return resolved[index]
            info = infos[index]
            fallback_index = names.get(info.get("FallbackName"), (0, 0, 0, 0, 3, 3)[index])
            inherited = ()
            if index and fallback_index not in (*trail, index):
                inherited = resolve(fallback_index, (*trail, index))
            default_name, default_face = "Meiryo UI", "Regular"
            name = info.get("FontName") or (inherited[0] if inherited else default_name)
            face = info.get("FontFaceName") or (inherited[1] if inherited else default_face)
            default_size = base_size if index < 3 else base_size * 0.55
            if inherited and (index < 3 or fallback_index >= 3):
                default_size = inherited[2]
            size = _pixels(info.get("CharSize"), height, 0) or default_size
            scale = info.get("XScale") or (inherited[3] if inherited else 100)
            edge = _pixels(info.get("EdgeSize"), height, None)
            if edge is None:
                edge = inherited[4] if inherited else 0
            edge2 = _pixels(info.get("EdgeSize2"), height, inherited[5] if inherited else 0)
            use_edge2 = info.get("UseEdge2")
            if use_edge2 is None:
                use_edge2 = inherited[6] if inherited else False
            resolved[index] = name, face, size, scale, edge, edge2, use_edge2
            return resolved[index]

        result = []
        for index in range(len(infos)):
            name, face, size, scale, edge, edge2, use_edge2 = resolve(index)
            if use_edge2:
                edge += edge2
            size = max(1, round(size * size_factor))
            font = _find_font(name, face, size)
            if font is None:
                font = _find_font("Meiryo UI", face, size) or _find_font("MS Gothic", "Regular", size)
                replacement = " ".join(font.getname()) if font is not None else "字符宽度估算"
                warning = f"缺少字体 {name} {face}，使用 {replacement}。"
                if warning not in self.warnings:
                    self.warnings.append(warning)
            result.append(_Face(font, size, scale / 100, edge))
        return tuple(result)

    def _extent(self, text, ruby=False):
        text = unicodedata.normalize("NFC", text)
        faces = self._faces[3:] if ruby else self._faces[:3]
        advance = edge = 0.0
        for historical, run in hentaigana_font.shares(text):
            if historical:
                face = faces[1]
                h_font = hentaigana_font.pil_font(face.size)
                advance += (h_font.getlength(run) if h_font else len(run)*face.size) * face.scale
                edge = max(edge, face.edge)
            else:
                for script, characters in groupby(run, key=_script):
                    face = faces[script]
                    advance += _measure(face, "".join(characters))
                    edge = max(edge, face.edge)
        spacing = self._ruby_spacing if ruby else self._spacing
        return max(0, advance + spacing * max(0, len(text) - 1)), edge

    def width(self, text: str, ruby: dict[str, str] | None = None, *, projection=None) -> float:
        """Return the estimated width including outlines and any long ruby."""
        if not text:
            return 0.0
        # Match labels against source positions even if two different spellings
        # happen to produce the same visible text in an experimental script.
        advance, edge = self._extent(projection.main if projection else text)
        extra = 0.0
        if ruby:
            # Prefer a compound annotation over overlapping shorter entries.
            lengths = sorted({len(base) for base in ruby if base}, reverse=True)
            cursor = 0
            while cursor < len(text):
                for length in lengths:
                    base = text[cursor:cursor + length]
                    if len(base) != length:
                        continue
                    reading = ruby.get(base)
                    if reading:
                        shown = projection.span(cursor, cursor + length) if projection else base
                        base_advance, base_edge = self._extent(shown)
                        ruby_advance, ruby_edge = self._extent(reading, ruby=True)
                        base_extent = base_advance + 2 * base_edge
                        extra += max(0, ruby_advance + 2 * ruby_edge - base_extent)
                        cursor += length
                        break
                else:
                    cursor += 1
        return advance + 2 * edge + extra
