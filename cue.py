"""Convert a picture into the U+25CF cue glyph of a standalone TrueType font."""

from __future__ import annotations

import argparse
from io import BytesIO
from pathlib import Path
import sys
from uuid import uuid4

vendor = Path(__file__).resolve().parent / "vendor"
if vendor.is_dir():
    sys.path.insert(0, str(vendor))

from PIL import Image, ImageOps
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont

CUE_CHARACTER = 0x25CF
MASK_SIZE = 48


def _silhouette(image_path: Path) -> Image.Image:
    with Image.open(image_path) as source:
        rgba = ImageOps.exif_transpose(source).convert("RGBA")

    alpha = rgba.getchannel("A")
    if alpha.getextrema() != (255, 255):
        mask = alpha
    else:
        mask = ImageOps.invert(rgba.convert("L"))
    bounds = mask.point(lambda level: 255 if level >= 128 else 0).getbbox()
    if bounds is None:
        raise ValueError("The image needs visible opacity or dark marks on a light background.")
    mask = mask.crop(bounds)
    mask.thumbnail((MASK_SIZE, MASK_SIZE), Image.Resampling.LANCZOS)
    mask = mask.point(lambda level: 255 if level >= 128 else 0)
    bounds = mask.getbbox()
    if bounds is None:
        raise ValueError("The image is too thin to trace. Try using a bolder shape.")
    return mask.crop(bounds)


def _outline(mask: Image.Image, center_x: float, center_y: float, size: int):
    scale = size / max(mask.size)
    left = center_x - mask.width * scale / 2
    top = center_y + mask.height * scale / 2
    pixels = mask.load()
    # Directed boundary segments cancel along edges shared by neighboring pixels.
    edges = {}
    for y in range(mask.height):
        for x in range(mask.width):
            if not pixels[x, y]:
                continue
            corners = ((x, y), (x + 1, y), (x + 1, y + 1), (x, y + 1))
            for start, end in zip(corners, corners[1:] + corners[:1]):
                if (end, start) in edges:
                    del edges[end, start]
                else:
                    edges[start, end] = None

    outgoing = {}
    for start, end in edges:
        outgoing.setdefault(start, set()).add(end)

    pen = TTGlyphPen(None)
    while edges:
        first, next_vertex = next(iter(edges))
        contour = [first]
        previous = first
        while True:
            del edges[previous, next_vertex]
            outgoing[previous].remove(next_vertex)
            if next_vertex == first:
                break
            contour.append(next_vertex)
            options = outgoing[next_vertex]
            dx = next_vertex[0] - previous[0]
            dy = next_vertex[1] - previous[1]
            right_turn = (next_vertex[0] - dy, next_vertex[1] + dx)
            previous, next_vertex = next_vertex, (
                right_turn if right_turn in options else next(iter(options))
            )

        # Skip vertices that fall on a straight horizontal or vertical edge.
        points = []
        for i, (x, y) in enumerate(contour):
            before = contour[i - 1]
            after = contour[(i + 1) % len(contour)]
            if before[0] == x == after[0] or before[1] == y == after[1]:
                continue
            points.append((round(left + x * scale), round(top - y * scale)))
        pen.moveTo(points[0])
        for point in points[1:]:
            pen.lineTo(point)
        pen.closePath()
    return pen.glyph()


def _rename(font: TTFont, family: str) -> None:
    names = font["name"]
    replacements = {
        1: family,
        2: "Regular",
        3: family + " Regular",
        4: family + " Regular",
        6: family.replace(" ", "") + "-Regular",
        16: family,
        17: "Regular",
    }
    discarded = set(replacements) | {18, 20, 21, 22, 25}
    names.names = [record for record in names.names if record.nameID not in discarded]
    for name_id, value in replacements.items():
        names.setName(value, name_id, 3, 1, 0x409)
        names.setName(value, name_id, 1, 0, 0)
    font["head"].macStyle &= ~0b11
    os2 = font.get("OS/2")
    if os2 is not None:
        os2.fsSelection = (os2.fsSelection & ~0b1000100001) | 0b1000000


