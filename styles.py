"""Edit NicoKara Maker 3 project font and gradient presets in a new copy."""

import json
from math import isfinite
from pathlib import Path
import tkinter as tk
from tkinter import colorchooser, filedialog, messagebox, ttk
from zipfile import BadZipFile, ZipFile

# NicoKara's brush groups start with the post-sweep brushes.
BRUSHES = (
    ("走字前 · 文字", 4),
    ("走字前 · 描边", 5),
    ("走字前 · 第二描边", 6),
    ("走字后 · 文字", 0),
    ("走字后 · 描边", 1),
    ("走字后 · 第二描边", 2),
)
FILE_TYPES = [("ニコカラメーカー 3", "*.n3proj")]
RGB = ("R", "G", "B")
GRADIENT_TYPE = 1
FONT_FIELDS = ("FontName", "CharSize", "EdgeSize")


def _read_project(source):
    with ZipFile(source) as archive:
        members = archive.infolist()
        if sum(member.filename == "0" for member in members) != 1:
            raise ValueError("项目 ZIP 必须包含一个名为 0 的数据文件。")
        data = archive.read("0")
        project = json.loads(data)
    presets = project["LyricsFonts"]
    if not isinstance(presets, list) or not presets:
        raise ValueError("项目中没有歌词字体预设。")
    for preset in presets:
        fonts = preset["FontInfos"]
        brushes = preset["BrushInfos"]
        if not isinstance(fonts, list) or not fonts or not isinstance(brushes, list) or len(brushes) < 8:
            raise ValueError("项目使用了无法识别的字体预设结构。")
        for font in fonts:
            for field in FONT_FIELDS[1:]:
                size = font[field]["Size"]
                reference = font[field]["Reference"]
                if not isinstance(size, int) or not isinstance(reference, int) or min(size, reference) < 0:
                    raise ValueError("项目中的字号或描边尺寸格式有误。")
        for _, index in BRUSHES:
            brush = brushes[index]
            if not isinstance(brush["SelectedBrushTypeIndex"], int):
                raise ValueError("项目中的画刷类型格式有误。")
            for stop in brush.get("GradientStops", []):
                values = (stop["Position"], *(stop["Color"][channel] for channel in RGB))
                if any(not isfinite(value) or not 0 <= value <= 1 for value in values):
                    raise ValueError("项目中的渐变色标或颜色通道超出范围。")
    return project, data


def _save_copy(source, target, project, original):
    if target.suffix.lower() != ".n3proj":
        raise ValueError("文件名必须以 .n3proj 结尾。")
    encoding = "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
    encoded = json.dumps(project, ensure_ascii=True, separators=(",", ":")).encode(encoding)
    with ZipFile(source) as input_zip:
        if input_zip.read("0") != original:
            raise ValueError("原项目已更新，请重新打开后再编辑。")
        # Exclusive creation also handles the case where another save won the race.
        file = target.open("xb")
        try:
            with file, ZipFile(file, "w") as output_zip:
                output_zip.comment = input_zip.comment
                for member in input_zip.infolist():
                    data = encoded if member.filename == "0" else input_zip.read(member)
                    output_zip.writestr(member, data)
        except BaseException:
            target.unlink(missing_ok=True)
            raise


def _hex_color(color):
    return "#" + "".join(f"{round(255 * float(color[channel])):02x}" for channel in RGB)


def _set_color(color, selection):
    red, green, blue = (int(selection[i:i + 2], 16) / 255 for i in (1, 3, 5))
    total = red + green + blue
    color.update(R=red, G=green, B=blue, SumRGB=total, Average=total / 3,
                 Luma=0.299 * red + 0.587 * green + 0.114 * blue)


def _apply_font(font, fields, default_reference):
    sizes = {}
    for key, label in (("CharSize", "字号"), ("EdgeSize", "描边宽度")):
        try:
            size = int(fields[key].strip())
            if not 0 <= size <= 2147483647:
                raise ValueError
        except ValueError:
            raise ValueError(f"{label}须为非负整数。") from None
        if size != font[key]["Size"]:
            reference = font[key]["Reference"] or default_reference
            sizes[key] = dict(font[key], Size=size, Reference=reference, Ratio=size / reference)
    font.update(sizes, FontName=fields["FontName"].strip())


