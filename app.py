"""Double-click entry point for the pre-timing editor."""
import os
from pathlib import Path
import subprocess
import sys
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import traceback
import lyric_files
import ruby_positions
import lyrics
from layout import Layout, load_project, primary
import ui_theme

sys.path.insert(0, str(Path(__file__).resolve().parent / 'vendor'))
from tkinterdnd2 import TkinterDnD, DND_FILES, COPY, REFUSE_DROP

DEFAULT = '自动'
NAVY = ui_theme.INK_PRIMARY
MUTED = ui_theme.INK_MUTED
TEAL = ui_theme.PRIMARY
BG = ui_theme.BG_WINDOW


def button(parent, label, command, primary=False, style=None, image=None):
    btn_style = style or ('Accent.TButton' if primary else 'TButton')
    kwargs = {'text': label, 'command': command, 'style': btn_style}
    if image is not None:
        kwargs['image'] = image
        kwargs['compound'] = 'left'
    return ttk.Button(parent, **kwargs)


class Editor:
    def __init__(self, root, parent=None, context=None, shell=None, embedded=False):
        self.root = root
        self.context = context
        self.shell = shell
        self.embedded = embedded
        if not embedded:
            root.title('歌紡ぎ (Utatsumugi)  ·  歌词预处理')
            ui_theme.apply_theme(root)
            ui_theme.fit_window(root, 1240, 800, 960, 540)

        self.path = self.project_path = self.project = None
        self.original = self.saved = self.source_text = ''
        self.status = tk.StringVar(value='拖入 LRC、TXT、SRT、VTT、ASS、SSA，或直接粘贴歌词开始编辑。')
        self.info = tk.StringVar()
        self.filename = tk.StringVar(value='未命名歌词')
        self.path_display = tk.StringVar(value='未命名歌词  ·  支持直接拖入歌词或字幕文件')
        self.template = tk.StringVar(value='通用排版')
        self.template_display = tk.StringVar(value='通用排版')
        self.line_badge = tk.StringVar(value='0 行')
        self.over_badge = tk.StringVar(value='等待检查')
        self.dirty_badge = tk.StringVar(value='')
        self.fields = {}
        self.field_entries = {}
        self.ruby = {}
        self.timer = None
        self._params_visible = True

        self.panel = ttk.Frame(parent or root, style='TFrame')
        self.panel.pack(fill='both', expand=True)

        p = lambda v: ui_theme.px(root, v)

        # --- 1. Top Header Bar (Brand + Long Path Display + Top-level Modules) ---
        self.header = ttk.Frame(self.panel, style='Surface.TFrame', padding=(p(14), p(8)))
        self.header.pack(fill='x')

        self.nav = ttk.Frame(self.header, style='Surface.TFrame')
        self.nav.pack(side='right', padx=(p(10), 0))
        button(self.nav, '打开歌词', self.open_file, image=ui_theme.icon(root, 'folder')).pack(side='left', padx=(0, p(6)))
        button(self.nav, '关联 NicoKara 工程', self.open_project, image=ui_theme.icon(root, 'project')).pack(side='left', padx=(0, p(6)))
        button(self.nav, '伴奏与人声…', self.audio, image=ui_theme.icon(root, 'audio')).pack(side='left', padx=(0, p(6)))
        button(self.nav, '背景剪辑', self.open_mad, style='Soft.TButton', image=ui_theme.icon(root, 'film')).pack(side='left')

        self.brand = ttk.Frame(self.header, style='Surface.TFrame')
        self.brand.pack(side='left', fill='x', expand=True)

        self.brand_title = ttk.Label(self.brand, text='歌紡ぎ', style='Title.TLabel')
        self.brand_title.pack(side='left')
        self.brand_sub = ttk.Label(self.brand, text='歌词预处理', style='SurfaceMuted.TLabel')
        self.brand_sub.pack(side='left', padx=(p(8), p(10)))
        ttk.Frame(self.brand, style='Divider.TFrame', width=1, height=p(18)).pack(side='left', padx=(0, p(10)))

        self.path_label = ttk.Label(self.brand, textvariable=self.path_display, style='SurfacePath.TLabel')
        self.path_label.pack(side='left', fill='x', expand=True)
        ui_theme.Tooltip(self.path_label, lambda: str(self.path) if self.path else '')

        self.dirty_label = ttk.Label(self.brand, textvariable=self.dirty_badge, style='PillWarn.TLabel')
        self._path_font = tk.font.Font(root, font=ui_theme.ui_font(root, 9)) if hasattr(tk, 'font') else None

        ttk.Frame(self.panel, style='Divider.TFrame', height=1).pack(fill='x')

        # --- 2. Lyrics Workflow Toolbar ---
        self.toolbar = ttk.Frame(self.panel, style='Subtle.TFrame', padding=(p(14), p(6)))
        self.toolbar.pack(fill='x')

        button(self.toolbar, '清理杂项…', self.clean, style='Compact.TButton').pack(side='left', padx=(0, p(6)))
        button(
            self.toolbar,
            '去歌词时间轴',
            lambda: self.change(ruby_positions.strip_clock(self.text()), '已去正文时间，分段注音转为位置记录。'),
            style='Compact.TButton',
        ).pack(side='left', padx=(0, p(6)))
        button(
            self.toolbar,
            '自动注音 / 罗马音…',
            self.annotate,
            style='Soft.TButton',
            image=ui_theme.icon(root, 'ruby'),
        ).pack(side='left', padx=(0, p(6)))
        button(self.toolbar, '过滤注音', self.filter, style='Compact.TButton').pack(side='left', padx=(0, p(6)))
        button(self.toolbar, '自动换行', self.wrap, primary=True).pack(side='left', padx=(0, p(10)))

        ttk.Frame(self.toolbar, style='Divider.TFrame', width=1, height=p(18)).pack(side='left', padx=(0, p(10)))
        button(self.toolbar, '撤销', self.undo, style='Compact.TButton').pack(side='left', padx=(0, p(6)))
        self.restore_btn = button(self.toolbar, '恢复原文', self.restore, style='Compact.TButton')
        self.restore_btn.pack(side='left')
        self.restore_btn.configure(state='disabled')

        self.toggle_params_btn = button(
            self.toolbar, '收起排版参数 ▴', self._toggle_params, style='Ghost.TButton'
        )
        self.toggle_params_btn.pack(side='right')

        ttk.Frame(self.panel, style='Divider.TFrame', height=1).pack(fill='x')

        # --- 3. Collapsible Compact Layout & Ruby Filter Bar ---
        self.params_wrap = ttk.Frame(self.panel, style='Surface.TFrame')
        self.params_wrap.pack(fill='x')

        settings = ttk.Frame(self.params_wrap, style='Surface.TFrame', padding=(p(14), p(6), p(14), p(3)))
        settings.pack(fill='x')

        self.template_pill = ttk.Label(settings, textvariable=self.template_display, style='PillInfo.TLabel')
        self.template_pill.pack(side='left', padx=(0, p(12)))
        ui_theme.Tooltip(self.template_pill, lambda: str(self.project_path) if self.project_path else '通用排版（未关联 NicoKara 工程）')

        self.style = self.selector(settings, '字体预设', 18)
        self.layout = self.selector(settings, '布局', 14)

        button(settings, '渐变与字体…', self.edit_styles, style='Compact.TButton').pack(side='right')
        button(settings, '提示点图片…', self.edit_cue, style='Compact.TButton').pack(side='right', padx=(0, p(6)))

        spec = ttk.Frame(self.params_wrap, style='Surface.TFrame', padding=(p(14), p(3), p(14), p(7)))
        spec.pack(fill='x')

        for label, default, width in [
            ('画宽', '1920', 5),
            ('画高', '1080', 5),
            ('字号', DEFAULT, 5),
            ('左右边距', DEFAULT, 5),
            ('预留 %', '5', 4),
        ]:
            ttk.Label(spec, text=label, style='SurfaceMuted.TLabel').pack(side='left')
            field = tk.StringVar(value=default)
            self.fields[label] = field
            entry = ttk.Entry(spec, textvariable=field, width=width)
            entry.pack(side='left', padx=(p(4), p(10)))
            self.field_entries[label] = entry
            field.trace_add('write', self.schedule)

        ttk.Frame(spec, style='Divider.TFrame', width=1, height=p(16)).pack(side='left', padx=(p(2), p(10)))
        ttk.Label(spec, text='过滤注音', style='SurfaceMuted.TLabel').pack(side='left', padx=(0, p(6)))
        for name in lyrics.CATEGORIES:
            state = tk.BooleanVar(value=name in lyrics.DEFAULT_REMOVE)
            self.ruby[name] = state
            ttk.Checkbutton(spec, text=name, variable=state, style='Surface.TCheckbutton').pack(side='left', padx=(0, p(7)))

        self.params_divider = ttk.Frame(self.panel, style='Divider.TFrame', height=1)
        self.params_divider.pack(fill='x')

        # --- 4. Bottom Export Footer & Metrics Info Strip (packed bottom before workspace) ---
        foot_divider = ttk.Frame(self.panel, style='Divider.TFrame', height=1)
        foot_divider.pack(side='bottom', fill='x')

        foot = ttk.Frame(self.panel, style='Surface.TFrame', padding=(p(14), p(8)))
        foot.pack(side='bottom', fill='x')

        foot_actions = ttk.Frame(foot, style='Surface.TFrame')
        foot_actions.pack(side='right', padx=(p(12), 0))
        button(foot_actions, '另存编辑稿', self.save).pack(side='left', padx=(0, p(6)))
        button(foot_actions, '导出纯歌词 TXT', lambda: self.save(True)).pack(side='left', padx=(0, p(6)))
        button(foot_actions, '送至 RhythmicaLyrics…', self.send, primary=True).pack(side='left')

        self.status_host = ttk.Frame(foot, style='Surface.TFrame')
        self.status_host.pack(side='left', fill='x', expand=True)
        self.status_dot = ttk.Label(self.status_host, image=ui_theme.icon(root, 'dot_info', 'dot'), style='Surface.TLabel')
        self.status_dot.pack(side='left', padx=(0, p(6)))
        self.status_label = ttk.Label(self.status_host, textvariable=self.status, style='SurfacePath.TLabel')
        self.status_label.pack(side='left', fill='x', expand=True)
        ui_theme.bind_dynamic_wrap(self.status_label, self.status_host, pad=28, minimum=180)

        self.info_bar = ttk.Frame(self.panel, style='Subtle.TFrame', padding=(p(14), p(5)))
        self.info_bar.pack(side='bottom', fill='x')
        self.info_dot = ttk.Label(self.info_bar, image=ui_theme.icon(root, 'dot_info', 'dot'), style='Subtle.TLabel')
        self.info_dot.pack(side='left', padx=(0, p(6)))
        self.info_label = ttk.Label(self.info_bar, textvariable=self.info, style='InfoBar.TLabel')
        self.info_label.pack(side='left', fill='x', expand=True)
        ui_theme.bind_dynamic_wrap(self.info_label, self.info_bar, pad=36, minimum=240)

        # --- 5. Dominant Center Workspace (Lyrics Editor + Layout Width Proof) ---
        self.workspace = ttk.Frame(self.panel, style='TFrame', padding=(p(14), p(10), p(14), p(8)))
        self.workspace.pack(fill='both', expand=True)

        split = ttk.Panedwindow(self.workspace, orient='horizontal')
        split.pack(fill='both', expand=True)

        left = ttk.Frame(split, style='TFrame')
        right = ttk.Frame(split, style='TFrame')
        split.add(left, weight=3)
        split.add(right, weight=2)

        left_head = ttk.Frame(left, style='TFrame')
        left_head.pack(fill='x', pady=(0, p(5)))
        ttk.Label(left_head, text='编辑稿', style='Section.TLabel').pack(side='left')
        ttk.Label(left_head, text='每个换行符对应一行歌词  ·  Ctrl+O 打开 / Ctrl+S 另存', style='Note.TLabel').pack(
            side='left', padx=(p(8), 0)
        )
        ttk.Label(left_head, textvariable=self.line_badge, style='PillMuted.TLabel').pack(side='right')

        right_head = ttk.Frame(right, style='TFrame')
        right_head.pack(fill='x', pady=(0, p(5)))
        ttk.Label(right_head, text='排版检查', style='Section.TLabel').pack(side='left')
        ttk.Label(right_head, text='红色为超宽行，双击跳转编辑', style='Note.TLabel').pack(side='left', padx=(p(8), 0))
        self.over_pill = ttk.Label(right_head, textvariable=self.over_badge, style='PillMuted.TLabel')
        self.over_pill.pack(side='right')

        # Left Editor Container (FocusBox + LineNumberGutter + Text + Scrollbars)
        self.edit_box = ui_theme.FocusBox(left)
        self.edit_box.configure(width=p(640), height=p(240))
        self.edit_box.grid_propagate(False)
        self.edit_box.pack(fill='both', expand=True)
        self.edit_box.rowconfigure(0, weight=1)
        self.edit_box.columnconfigure(1, weight=1)

        self.edit = tk.Text(
            self.edit_box,
            wrap='none',
            height=12,
            width=48,
            undo=True,
            maxundo=120,
            spacing1=p(2),
            spacing3=p(5),
        )
        ui_theme.style_text_widget(self.edit, font_spec=ui_theme.jp_font(root, 12), pad_x=11, pad_y=9)
        self.edit.tag_configure('overflow', background=ui_theme.ERROR_BG, foreground=ui_theme.ERROR_FG)
        self.edit.tag_configure('metadata', foreground=ui_theme.INK_MUTED)
        self.edit_box.attach(self.edit)

        self.gutter = ui_theme.LineNumberGutter(self.edit_box, self.edit, font_spec=ui_theme.mono_font(root, 9))
        self.gutter.grid(row=0, column=0, sticky='ns')
        self.edit.grid(row=0, column=1, sticky='nsew')

        edit_y = ttk.Scrollbar(self.edit_box, orient='vertical', command=self._edit_yview)
        edit_y.grid(row=0, column=2, sticky='ns')
        edit_x = ttk.Scrollbar(self.edit_box, orient='horizontal', command=self.edit.xview)
        edit_x.grid(row=1, column=0, columnspan=2, sticky='ew')

        def on_edit_yscroll(first, last):
            edit_y.set(first, last)
            self.gutter.schedule()

        self.edit.configure(yscrollcommand=on_edit_yscroll, xscrollcommand=edit_x.set)

        # Right Table Container (FocusBox + Treeview + Scrollbars)
        self.table_box = ui_theme.FocusBox(right)
        self.table_box.configure(width=p(380), height=p(240))
        self.table_box.grid_propagate(False)
        self.table_box.pack(fill='both', expand=True)
        self.table_box.rowconfigure(0, weight=1)
        self.table_box.columnconfigure(0, weight=1)

        self.table = ttk.Treeview(self.table_box, columns=('row', 'width', 'text'), show='headings', height=12)
        for col, title, w, anchor in [
            ('row', '行', p(46), 'e'),
            ('width', '估宽 px', p(78), 'e'),
            ('text', '正文', p(280), 'w'),
        ]:
            self.table.heading(col, text=title, anchor=anchor)
            self.table.column(col, width=w, minwidth=p(40), stretch=False, anchor=anchor)
        self.table.tag_configure('odd', background=ui_theme.BG_TINT)
        self.table.tag_configure('over', foreground=ui_theme.ERROR_FG, background=ui_theme.ERROR_BG)
        self.table.bind('<Double-1>', self.jump)
        self.table_box.attach(self.table)

        table_y = ttk.Scrollbar(self.table_box, orient='vertical', command=self.table.yview)
        table_y.grid(row=0, column=1, sticky='ns')
        table_x = ttk.Scrollbar(self.table_box, orient='horizontal', command=self.table.xview)
        table_x.grid(row=1, column=0, sticky='ew')
        self.table.configure(yscrollcommand=table_y.set, xscrollcommand=table_x.set)
        self.table.grid(row=0, column=0, sticky='nsew')

        self.edit.bind('<<Modified>>', self.modified)
        self.header.bind('<Configure>', lambda _e: self._refresh_path_display(), add='+')
        if not self.embedded:
            root.bind('<Control-o>', lambda event: self.open_file())
            root.bind('<Control-s>', lambda event: self.save())
            root.protocol('WM_DELETE_WINDOW', self.close)
        else:
            self.edit.bind('<Control-o>', lambda event: (self.open_file(), 'break')[1])
            self.edit.bind('<Control-s>', lambda event: (self.save(), 'break')[1])

        if hasattr(root, 'TkdndVersion'):
            targets = (self.panel, self.header, self.workspace, self.edit_box, self.edit, self.gutter, self.table_box, self.table)
            if not self.embedded:
                targets = (root, *targets)
            for target in targets:
                target.drop_target_register(DND_FILES)
                target.dnd_bind('<<Drop>>', self.drop)

        self.schedule()

    def _edit_yview(self, *args):
        self.edit.yview(*args)
        self.gutter.schedule()

    def _toggle_params(self):
        if self._params_visible:
            self.params_wrap.pack_forget()
            self.params_divider.pack_forget()
            self.toggle_params_btn.configure(text='展开排版参数 ▾')
            self._params_visible = False
        else:
            self.params_wrap.pack(fill='x', before=self.workspace)
            self.params_divider.pack(fill='x', before=self.workspace)
            self.toggle_params_btn.configure(text='收起排版参数 ▴')
            self._params_visible = True

    def set_status(self, message, tone='info'):
        self.status.set(message)
        icon_map = {
            'info': ('dot_info', 'SurfacePath.TLabel'),
            'accent': ('dot_info', 'SurfacePath.TLabel'),
            'ok': ('dot_ok', 'SurfaceOk.TLabel'),
            'warn': ('dot_warn', 'SurfaceWarn.TLabel'),
            'error': ('dot_err', 'SurfaceErr.TLabel'),
        }
        dot_name, style_name = icon_map.get(tone, ('dot_info', 'SurfacePath.TLabel'))
        self.status_dot.configure(image=ui_theme.icon(self.root, dot_name, 'dot'))
        self.status_label.configure(style=style_name)

    def _refresh_path_display(self):
        if not self.path:
            self.path_display.set('未命名歌词  ·  支持直接拖入歌词或字幕文件')
        else:
            full = str(self.path)
            p = lambda v: ui_theme.px(self.root, v)
            header_w = self.header.winfo_width()
            if header_w <= 1:
                header_w = p(1240)
            reserved = (
                self.nav.winfo_reqwidth()
                + self.brand_title.winfo_reqwidth()
                + self.brand_sub.winfo_reqwidth()
                + (self.dirty_label.winfo_reqwidth() + p(12) if self.dirty_label.winfo_ismapped() else 0)
                + p(84)
            )
            avail_px = max(p(140), header_w - reserved)
            from tkinter import font as tkfont
            if self._path_font is None:
                self._path_font = tkfont.Font(self.root, font=ui_theme.ui_font(self.root, 9))
            display = full
            if self._path_font.measure(display) > avail_px:
                lo, hi = 14, len(full)
                best = ui_theme.middle_ellipsis(full, lo)
                while lo <= hi:
                    mid = (lo + hi) // 2
                    cand = ui_theme.middle_ellipsis(full, mid)
                    if self._path_font.measure(cand) <= avail_px:
                        best = cand
                        lo = mid + 1
                    else:
                        hi = mid - 1
                display = best
            self.path_display.set(display)
        if self.project_path:
            self.template_display.set('工程: ' + ui_theme.middle_ellipsis(self.project_path.name, 26))
        else:
            self.template_display.set('通用排版')

    def _refresh_dirty_state(self):
        dirty = self.changed()
        if dirty:
            self.dirty_badge.set('未保存')
            if not self.dirty_label.winfo_ismapped():
                self.dirty_label.pack(side='left', padx=(ui_theme.px(self.root, 8), 0))
        else:
            self.dirty_badge.set('')
            if self.dirty_label.winfo_ismapped():
                self.dirty_label.pack_forget()
        self.restore_btn.configure(state='normal' if self.original else 'disabled')

    def row(self):
        line = ttk.Frame(self.panel)
        line.pack(fill='x', pady=ui_theme.px(self.root, 4))
        return line

    def selector(self, parent, name, length):
        ttk.Label(parent, text=name, style='SurfaceMuted.TLabel').pack(side='left')
        box = ttk.Combobox(parent, state='readonly', values=[DEFAULT], width=length)
        box.current(0)
        box.pack(side='left', padx=(ui_theme.px(self.root, 5), ui_theme.px(self.root, 12)))
        box.bind('<<ComboboxSelected>>', self.schedule)
        return box

    def text(self):
        return self.edit.get('1.0', 'end-1c')

    def changed(self):
        return self.text() != self.saved

    def close(self):
        if not self.changed() or messagebox.askyesno('退出', '放弃未保存的编辑并退出？', parent=self.root):
            self.root.destroy()

    def change(self, new, msg):
        if not self.path and not self.original:
            self.original = self.text()
        if self.text() != new:
            self.edit.edit_separator()
            self.edit.replace('1.0', 'end-1c', new)
            self.edit.edit_separator()
        self.set_status(msg, 'ok')
        self._refresh_dirty_state()
        self.gutter.schedule()
        self.schedule()

    def modified(self, event):
        if self.edit.edit_modified():
            self.edit.edit_modified(False)
            self._refresh_dirty_state()
            self.gutter.schedule()
            self.schedule()

    def schedule(self, *_):
        if self.timer:
            self.root.after_cancel(self.timer)
        self.timer = self.root.after(240, self.check)

    def undo(self):
        try:
            self.edit.edit_undo()
            self.set_status('已撤销上一步', 'info')
            self._refresh_dirty_state()
            self.gutter.schedule()
        except tk.TclError:
            self.set_status('已经回到最初版本', 'warn')

    def restore(self):
        if self.original:
            self.change(self.original, '已恢复原文')

    def folder(self):
        return self.path.parent if self.path else Path(__file__).resolve().parent.parent

    def drop(self, event):
        paths = self.root.tk.splitlist(event.data)
        if not paths:
            return REFUSE_DROP
        self.root.after_idle(self.import_paths, paths)
        return COPY

    def import_paths(self, paths):
        paths = [Path(name) for name in paths]
        if len(paths) == 1:
            return self.open_file(paths[0])
        files = [path for path in paths if path.suffix.lower() in lyric_files.EXTENSIONS]
        if not files:
            raise ValueError('请拖入 LRC、TXT、SRT、VTT、ASS 或 SSA 文件。')
        if len(files) == 1:
            return self.open_file(files[0])

        p = lambda v: ui_theme.px(self.root, v)
        window = tk.Toplevel(self.root)
        ui_theme.setup_toplevel(window, '选择一份歌词打开', parent=self.root, target_w=760, target_h=420, min_w=540, min_h=300, modal=True)

        body = ttk.Frame(window, padding=p(16))
        body.pack(fill='both', expand=True)
        ttk.Label(body, text='检测到多份歌词文件，请选择要打开的一首', style='DialogTitle.TLabel').pack(anchor='w')
        ttk.Label(body, text='双击或按 Enter 打开所选文件；下方可查看完整路径。', style='Note.TLabel').pack(anchor='w', pady=(p(3), p(10)))

        list_box = ui_theme.FocusBox(body)
        list_box.pack(fill='both', expand=True)
        list_box.rowconfigure(0, weight=1)
        list_box.columnconfigure(0, weight=1)

        choices = tk.Listbox(list_box, height=min(14, max(6, len(files))), exportselection=False)
        ui_theme.style_listbox(choices, font_spec=ui_theme.jp_font(window, 10))
        list_box.attach(choices)

        sy = ttk.Scrollbar(list_box, orient='vertical', command=choices.yview)
        sy.grid(row=0, column=1, sticky='ns')
        sx = ttk.Scrollbar(list_box, orient='horizontal', command=choices.xview)
        sx.grid(row=1, column=0, sticky='ew')
        choices.configure(yscrollcommand=sy.set, xscrollcommand=sx.set)
        choices.grid(row=0, column=0, sticky='nsew', padx=p(4), pady=p(4))

        for file in files:
            choices.insert('end', str(file))
        choices.selection_set(0)

        preview_var = tk.StringVar(window, value=str(files[0]))
        preview = ttk.Label(body, textvariable=preview_var, style='InfoBar.TLabel', padding=(p(8), p(6)))
        preview.pack(fill='x', pady=(p(8), 0))
        ui_theme.bind_dynamic_wrap(preview, body, pad=36, minimum=240)

        def on_pick(_event=None):
            if choices.curselection():
                preview_var.set(str(files[choices.curselection()[0]]))

        def select(_event=None):
            if choices.curselection():
                path = files[choices.curselection()[0]]
                window.destroy()
                self.open_file(path)

        footer = ttk.Frame(body)
        footer.pack(fill='x', pady=(p(12), 0))
        button(footer, '打开所选歌词', select, primary=True).pack(side='right')
        button(footer, '取消', window.destroy).pack(side='right', padx=(0, p(8)))

        choices.bind('<<ListboxSelect>>', on_pick)
        choices.bind('<Double-1>', select)
        choices.bind('<Return>', select)
        window.bind('<Escape>', lambda _e: window.destroy())
        choices.focus_set()

    def open_file(self, path=None):
        path = path or filedialog.askopenfilename(
            title='打开歌词', filetypes=lyric_files.FILTERS, **lyric_files.picker_options()
        )
        if not path:
            return
        path = Path(path).resolve()
        if not path.is_file() or path.suffix.lower() not in lyric_files.EXTENSIONS:
            raise ValueError('请打开 LRC、TXT、SRT、VTT、ASS 或 SSA 文件。')
        raw, enc = lyrics.read_text(path)
        text = ruby_positions.with_reference(path, lyric_files.normalize(raw, path.suffix))
        if self.changed() and not messagebox.askyesno('切换歌词', '放弃当前未保存的编辑？', parent=self.root):
            return
        self.path = path
        self.source_text = raw
        self.original = self.saved = text
        self.filename.set(self.path.name)
        if self.context is not None:
            self.context.update(lyrics_file=str(self.path))
        self._refresh_path_display()
        self.change(text, f'已读取 {enc} 歌词，另存时附带原文和时间轴。')
        self.edit.edit_reset()
        self.edit.mark_set('insert', '1.0')
        self.edit.yview_moveto(0)
        self.edit.xview_moveto(0)
        self.gutter.schedule()
        if path.suffix.lower() not in ('.lrc', '.txt'):
            self.set_status('字幕已转换为 LRC，多行字幕共用原时间段。另存时附带原文。', 'ok')
        try:
            lyric_files.save_preferences(lyrics_folder=str(path.parent))
        except OSError as error:
            self.set_status('歌词已打开，目录记忆写入失败 ' + str(error), 'warn')
        candidates = list(self.folder().glob('*.n3proj'))
        if len(candidates) == 1:
            self.open_project(candidates[0])
        elif self.project_path and self.project_path.parent != self.folder():
            self.project_path = self.project = None
            self.template.set('通用排版')
            self._refresh_path_display()
            for box in (self.style, self.layout):
                box.configure(values=[DEFAULT])
                box.current(0)

    def open_project(self, path=None):
        path = path or filedialog.askopenfilename(initialdir=self.folder(), filetypes=[('NicoKara', '*.n3proj')])
        if not path:
            return
        project = load_project(Path(path))
        style, layout = primary(project)
        self.project_path = Path(path)
        self.project = project
        if self.context is not None:
            self.context.update(nicokara_project=str(self.project_path.resolve()))
        self.template.set(self.project_path.name)
        self._refresh_path_display()
        for box, key, idx in [(self.style, 'LyricsFonts', style), (self.layout, 'LyricsLayouts', layout)]:
            box.configure(values=[s['SettingsName'] for s in project[key]])
            box.current(idx)
        for key, source, default in [('画宽', 'BackgroundWidth', 1920), ('画高', 'BackgroundHeight', 1080)]:
            self.fields[key].set(str(project['SourceInfo'].get(source) or default))
        for key in ('字号', '左右边距'):
            self.fields[key].set(DEFAULT)
        self.schedule()

    def _mark_field_errors(self, bad_keys):
        for key, entry in self.field_entries.items():
            entry.configure(style='Error.TEntry' if key in bad_keys else 'TEntry')

    def _invalid_field_keys(self):
        bad = set()
        parsed = {}
        for key, var in self.fields.items():
            s = var.get().strip()
            if key in ('字号', '左右边距') and s in ('', DEFAULT):
                parsed[key] = None
                continue
            if not s.isdigit():
                bad.add(key)
            else:
                parsed[key] = int(s)
        if not bad:
            w, h, size, pad, reserve = [parsed[k] for k in self.fields]
            if not (160 <= w <= 16384):
                bad.add('画宽')
            if not (90 <= h <= 16384):
                bad.add('画高')
            if size is not None and not (1 <= size <= 1000):
                bad.add('字号')
            if (pad or 0) * 2 >= w:
                bad.add('左右边距')
            if not (0 <= reserve <= 50):
                bad.add('预留 %')
        return bad

    def metrics(self):
        def number(key):
            s = self.fields[key].get().strip()
            if key in ('字号', '左右边距') and s in ('', DEFAULT):
                return None
            if not s.isdigit():
                raise ValueError('请检查' + key)
            return int(s)
        w, h, size, pad, reserve = [number(key) for key in self.fields]
        if not (160 <= w <= 16384 and 90 <= h <= 16384 and (size is None or 1 <= size <= 1000) and
                (pad or 0) * 2 < w and 0 <= reserve <= 50):
            raise ValueError('检查画幅、字号、边距和预留比例（0～50%）。')
        layout = Layout(self.project, self.style.current(), self.layout.current(), w, h, pad, size, reserve / 100)
        if layout.limit < 1:
            raise ValueError('边距过大，请减小边距。')
        return layout

    def check(self):
        self.timer = None
        try:
            metrics = self.metrics()
            self._mark_field_errors(set())
            text = self.text()
            readings = lyrics.ruby_map(text)
            self.table.delete(*self.table.get_children())
            for tag in ('metadata', 'overflow'):
                self.edit.tag_remove(tag, '1.0', 'end')
            excess = 0
            lyric_count = 0
            overflow_lines = set()
            max_chars = 0
            lines = text.split('\n')
            for idx, line in enumerate(lines, 1):
                s = lyrics.plain(line)
                if not s.strip() or line.startswith('@') or lyrics.META.fullmatch(s):
                    self.edit.tag_add('metadata', f'{idx}.0', f'{idx}.end')
                    continue
                lyric_count += 1
                max_chars = max(max_chars, len(s))
                width = metrics.width(s, readings)
                over = width > metrics.limit
                if over:
                    self.edit.tag_add('overflow', f'{idx}.0', f'{idx}.end')
                    overflow_lines.add(idx)
                    excess += 1
                tags = ('over',) if over else (('odd',) if lyric_count % 2 == 0 else ())
                self.table.insert('', 'end', iid=str(idx), values=(idx, round(width), s), tags=tags)

            avail_text = max(ui_theme.px(self.root, 240), self.table.winfo_width() - ui_theme.px(self.root, 130))
            col_w = max(avail_text, min(ui_theme.px(self.root, max_chars * 13 + 32), ui_theme.px(self.root, 960)))
            self.table.column('text', width=col_w, minwidth=ui_theme.px(self.root, 120))
            self.gutter.set_overflow(overflow_lines)
            self.line_badge.set(f'正文 {lyric_count} 行 / 共 {len(lines) if text else 0} 行')
            if lyric_count == 0:
                self.over_badge.set('暂无歌词')
                self.over_pill.configure(style='PillMuted.TLabel')
            elif excess > 0:
                self.over_badge.set(f'超宽 {excess} 行')
                self.over_pill.configure(style='PillErr.TLabel')
            else:
                self.over_badge.set('全部适配')
                self.over_pill.configure(style='PillOk.TLabel')

            self.info_bar.configure(style='Subtle.TFrame')
            self.info_dot.configure(
                style='Subtle.TLabel',
                image=ui_theme.icon(self.root, 'dot_warn' if excess else 'dot_ok', 'dot'),
            )
            self.info_label.configure(style='InfoBar.TLabel')
            self.info.set(
                f'可用宽度 {metrics.limit:.0f} px  ·  超宽 {excess} 行  ·  {metrics.description}  '
                + ' '.join(metrics.warnings[:2])
            )
        except Exception as e:
            bad = self._invalid_field_keys()
            if not bad and '边距' in str(e):
                bad.add('左右边距')
            self._mark_field_errors(bad)
            self.info_bar.configure(style='ErrorBar.TFrame')
            self.info_dot.configure(style='InfoErr.TLabel', image=ui_theme.icon(self.root, 'dot_err', 'dot'))
            self.info_label.configure(style='InfoErr.TLabel')
            self.over_badge.set('参数错误')
            self.over_pill.configure(style='PillErr.TLabel')
            self.info.set('参数异常：' + str(e))

    def jump(self, event):
        idx = self.table.identify_row(event.y)
        if idx:
            self.edit.see(idx + '.0')
            self.edit.mark_set('insert', idx + '.0')
            self.edit.focus_set()
            self.gutter.schedule()

    def filter(self):
        names = [key for key, state in self.ruby.items() if state.get()]
        result = lyrics.filter_ruby(self.text(), names)
        n = self.text().count('\n') - result.count('\n')
        self.change(result, f'已移除 {n} 条 @Ruby 注音规则。')

    def annotate(self):
        import reading_dialog
        return reading_dialog.show(self)

    def audio(self):
        import audio_dialog
        def _sync(src, out_dir, imported_only):
            if self.context is None:
                return
            updates = {}
            if src and not imported_only:
                updates['source_audio'] = str(Path(src).resolve())
            inst = Path(out_dir) / 'instrumental.wav'
            voc = Path(out_dir) / 'vocals.wav'
            if inst.is_file():
                updates['instrumental_audio'] = str(inst.resolve())
            if voc.is_file():
                updates['vocals_audio'] = str(voc.resolve())
            if updates:
                self.context.update(**updates)
        return audio_dialog.show(self, on_complete=_sync if self.context is not None else None)

    def open_mad(self):
        if self.shell is not None:
            self.shell.go_to('mad')
            return
        mad_dir = Path(__file__).resolve().parent / 'mad'
        script = mad_dir / 'launch.cmd'
        if not script.is_file():
            self.set_status('背景剪辑模块尚未就绪', 'warn')
            messagebox.showinfo('背景剪辑', '背景剪辑模块尚未就绪', parent=self.root)
            return
        comspec = os.environ.get('COMSPEC') or 'cmd.exe'
        subprocess.Popen([comspec, '/c', 'launch.cmd'], cwd=str(mad_dir))
        self.set_status('已启动背景剪辑模块。', 'info')

    def wrap(self):
        metrics = self.metrics()
        result, warnings = lyrics.wrap(self.text(), metrics)
        n = result.count('\n') - self.text().count('\n')
        self.change(result, f'新增 {n} 个换行，按 Ctrl+Z 可撤销。')
        if warnings:
            messagebox.showwarning('以下行需要检查', '\n'.join(warnings[:12]), parent=self.root)

    def clean(self):
        rows = self.text().split('\n')
        if not any(rows):
            return
        p = lambda v: ui_theme.px(self.root, v)
        window = tk.Toplevel(self.root)
        ui_theme.setup_toplevel(
            window,
            '清理杂项  ·  选中要移除的整行',
            parent=self.root,
            target_w=860,
            target_h=560,
            min_w=640,
            min_h=400,
            modal=True,
        )

        body = ttk.Frame(window, padding=p(14))
        body.pack(fill='both', expand=True)

        ttk.Label(body, text='清理杂项行', style='DialogTitle.TLabel').pack(anchor='w')
        ttk.Label(
            body,
            text='默认选中标签、广告、段落标记与空时间行。单击行或按空格切换选中状态，也可按关键词筛选。',
            style='Note.TLabel',
        ).pack(anchor='w', pady=(p(2), p(10)))

        controls = ttk.Frame(body)
        controls.pack(fill='x', pady=(0, p(8)))
        ttk.Label(controls, text='筛选关键词', style='TLabel').pack(side='left', padx=(0, p(6)))
        query = tk.StringVar(window)
        search_entry = ttk.Entry(controls, textvariable=query, width=28)
        search_entry.pack(side='left')

        items = [
            (i, lyrics.classify(row), row)
            for i, row in enumerate(rows)
            if row.strip() and not lyrics.RUBY.match(row) and not row.startswith(ruby_positions.LOCAL)
        ]
        chosen = {i for i, kind, _ in items if kind and not kind.startswith(('署名', '原始注音'))}
        count = tk.StringVar(window)

        table_box = ui_theme.FocusBox(body)
        table_box.pack(fill='both', expand=True)
        table_box.rowconfigure(0, weight=1)
        table_box.columnconfigure(0, weight=1)

        view = ttk.Treeview(table_box, columns=('pick', 'num', 'category', 'line'), show='headings')
        for key, title, width, anchor in [
            ('pick', '移除', p(54), 'center'),
            ('num', '原行', p(58), 'e'),
            ('category', '类型', p(132), 'w'),
            ('line', '内容', p(500), 'w'),
        ]:
            view.heading(key, text=title, anchor=anchor)
            view.column(key, width=width, minwidth=p(44), stretch=key == 'line', anchor=anchor)
        view.tag_configure('picked', background=ui_theme.ERROR_BG, foreground=ui_theme.ERROR_FG)
        view.tag_configure('odd', background=ui_theme.BG_TINT)
        table_box.attach(view)

        scroll_y = ttk.Scrollbar(table_box, orient='vertical', command=view.yview)
        scroll_y.grid(row=0, column=1, sticky='ns')
        scroll_x = ttk.Scrollbar(table_box, orient='horizontal', command=view.xview)
        scroll_x.grid(row=1, column=0, sticky='ew')
        view.configure(yscrollcommand=scroll_y.set, xscrollcommand=scroll_x.set)
        view.grid(row=0, column=0, sticky='nsew')

        def update_count():
            count.set(f'已选 {len(chosen)} / {len(items)} 行')

        def draw(*_args):
            view.delete(*view.get_children())
            q = query.get().casefold()
            shown = 0
            for i, kind, row in items:
                if q in lyrics.plain(row).casefold() or q in row.casefold():
                    shown += 1
                    is_picked = i in chosen
                    tags = ('picked',) if is_picked else (('odd',) if shown % 2 == 0 else ())
                    view.insert('', 'end', iid=str(i), values=('✓' if is_picked else '', i + 1, kind or '其他', row[:220]), tags=tags)
            update_count()

        def flip_row(row_id):
            if not row_id:
                return
            idx = int(row_id)
            chosen.symmetric_difference_update({idx})
            is_picked = idx in chosen
            view.set(row_id, 'pick', '✓' if is_picked else '')
            view.item(row_id, tags=('picked',) if is_picked else ())
            update_count()

        def toggle(event):
            flip_row(view.identify_row(event.y))

        def toggle_key(_event=None):
            for row_id in view.selection():
                flip_row(row_id)
            return 'break'

        def apply():
            result = '\n'.join(row for i, row in enumerate(rows) if i not in chosen)
            self.change(result, f'已清理 {len(chosen)} 行。')
            window.destroy()

        def select_visible():
            chosen.update(map(int, view.get_children()))
            draw()

        query.trace_add('write', draw)
        button(controls, '清空搜索', lambda: query.set(''), style='Compact.TButton').pack(side='left', padx=(p(6), 0))
        button(controls, '选中搜索结果', select_visible, style='Compact.TButton').pack(side='left', padx=(p(6), 0))
        button(controls, '全部取消', lambda: (chosen.clear(), draw()), style='Compact.TButton').pack(side='left', padx=(p(6), 0))
        ttk.Label(controls, textvariable=count, style='PillWarn.TLabel').pack(side='right')

        footer = ttk.Frame(body)
        footer.pack(fill='x', pady=(p(12), 0))
        button(footer, '移除选中行', apply, primary=True).pack(side='right')
        button(footer, '取消', window.destroy).pack(side='right', padx=(0, p(8)))

        view.bind('<ButtonRelease-1>', toggle)
        view.bind('<space>', toggle_key)
        window.bind('<Escape>', lambda _e: window.destroy())
        draw()
        search_entry.focus_set()

    def save(self, pure=False):
        text = self.text()
        if not text.strip():
            raise ValueError('请先打开或粘贴歌词。')
        if pure:
            text = lyrics.pure_text(text)
            if not text.strip():
                raise ValueError('没有可导出的歌词正文。')
        input_is_txt = not self.path or self.path.suffix.lower() == '.txt'
        has_rules = any(lyrics.RUBY.match(s) for s in text.splitlines())
        suffix = '.txt' if pure or (input_is_txt and not has_rules and not lyrics.TAG.search(text)) else '.lrc'
        name = (self.path.stem if self.path else '歌词') + (' - 打轴正文' if pure else ' - 编辑稿') + suffix
        target = filedialog.asksaveasfilename(
            initialdir=self.folder(),
            initialfile=name,
            defaultextension=suffix,
            confirmoverwrite=False,
            filetypes=[('歌词', '*.lrc *.txt')],
        )
        if target:
            if Path(target).suffix.lower() not in ('.lrc', '.txt'):
                raise ValueError('编辑稿可另存为 LRC 或 TXT。')
            path = lyrics.save_copy(target, text, self.original or self.text(), self.source_text or None, self.text())
            if not pure:
                self.saved = text
                self._refresh_dirty_state()
                if self.context is not None:
                    self.context.update(lyrics_file=str(path.resolve()))
            self.set_status('已保存 ' + path.name + ' 和原文时间轴参考。', 'ok')
            return path

    def send(self):
        detected_path = self.context.tool_path('rhythmica_lyrics') if self.context else ''
        if not detected_path:
            import workflow_state as ws
            spec = next((s for s in ws.TOOL_SPECS if s.key == 'rhythmica_lyrics'), None)
            if spec is not None:
                detected_path = ws.detect_tool_path(spec)
        detected = Path(detected_path) if detected_path else None
        executable = detected if (detected and detected.is_file()) else filedialog.askopenfilename(
            title='选择 RhythmicaLyrics.exe', filetypes=[('RhythmicaLyrics', 'RhythmicaLyrics.exe')]
        )
        if not executable:
            return
        if self.context is not None:
            self.context.set_tool_path('rhythmica_lyrics', str(executable))
        audio = filedialog.askopenfilename(
            initialdir=self.folder(),
            title='选择要打轴的歌曲',
            filetypes=[('音频', '*.mp3 *.wav *.flac *.ogg *.m4a'), ('全部', '*.*')],
        )
        if not audio:
            return
        path = self.save(pure=True)
        if path:
            subprocess.Popen(
                [str(executable), '/songfile', audio, '/lyricsfile', str(path), '/autocheck'],
                cwd=Path(executable).parent,
            )
            self.set_status('已请求 RhythmicaLyrics 打开纯歌词并自动检查。', 'ok')

    def edit_styles(self):
        import styles
        styles.show_dialog(self.root, self.project_path)

    def edit_cue(self):
        import cue
        cue.show_dialog(self.root)


def run_legacy_lyrics(files=None):
    ui_theme.enable_dpi_awareness()
    root = TkinterDnD.Tk()

    def error(kind, value, tb):
        traceback.print_exception(kind, value, tb)
        messagebox.showerror('操作提示', str(value), parent=root)

    root.report_callback_exception = error
    editor = Editor(root)
    if files:
        root.after(50, lambda: editor.import_paths(files))
    root.mainloop()


def run():
    if '--legacy-lyrics' in sys.argv:
        files = [a for a in sys.argv[1:] if a != '--legacy-lyrics']
        return run_legacy_lyrics(files)
    if '--legacy-ui' in sys.argv:
        args = [a for a in sys.argv[1:] if a != '--legacy-ui']
        import studio_shell
        return studio_shell.run(args)
    try:
        from qt_ui import shell as qt_shell
        return qt_shell.run(sys.argv[1:])
    except Exception:
        import studio_shell
        return studio_shell.run(sys.argv[1:])


if __name__ == '__main__':
    run()
