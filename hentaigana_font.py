"""NINJAL Hentaigana v1.01, bundled unmodified (Apache-2.0).

The font only supplies the extended kana. In mixed text it never replaces the
selected Japanese, Latin, Chinese or Hangul face. System fonts are untouched.
"""
from functools import lru_cache
from pathlib import Path

import regex as re

PATH = Path(__file__).resolve().parent / "ui_assets" / "ninjal_hentaigana" / "ninjal_hentaigana.ttf"
FAMILY = "NINJAL Hentaigana"
FIRST, LAST = 0x1B001, 0x1B11E
PATTERN = re.compile(r"([\U0001B001-\U0001B11E]+)")


def contains(text: str) -> bool:
    return bool(PATTERN.search(text))


def shares(text: str):
    """Yield nonempty (hentaigana, run) pairs, preserving original order."""
    for i, part in enumerate(PATTERN.split(text)):
        if part:
            yield bool(i % 2), part


@lru_cache(maxsize=32)
def pil_font(size: int):
    from PIL import ImageFont
    try:
        return ImageFont.truetype(str(PATH), size)
    except OSError:
        return None


@lru_cache(maxsize=1)
def qt_family() -> str:
    from PySide6 import QtGui
    if QtGui.QGuiApplication.instance() and PATH.is_file():
        fid = QtGui.QFontDatabase.addApplicationFont(str(PATH))
        families = QtGui.QFontDatabase.applicationFontFamilies(fid) if fid >= 0 else ()
        if FAMILY in families:
            return FAMILY
    return ""


def qt_variant(font):
    from PySide6 import QtGui
    f = QtGui.QFont(font)
    f.setFamily(qt_family() or f.family())
    return f


def qt_fallback(font):
    from PySide6 import QtGui
    family = qt_family()
    if not family or family in font.families():
        return font
    f = QtGui.QFont(font)
    f.setFamilies([*(f.families() or [f.family()]), family])
    return f


def qt_width(text, metrics, variant_metrics) -> float:
    return sum((variant_metrics if historical else metrics).horizontalAdvance(run)
               for historical, run in shares(text))


@lru_cache(maxsize=1)
def ass_embedding() -> str:
    """SSA 6-bit printable encoding, not MIME/Base64.

    See https://github.com/libass/libass/wiki/ASS-File-Format-Guide .
    The upstream font is unmodified; its in-font copyright/license stays intact.
    """
    data = PATH.read_bytes()
    coded = bytearray()
    for pos in range(0, len(data), 3):
        chunk = data[pos:pos + 3]
        value = int.from_bytes(chunk.ljust(3, b"\0"))
        coded.extend(33 + ((value >> shift) & 63) for shift in (18, 12, 6, 0)[:len(chunk) + 1])
    body = "\n".join(coded[pos:pos + 80].decode("ascii") for pos in range(0, len(coded), 80))
    return "[Fonts]\nfontname: ninjal_hentaigana.ttf\n" + body + "\n\n"


@lru_cache(maxsize=1)
def ass_license() -> str:
    """Carry the Apache redistribution license in the standalone ASS file."""
    license = PATH.with_name("LICENSE.txt").read_text(encoding="utf-8-sig")
    header = "; NINJAL Hentaigana v1.01\n; Copyright (c) NINJAL, 2018\n"
    return header + "".join("; " + row + "\n" for row in license.splitlines())