class _StyleDialog:
    def __init__(self, parent, source, project, original):
        self.source = source
        self.project = project
        self.original = original
        self.presets = project["LyricsFonts"]
        self.brush_types = [
            {index: preset["BrushInfos"][index]["SelectedBrushTypeIndex"] for _, index in BRUSHES}
            for preset in self.presets
        ]
        self.preset_index = -1
        self.font_index = -1
        self.brush_index = -1
        self.stop_index = -1
        self.window = tk.Toplevel(parent)
        self.window.withdraw()
        self.window.title("字体与渐变预设")
        self.window.transient(parent.winfo_toplevel())
        self.window.minsize(560, 390)
        frame = ttk.Frame(self.window, padding=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text=source.name).grid(row=0, columnspan=2, sticky="w", pady=(0, 8))
        self.preset = self._combo(frame, "字体预设", 1, self._select_preset)
        self.preset["values"] = [item.get("SettingsName") or str(index + 1)
                                 for index, item in enumerate(self.presets)]
        self.font_choice = self._combo(frame, "文字类别", 2, self._select_font)
        self.font_vars = {}
        for row, (field, label) in enumerate(zip(FONT_FIELDS, ("字体名称", "字号", "描边宽度")), 3):
            self.font_vars[field] = tk.StringVar(self.window)
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=3)
            ttk.Entry(frame, textvariable=self.font_vars[field]).grid(row=row, column=1, sticky="ew")

        ttk.Separator(frame).grid(row=6, columnspan=2, sticky="ew", pady=10)
        self.brush_choice = self._combo(frame, "画刷", 7, self._select_brush)
        self.brush_choice["values"] = [label for label, _ in BRUSHES]
        self.gradient_enabled = tk.BooleanVar(self.window)
        self.gradient_toggle = ttk.Checkbutton(
            frame, text="使用渐变", variable=self.gradient_enabled, command=self._set_brush_type)
        self.gradient_toggle.grid(row=8, column=1, sticky="w")
        self.stop_choice = self._combo(frame, "渐变色标", 9, self._select_stop)
        self.color_button = ttk.Button(frame, text="选取颜色…", command=self._choose_color)
        self.color_button.grid(row=10, column=1, sticky="w", pady=4)

        ttk.Label(frame, text="渐变预览").grid(row=11, column=0, sticky="w", padx=(0, 12), pady=4)
        self.preview = tk.Canvas(frame, height=38, width=280, highlightthickness=0)
        self.preview.grid(row=11, column=1, sticky="ew")
        self.preview.bind("<Configure>", self._draw_preview)

        actions = ttk.Frame(frame)
        actions.grid(row=12, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(actions, text="关闭", command=self.window.destroy).pack(side="left", padx=6)
        ttk.Button(actions, text="另存为新项目…", command=self._save).pack(side="left")

        initial_preset = next((i for i, preset in enumerate(self.presets)
                               if any(brush.get("SelectedBrushTypeIndex") == GRADIENT_TYPE
                                      for brush in preset["BrushInfos"])), 0)
        self.preset.current(initial_preset)
        self._select_preset()
        self.window.deiconify()

    def _combo(self, frame, label, row, callback):
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=3)
        combo = ttk.Combobox(frame, state="readonly")
        combo.grid(row=row, column=1, sticky="ew")
        combo.bind("<<ComboboxSelected>>", callback)
        return combo

    def _commit_font(self):
        if self.font_index == -1:
            return True
        fonts = self.presets[self.preset_index]["FontInfos"]
        values = {field: variable.get() for field, variable in self.font_vars.items()}
        reference = next((font["CharSize"]["Reference"] for font in fonts
                          if font["CharSize"]["Reference"] > 0), 1080)
        try:
            _apply_font(fonts[self.font_index], values, reference)
        except ValueError as error:
            messagebox.showerror("字体设置", str(error), parent=self.window)
            return False
        return True

    def _select_preset(self, _event=None):
        if not self._commit_font():
            self.preset.current(self.preset_index)
            return
        self.preset_index = self.preset.current()
        preset = self.presets[self.preset_index]
        self.font_choice["values"] = [font.get("SettingsName") or str(index + 1)
                                      for index, font in enumerate(preset["FontInfos"])]
        self.font_choice.current(0)
        self._load_font()
        self.brush_choice.current(next((i for i, (_, index) in enumerate(BRUSHES)
                                        if preset["BrushInfos"][index].get("SelectedBrushTypeIndex")
                                        == GRADIENT_TYPE), 0))
        self._select_brush()

    def _select_font(self, _event=None):
        if self._commit_font():
            self._load_font()
        else:
            self.font_choice.current(self.font_index)

    def _load_font(self):
        self.font_index = self.font_choice.current()
        font = self.presets[self.preset_index]["FontInfos"][self.font_index]
        self.font_vars["FontName"].set(font.get("FontName", ""))
        for field in FONT_FIELDS[1:]:
            self.font_vars[field].set(font[field]["Size"])

    @property
    def _brush(self):
        return self.presets[self.preset_index]["BrushInfos"][self.brush_index]

    @property
    def _stops(self):
        return self._brush.get("GradientStops", [])

    def _select_brush(self, _event=None):
        self.brush_index = BRUSHES[self.brush_choice.current()][1]
        self.gradient_enabled.set(self._brush.get("SelectedBrushTypeIndex") == GRADIENT_TYPE)
        self.gradient_toggle.state(["!disabled"] if self._stops else ["disabled"])
        self._update_stops(0)

    def _set_brush_type(self):
        if self.gradient_enabled.get():
            self._brush["SelectedBrushTypeIndex"] = GRADIENT_TYPE
        else:
            original_type = self.brush_types[self.preset_index][self.brush_index]
            self._brush["SelectedBrushTypeIndex"] = 0 if original_type == GRADIENT_TYPE else original_type

    def _update_stops(self, index):
        stop_labels = [f"{stop['Position']:.0%}  {_hex_color(stop['Color']).upper()}"
                       for stop in self._stops]
        self.stop_choice["values"] = stop_labels
        if stop_labels:
            self.stop_choice.configure(state="readonly")
            self.stop_choice.current(index)
            self.color_button.state(["!disabled"])
        else:
            self.stop_choice.set("此画刷没有渐变色标")
            self.stop_choice.configure(state="disabled")
            self.color_button.state(["disabled"])
        self._select_stop()

    def _select_stop(self, _event=None):
        self.stop_index = self.stop_choice.current()
        self._draw_preview()

    def _choose_color(self):
        color = self._stops[self.stop_index]["Color"]
        _, selection = colorchooser.askcolor(_hex_color(color), title="选择渐变颜色", parent=self.window)
        if selection:
            _set_color(color, selection)
            self._update_stops(self.stop_index)

    def _draw_preview(self, _event=None):
        self.preview.delete("all")
        if self.brush_index == -1 or not self._stops:
            return
        stops = sorted(self._stops, key=lambda stop: stop["Position"])
        width = self.preview.winfo_width()
        height = self.preview.winfo_height()
        segment = 0
        for column in range(width):
            position = column / max(1, width - 1)
            while segment + 1 < len(stops) and position >= stops[segment + 1]["Position"]:
                segment += 1
            left = stops[segment]
            right = stops[min(segment + 1, len(stops) - 1)]
            span = right["Position"] - left["Position"]
            blend = max(0, (position - left["Position"]) / span) if span else 0
            color = {channel: left["Color"][channel] * (1 - blend) + right["Color"][channel] * blend
                     for channel in RGB}
            self.preview.create_line(column, 0, column, height, fill=_hex_color(color))
        if self.stop_index >= 0:
            x = self._stops[self.stop_index]["Position"] * (width - 1)
            self.preview.create_line(x, 0, x, height, width=3, fill="black")
            self.preview.create_line(x, 0, x, height, fill="white")

    def _save(self):
        if not self._commit_font():
            return
        selection = filedialog.asksaveasfilename(
            parent=self.window, initialdir=self.source.parent,
            initialfile=f"{self.source.stem} - 字体预设.n3proj",
            filetypes=FILE_TYPES, defaultextension=".n3proj", confirmoverwrite=False)
        if not selection:
            return
        try:
            _save_copy(self.source, Path(selection), self.project, self.original)
        except FileExistsError:
            messagebox.showerror("另存失败", "该文件已存在，请输入新的文件名。", parent=self.window)
        except (OSError, ValueError, BadZipFile, RuntimeError, KeyError) as error:
            messagebox.showerror("另存失败", str(error), parent=self.window)
        else:
            messagebox.showinfo("项目已保存", selection, parent=self.window)


def show_dialog(parent, path=None):
    """Open the preset editor for a project. Prompt for a project if path is omitted."""
    if path is None:
        path = filedialog.askopenfilename(parent=parent, filetypes=FILE_TYPES)
    if not path:
        return None
    try:
        source = Path(path).resolve()
        project, original = _read_project(source)
    except (OSError, ValueError, BadZipFile, RuntimeError, KeyError, TypeError, AttributeError,
            OverflowError) as error:
        messagebox.showerror("无法读取项目预设", str(error), parent=parent)
        return None
    return _StyleDialog(parent, source, project, original).window