def build_font(base_font: Path, image: Path, output: Path, index: int = 0) -> str:
    """Write a new monochrome cue font and return its family name."""
    base_font, image, output = Path(base_font), Path(image), Path(output)
    if output.suffix.lower() != ".ttf":
        raise ValueError("Save the cue font as a .ttf file.")
    if output.exists():
        raise FileExistsError(f"Choose a new output filename. This file already exists: {output}")
    if index < 0:
        raise ValueError("The font collection index must be zero or greater.")
    with base_font.open("rb") as stream:
        collection = stream.read(4) == b"ttcf"
    if index and not collection:
        raise ValueError("Only font collections accept a nonzero face index.")

    mask = _silhouette(image)
    family = f"Utatsumugi Cue {uuid4().hex[:10].upper()}"
    data = BytesIO()

    with TTFont(base_font, fontNumber=index if collection else -1) as font:
        if "glyf" not in font or "fvar" in font:
            raise ValueError("Choose a static TrueType font (.ttf or a TrueType face in a .ttc).")
        glyphs = font["glyf"]
        metrics = font["hmtx"].metrics
        em = font["head"].unitsPerEm
        cmap = font.getBestCmap() or {}
        old_name = cmap.get(CUE_CHARACTER)
        if old_name is not None:
            old = glyphs[old_name]
            advance, _ = metrics[old_name]
        else:
            old = None
            advance = em
        if old is not None and getattr(old, "xMax", 0) > getattr(old, "xMin", 0):
            center_x = (old.xMax + old.xMin) / 2
            center_y = (old.yMax + old.yMin) / 2
            size = min(max(old.xMax - old.xMin, old.yMax - old.yMin), advance)
        else:
            center_x, center_y, size = advance / 2, em / 3, round(em * 0.7)
        if size <= 0:
            raise ValueError("The base font has no usable width for the cue glyph.")

        glyph_name = f"utatsumugiCue{uuid4().hex[:10]}"
        glyph = _outline(mask, center_x, center_y, size)
        glyphs[glyph_name] = glyph
        glyph.recalcBounds(glyphs)
        metrics[glyph_name] = (advance, glyph.xMin)
        if "vmtx" in font:
            reference = old_name or glyphs.glyphOrder[0]
            font["vmtx"].metrics[glyph_name] = font["vmtx"].metrics[reference]
        mapped = False
        for table in font["cmap"].tables:
            if table.isUnicode() and table.format in {4, 6, 10, 12, 13}:
                if table.format == 6 and CUE_CHARACTER not in table.cmap:
                    continue
                table.cmap[CUE_CHARACTER] = glyph_name
                mapped = True
        if not mapped:
            raise ValueError("The base font lacks a supported Unicode character map.")
        _rename(font, family)
        if "DSIG" in font:
            del font["DSIG"]
        font.flavor = None
        font.save(data)

    with output.open("xb") as stream:
        try:
            stream.write(data.getbuffer())
        except OSError:
            stream.close()
            output.unlink(missing_ok=True)
            raise
    return family


def show_dialog(parent):
    """Open the cue-font builder in a Tk application and return the Toplevel."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    dialog = tk.Toplevel(parent)
    dialog.title("自定义倒数图案 / Custom cue")
    if parent is not None:
        try:
            if parent.winfo_viewable():
                dialog.transient(parent)
        except tk.TclError:
            pass
    dialog.columnconfigure(1, weight=1)
    font_path = tk.StringVar(dialog)
    image_path = tk.StringVar(dialog)
    index = tk.StringVar(dialog, value="0")
    result = tk.StringVar(dialog)

    def choose_file(variable, filters):
        selection = filedialog.askopenfilename(parent=dialog, filetypes=filters)
        if selection:
            variable.set(selection)

    inputs = (
        ("基础字体 / Base font", font_path, [("TrueType", "*.ttf *.ttc"), ("All files", "*.*")]),
        ("倒数图案 / Cue image", image_path, [("Images", "*.png *.bmp *.jpg *.jpeg *.webp *.gif"), ("All files", "*.*")]),
    )
    for row, (label, variable, filters) in enumerate(inputs):
        ttk.Label(dialog, text=label).grid(row=row, column=0, sticky="w", padx=12, pady=6)
        ttk.Entry(dialog, textvariable=variable, width=44).grid(row=row, column=1, sticky="ew")
        ttk.Button(dialog, text="浏览…", command=lambda v=variable, f=filters: choose_file(v, f)).grid(
            row=row, column=2, padx=12
        )
    ttk.Label(dialog, text="TTC 字体索引 / Face index").grid(row=2, column=0, sticky="w", padx=12, pady=6)
    ttk.Spinbox(dialog, from_=0, to=999, textvariable=index, width=6).grid(row=2, column=1, sticky="w")
    ttk.Label(
        dialog,
        text="图案使用透明 PNG 或白底深色图片，导出为可着色的单色轮廓。",
    ).grid(row=3, column=0, columnspan=3, sticky="w", padx=12, pady=6)

    def save():
        if not font_path.get().strip() or not image_path.get().strip():
            messagebox.showerror("自定义倒数图案", "请先选择基础字体和图案。", parent=dialog)
            return
        output = filedialog.asksaveasfilename(
            parent=dialog,
            defaultextension=".ttf",
            initialfile="Utatsumugi Cue.ttf",
            filetypes=[("TrueType", "*.ttf")],
        )
        if not output:
            return
        try:
            result.set(build_font(Path(font_path.get()), Path(image_path.get()), Path(output), int(index.get())))
        except Exception as error:
            messagebox.showerror("无法生成字体 / Font generation failed", str(error), parent=dialog)

    ttk.Button(dialog, text="生成字体…", command=save).grid(row=4, column=0, padx=12, pady=6, sticky="w")
    ttk.Entry(dialog, textvariable=result, state="readonly").grid(row=4, column=1, sticky="ew")
    ttk.Label(
        dialog,
        text="手动安装导出的字体，重开 NicoKara，再选择上面显示的字体名称。",
    ).grid(row=5, column=0, columnspan=3, sticky="w", padx=12, pady=(0, 12))
    dialog.deiconify()
    dialog.lift()
    dialog.focus_force()
    return dialog


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("font", type=Path, help="Source TrueType font or font collection")
    parser.add_argument("image", type=Path, help="Transparent or dark-on-white image")
    parser.add_argument("output", type=Path, help="New .ttf file to write")
    parser.add_argument("--index", type=int, default=0, help="Zero-based face index for a TTC")
    args = parser.parse_args()
    try:
        family = build_font(args.font, args.image, args.output, args.index)
    except Exception as error:
        parser.exit(1, f"{error}\n")
    print(f"Generated {args.output}")
    print(f"Font family: {family}")


if __name__ == "__main__":
    main()
