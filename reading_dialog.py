"""Furigana proofreader with an editable occurrence-level canvas."""
import re
import tkinter as tk
from tkinter import ttk, messagebox, font, filedialog
import webbrowser

import lyric_files
import lyrics
import readings
import ruby_positions as positions
import proof_dialog
import ui_theme

INK = ui_theme.INK_PRIMARY
TEAL = ui_theme.SUCCESS_FG
AMBER = ui_theme.WARN_FG


class Proofreader:
    def __init__(self, editor):
        self.editor = editor
        self.source = editor.text()
        self.window = win = tk.Toplevel(editor.root)
        ui_theme.setup_toplevel(
            win,
            '注音校对  ·  ' + editor.filename.get(),
            parent=editor.root,
            target_w=1260,
            target_h=820,
            min_w=920,
            min_h=580,
            modal=True,
        )
        win.columnconfigure(0, weight=1)
        win.rowconfigure(2, weight=1)

        p = lambda v: ui_theme.px(win, v)

        self.mode = tk.StringVar(win, value='kana')
        self.filter = tk.BooleanVar(win, value=True)
        self.selected = None
        self.changes = {}
        self.checked = set()
        self.findings = {}
        self.origins = {}
        self.audio_times = {}
        self.audio_source = None
        self.current_mode = 'kana'
        self.dictionary = lyric_files.load_preferences().get('dictionary', {})
        self.words = []
        self.boxes = {}
        self.size_timer = None
        self.extent = 1
        self.note = tk.StringVar(win)
        self.target = tk.StringVar(win, value='点击左侧待核对项，或直接点击右侧正文 / 上方注音')
        self.value = tk.StringVar(win)
        self.title = tk.StringVar(win)

        self._body_pt = 16
        self._ruby_pt = 10
        jp_fam = ui_theme.jp_family(win)
        self.bodyfont = font.Font(win, family=jp_fam, size=self._body_pt)
        self.rubyfont = font.Font(win, family=jp_fam, size=self._ruby_pt)
        self.numfont = font.Font(win, font=ui_theme.mono_font(win, 9))
        self.zoom_var = tk.StringVar(win, value='100%')

        # --- 1. Top Toolbar (Pure White Surface + 1px bottom hairline) ---
        head = ttk.Frame(win, style='Surface.TFrame', padding=(p(14), p(8)))
        head.grid(row=0, column=0, sticky='ew')

        ttk.Label(head, text='注音格式', style='SurfaceMuted.TLabel').pack(side='left', padx=(0, p(6)))
        for name, mode in [('平假名', 'kana'), ('罗马音（赫本式）', 'romaji')]:
            ttk.Radiobutton(
                head, text=name, variable=self.mode, value=mode, command=self.refresh, style='Surface.TRadiobutton'
            ).pack(side='left', padx=(0, p(10)))

        ttk.Frame(head, style='Divider.TFrame', width=1, height=p(18)).pack(side='left', padx=(p(2), p(10)))
        ttk.Checkbutton(
            head,
            text='应用主窗口的注音过滤',
            variable=self.filter,
            command=self.refresh,
            style='Surface.TCheckbutton',
        ).pack(side='left')

        ttk.Frame(head, style='Divider.TFrame', width=1, height=p(18)).pack(side='left', padx=(p(10), p(10)))
        ttk.Label(head, text='显示缩放', style='SurfaceMuted.TLabel').pack(side='left', padx=(0, p(5)))
        ttk.Button(head, text='A-', width=3, style='Compact.TButton', command=lambda: self._zoom(-1)).pack(side='left')
        ttk.Label(head, textvariable=self.zoom_var, style='SurfacePath.TLabel', width=5, anchor='center').pack(
            side='left', padx=p(2)
        )
        ttk.Button(head, text='A+', width=3, style='Compact.TButton', command=lambda: self._zoom(1)).pack(side='left')

        ttk.Button(head, text='个人词典…', style='Compact.TButton', command=self.edit_dictionary).pack(side='right')
        ttk.Button(head, text='载入打轴前注音…', style='Compact.TButton', command=self.relink).pack(
            side='right', padx=(0, p(6))
        )

        ttk.Frame(win, style='Divider.TFrame', height=1).grid(row=1, column=0, sticky='ew')

        # --- 2. Main Resizable Split Workspace ---
        body = ttk.Frame(win, style='TFrame', padding=(p(14), p(10), p(14), p(8)))
        body.grid(row=2, column=0, sticky='nsew')
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        split = ttk.Panedwindow(body, orient='horizontal')
        split.grid(row=0, column=0, sticky='nsew')

        left = ttk.Frame(split, style='TFrame', width=p(350))
        right = ttk.Frame(split, style='TFrame')
        split.add(left, weight=0)
        split.add(right, weight=1)

        # Left Pane: Pending Queue + Occurrence Inspector
        left.columnconfigure(0, weight=1)
        left.rowconfigure(1, weight=1)

        left_head = ttk.Frame(left, style='TFrame')
        left_head.grid(row=0, column=0, sticky='ew', pady=(0, p(6)))
        ttk.Label(left_head, text='待核对列表', style='Section.TLabel').pack(side='left')
        self.pending_pill = ttk.Label(left_head, textvariable=self.title, style='PillWarn.TLabel')
        self.pending_pill.pack(side='right')

        queue_box = ui_theme.FocusBox(left)
        queue_box.grid(row=1, column=0, sticky='nsew')
        queue_box.columnconfigure(0, weight=1)
        queue_box.rowconfigure(0, weight=1)

        self.queue = ttk.Treeview(queue_box, show='headings', columns=('row', 'text', 'reading'), selectmode='browse')
        for col, name, width, anchor in [
            ('row', '行', p(42), 'e'),
            ('text', '正文', p(122), 'w'),
            ('reading', '当前读音', p(132), 'w'),
        ]:
            self.queue.heading(col, text=name, anchor=anchor)
            self.queue.column(col, width=width, minwidth=p(36), stretch=col != 'row', anchor=anchor)
        self.queue.tag_configure('odd', background=ui_theme.BG_TINT)
        self.queue.grid(row=0, column=0, sticky='nsew')
        queue_box.attach(self.queue)

        sb = ttk.Scrollbar(queue_box, orient='vertical', command=self.queue.yview)
        sb.grid(row=0, column=1, sticky='ns')
        self.queue.configure(yscrollcommand=sb.set)
        self.queue.bind('<<TreeviewSelect>>', self.pick_queue)
        self.queue.bind('<Double-1>', lambda event: self.focus_entry())

        # Occurrence Inspector Panel (crisp white surface with 1px border, no nested card clutter)
        detail_wrap = tk.Frame(
            left,
            bg=ui_theme.BG_SURFACE,
            highlightthickness=1,
            highlightbackground=ui_theme.BORDER,
            bd=0,
        )
        detail_wrap.grid(row=2, column=0, sticky='ew', pady=(p(10), 0))

        detail = ttk.Frame(detail_wrap, style='Surface.TFrame', padding=p(11))
        detail.pack(fill='x')

        self.target_label = ttk.Label(detail, textvariable=self.target, style='Surface.TLabel', justify='left')
        self.target_label.pack(anchor='w', fill='x')
        ui_theme.bind_dynamic_wrap(self.target_label, detail, pad=20, minimum=220)

        links = ttk.Frame(detail, style='Surface.TFrame')
        links.pack(fill='x', pady=(p(8), 0))
        self.adopt = ttk.Button(links, text='采用候选', state='disabled', style='Compact.TButton', command=self.take_candidate)
        self.adopt.pack(side='left')
        self.play = ttk.Button(
            links, text='试听片段', state='disabled', style='Compact.TButton', command=lambda: proof_dialog.audition(self)
        )
        self.play.pack(side='left', padx=p(5))
        self.link = ttk.Button(links, text='查看来源', state='disabled', style='Compact.TButton', command=self.open_source)
        self.link.pack(side='left')

        ttk.Label(detail, text='当前读音（Enter 确认 / Esc 撤回）', style='SurfaceMuted.TLabel').pack(
            anchor='w', pady=(p(9), p(3))
        )
        self.entry = ttk.Entry(detail, textvariable=self.value, style='Ruby.TEntry')
        self.entry.pack(fill='x')
        self.value.trace_add('write', self._clear_entry_error)
        self.entry.bind('<Return>', lambda event: self.correct())
        self.entry.bind('<Escape>', lambda event: self.revert())

        buttons = ttk.Frame(detail, style='Surface.TFrame')
        buttons.pack(fill='x', pady=(p(9), 0))
        self.apply_word_btn = ttk.Button(buttons, text='只改此处', style='Accent.TButton', command=self.correct)
        self.apply_word_btn.pack(side='left')
        self.confirm_btn = ttk.Button(buttons, text='确认读音', style='Compact.TButton', command=self.confirm)
        self.confirm_btn.pack(side='left', padx=p(5))
        self.revert_btn = ttk.Button(buttons, text='撤回此处', style='Compact.TButton', command=self.revert)
        self.revert_btn.pack(side='left')

        # Right Pane: Full-Text Furigana Canvas
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)

        tools = ttk.Frame(right, style='TFrame')
        tools.grid(row=0, column=0, sticky='ew', pady=(0, p(6)))
        ttk.Label(tools, text='全文校对', style='Section.TLabel').pack(side='left')
        ttk.Label(tools, text='点击任意正文或上方注音即可单独修正', style='Note.TLabel').pack(
            side='left', padx=(p(8), 0)
        )
        ttk.Button(
            tools, text='听音核对…', style='Soft.TButton', command=lambda: proof_dialog.audio(self)
        ).pack(side='right')
        ttk.Button(
            tools, text='联网核对人名…', style='Compact.TButton', command=lambda: proof_dialog.names(self)
        ).pack(side='right', padx=(0, p(6)))

        self.canvas_box = ui_theme.FocusBox(right)
        self.canvas_box.grid(row=1, column=0, sticky='nsew')
        self.canvas_box.columnconfigure(0, weight=1)
        self.canvas_box.rowconfigure(0, weight=1)

        self.canvas = tk.Canvas(
            self.canvas_box,
            background=ui_theme.BG_SURFACE,
            highlightthickness=0,
            bd=0,
            width=p(520),
            height=p(360),
            takefocus=1,
        )
        self.canvas_box.attach(self.canvas)

        bar_y = ttk.Scrollbar(self.canvas_box, orient='vertical', command=self.canvas.yview)
        bar_y.grid(row=0, column=1, sticky='ns')
        bar_x = ttk.Scrollbar(self.canvas_box, orient='horizontal', command=self.canvas.xview)
        bar_x.grid(row=1, column=0, sticky='ew')
        self.canvas.configure(yscrollcommand=bar_y.set, xscrollcommand=bar_x.set, yscrollincrement=p(22))
        self.canvas.grid(row=0, column=0, sticky='nsew')

        self.canvas.bind('<Configure>', self.resize)
        self.canvas.bind('<Button-1>', self.click)
        self.canvas.bind('<Motion>', self._on_motion)
        self.canvas.bind('<Leave>', lambda _e: self.canvas.configure(cursor=''))
        self.canvas.bind('<MouseWheel>', self._on_wheel)
        self.canvas.bind('<Shift-MouseWheel>', self._on_shift_wheel)

        # --- 3. Bottom Footer (Legend + Status + Primary Apply) ---
        ttk.Frame(win, style='Divider.TFrame', height=1).grid(row=3, column=0, sticky='ew')
        bottom = ttk.Frame(win, style='Surface.TFrame', padding=(p(14), p(8)))
        bottom.grid(row=4, column=0, sticky='ew')

        actions = ttk.Frame(bottom, style='Surface.TFrame')
        actions.pack(side='right', padx=(p(12), 0))
        ttk.Button(actions, text='校对提示', command=self.show_warnings).pack(side='left', padx=(0, p(6)))
        ttk.Button(actions, text='取消', command=win.destroy).pack(side='left', padx=(0, p(6)))
        ttk.Button(actions, text='应用到编辑稿', style='Accent.TButton', command=self.apply).pack(side='left')

        note_host = ttk.Frame(bottom, style='Surface.TFrame')
        note_host.pack(side='left', fill='x', expand=True)
        ttk.Label(note_host, image=ui_theme.icon(win, 'dot_warn', 'dot'), style='Surface.TLabel').pack(side='left')
        ttk.Label(note_host, text='待核对', style='SurfaceMuted.TLabel').pack(side='left', padx=(p(3), p(9)))
        ttk.Label(note_host, image=ui_theme.icon(win, 'dot_ok', 'dot'), style='Surface.TLabel').pack(side='left')
        ttk.Label(note_host, text='已修改', style='SurfaceMuted.TLabel').pack(side='left', padx=(p(3), p(9)))
        ttk.Label(note_host, image=ui_theme.icon(win, 'dot_info', 'dot'), style='Surface.TLabel').pack(side='left')
        ttk.Label(note_host, text='当前选中', style='SurfaceMuted.TLabel').pack(side='left', padx=(p(3), p(12)))
        ttk.Frame(note_host, style='Divider.TFrame', width=1, height=p(14)).pack(side='left', padx=(0, p(10)))

        self.note_label = ttk.Label(note_host, textvariable=self.note, style='SurfacePath.TLabel')
        self.note_label.pack(side='left', fill='x', expand=True)
        ui_theme.bind_dynamic_wrap(self.note_label, note_host, pad=220, minimum=180)

        self.refresh()
        win.after(180, self.center_selected)

    def _clear_entry_error(self, *_args):
        try:
            if str(self.entry.cget('style')) == 'RubyError.TEntry':
                self.entry.configure(style='Ruby.TEntry')
        except tk.TclError:
            pass

    def _zoom(self, delta):
        new_body = max(13, min(22, self._body_pt + delta))
        if new_body == self._body_pt:
            return
        self._body_pt = new_body
        self._ruby_pt = max(8, round(new_body * 0.64))
        self.bodyfont.configure(size=self._body_pt)
        self.rubyfont.configure(size=self._ruby_pt)
        self.zoom_var.set(f'{round(self._body_pt * 100 / 16)}%')
        self.draw()
        self.center_selected()

    def _on_wheel(self, event):
        self.canvas.yview_scroll(-int(event.delta / 120) * 3, 'units')

    def _on_shift_wheel(self, event):
        self.canvas.xview_scroll(-int(event.delta / 120) * 3, 'units')

    def _on_motion(self, event):
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        over = any(left <= x < right and top <= y < bottom for left, top, right, bottom in self.boxes.values())
        self.canvas.configure(cursor='hand2' if over else '')

    def center_selected(self):
        if self.selected and self.selected.key in self.boxes:
            top = self.boxes[self.selected.key][1]
            self.canvas.yview_moveto(max(0, top - self.canvas.winfo_height() / 3) / max(1, self.extent))
            self.canvas.xview_moveto(0)

    def refresh(self):
        if not self.commit_entry():
            self.mode.set(self.current_mode)
            return
        self.window.config(cursor='watch')
        self.window.update_idletasks()
        try:
            self.current_mode = self.mode.get()
            base = self.source
            if self.filter.get():
                base = lyrics.filter_ruby(base, [k for k, state in self.editor.ruby.items() if state.get()])
            self.result, self.warnings = readings.annotate(base, self.current_mode, self.dictionary)
            if self.current_mode == 'romaji':
                records = positions.local_entries(self.result)
                for record in records:
                    record['reading'] = readings._romanized_field(record['reading'])
                self.result = positions.attach(positions.unpack(self.result), records)
            self.lines, self.words = positions.index_text(self.result, self.warnings)
            self.lookup = {word.key: word for word in self.words}
            self.selected = None
            self.value.set('')
            self.target.set('点击左侧待核对项，或直接点击右侧正文 / 上方注音')
            self.details()
            self.update_queue()
            self.draw()
            if self.pending:
                self.queue.selection_set('0')
                self.select(self.pending[0], True)
        finally:
            self.window.configure(cursor='')

    def reading(self, word):
        text = self.changes.get(word.key, word.reading)
        if self.current_mode == 'romaji' and word.key in self.changes:
            return readings._romanized_field(text)
        return text

    def needs_review(self, w):
        evidence = self.findings.get(w.key)
        flag = not evidence.verified if evidence else w.reason
        return flag and w.key not in self.checked and w.key not in self.changes

    def update_queue(self):
        self.pending = [w for w in self.words if self.needs_review(w)]
        self.title.set(f'待核对 {len(self.pending)} 处' if self.pending else '全部已核对')
        self.pending_pill.configure(style='PillWarn.TLabel' if self.pending else 'PillOk.TLabel')
        self.queue.delete(*self.queue.get_children())
        for i, w in enumerate(self.pending):
            label = w.base
            finding = self.findings.get(w.key)
            if finding and self.origins.get(w.key) == '人名':
                full = finding.note.removeprefix('日语维基百科 · ').split('（')[0].split(' · ')[0]
                if full != w.base:
                    label = f'{full} · {w.base}'
            tags = ('odd',) if i % 2 == 1 else ()
            self.queue.insert('', 'end', iid=str(i), values=(w.row, label, self.reading(w) or '待填写'), tags=tags)
        self.note.set(f'{len(self.lines)} 行歌词  ·  已改 {len(self.changes)} 处  ·  待核对 {len(self.pending)} 处')

    def resize(self, event):
        if self.size_timer:
            self.window.after_cancel(self.size_timer)
        self.size_timer = self.window.after(90, self.draw)

    def draw(self):
        self.size_timer = None
        canvas = self.canvas
        canvas.delete('all')
        self.boxes.clear()
        p = lambda v: ui_theme.px(self.window, v)

        gutter_w = p(48)
        start_x = gutter_w + p(14)
        width = max(canvas.winfo_width() - p(20), p(400))
        right = width
        top = p(16)
        x = start_x
        last = None

        pad_y = p(3)
        ruby_gap = p(3)
        ruby_h = self.rubyfont.metrics('linespace')
        body_h = self.bodyfont.metrics('linespace')
        height = pad_y + ruby_h + ruby_gap + body_h + pad_y

        row_positions = []
        dividers = []

        for w in self.words:
            reading = self.reading(w)
            review = self.needs_review(w)
            modified = w.key in self.changes or (w.local and not review)
            is_chip = bool(reading or review or modified)
            tok_pad_x = p(4) if is_chip else p(1)
            tok_gap_x = p(2) if is_chip else 0

            content_w = max(self.bodyfont.measure(w.base), self.rubyfont.measure(reading))
            size = content_w + tok_pad_x * 2
            first = w.row != last
            if first or (x > start_x and x + size > width):
                if last is not None:
                    top += height + (p(18) if first else p(8))
                x = start_x
                if first:
                    if last is not None:
                        dividers.append(top - p(9))
                    row_positions.append((w.row, top + pad_y + ruby_h + ruby_gap + body_h // 2))
                last = w.row

            if modified:
                color = ui_theme.SUCCESS_FG
                fill = ui_theme.SUCCESS_BG
                outline = ui_theme.SUCCESS_BORDER
            elif review:
                color = ui_theme.WARN_FG
                fill = ui_theme.WARN_BG
                outline = ui_theme.WARN_BORDER
            else:
                color = ui_theme.RUBY_NORMAL
                fill = ui_theme.BG_SURFACE
                outline = ''

            rect = (x, top, x + size, top + height)
            self.boxes[w.key] = rect
            if is_chip:
                canvas.create_rectangle(*rect, fill=fill, outline=outline)
            ruby_text = reading or ('？' if review else '')
            if ruby_text:
                canvas.create_text(
                    x + size / 2,
                    top + pad_y,
                    text=ruby_text,
                    font=self.rubyfont,
                    fill=color,
                    anchor='n',
                )
            canvas.create_text(
                x + size / 2,
                top + pad_y + ruby_h + ruby_gap,
                text=w.base,
                font=self.bodyfont,
                fill=ui_theme.INK_PRIMARY,
                anchor='n',
            )
            x += size + tok_gap_x
            right = max(right, x + p(12))

        self.extent = max(top + height + p(24), canvas.winfo_height())

        # Subtle left line-number gutter band & horizontal lyric-row dividers
        gutter_bg = canvas.create_rectangle(0, 0, gutter_w, self.extent, fill=ui_theme.BG_TINT, outline='')
        gutter_line = canvas.create_line(gutter_w, 0, gutter_w, self.extent, fill=ui_theme.BORDER_SUBTLE)
        canvas.tag_lower(gutter_line)
        canvas.tag_lower(gutter_bg)
        for dy in dividers:
            sep = canvas.create_line(gutter_w + p(8), dy, right - p(8), dy, fill=ui_theme.BORDER_SUBTLE)
            canvas.tag_lower(sep)
        for rnum, ry in row_positions:
            canvas.create_text(
                gutter_w - p(10),
                ry,
                text=str(rnum),
                font=self.numfont,
                fill=ui_theme.INK_MUTED,
                anchor='e',
            )

        canvas.configure(scrollregion=(0, 0, right, self.extent))
        self.highlight()

    def highlight(self):
        self.canvas.delete('current_word')
        if self.selected and self.selected.key in self.boxes:
            x0, y0, x1, y1 = self.boxes[self.selected.key]
            self.canvas.create_rectangle(
                x0 - 1,
                y0 - 1,
                x1 + 1,
                y1 + 1,
                outline=ui_theme.PRIMARY,
                width=max(2, ui_theme.px(self.window, 2)),
                tags='current_word',
            )

    def select(self, word, scroll=False):
        self.selected = word
        self.value.set(self.reading(word))
        self.details()
        self.highlight()
        if scroll:
            self.center_selected()

    def details(self):
        word = self.selected
        key = word.key if word else None
        finding = self.findings.get(key)
        has_word = word is not None
        self.play.configure(state='normal' if key in self.audio_times else 'disabled')
        self.adopt.configure(state='normal' if finding and finding.kana else 'disabled')
        self.link.configure(state='normal' if finding and finding.url else 'disabled')
        edit_state = 'normal' if has_word else 'disabled'
        self.entry.configure(state=edit_state)
        self.apply_word_btn.configure(state=edit_state)
        self.confirm_btn.configure(state=edit_state)
        self.revert_btn.configure(state=edit_state)
        if not word:
            return
        count = f'  ·  第 {word.ordinal}/{word.total} 处' if word.total > 1 else ''
        detail = finding.note if finding else (word.reason or '仅修改此处读音')
        if finding and finding.kana:
            detail += '\n候选读音：' + self.candidate(finding)
        self.target.set(f'第 {word.row} 行  「{word.base}」{count}\n' + detail)

    def candidate(self, finding):
        return readings._romanized_field(finding.kana) if self.current_mode == 'romaji' else finding.kana

    def take_candidate(self):
        finding = self.findings.get(self.selected.key)
        if finding and finding.kana:
            self.changes[self.selected.key] = finding.kana
            self.value.set(self.candidate(finding))
            self.confirm()

    def open_source(self):
        finding = self.findings.get(self.selected.key)
        if finding and finding.url:
            webbrowser.open(finding.url)

    def focus_entry(self):
        self.entry.focus_set()
        self.entry.selection_range(0, 'end')

    def click(self, event):
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        for key, (left, top, right, bottom) in self.boxes.items():
            if left <= x < right and top <= y < bottom:
                if not self.commit_entry():
                    return
                self.queue.selection_remove(*self.queue.selection())
                self.select(self.lookup[key])
                self.focus_entry()
                break

    def pick_queue(self, event):
        items = self.queue.selection()
        if items and self.commit_entry():
            self.select(self.pending[int(items[0])], True)

    def commit_entry(self):
        if not self.selected:
            return True
        reading = self.value.get().strip()
        if re.search(r'[\[\],<>\r\n]', reading):
            self.entry.configure(style='RubyError.TEntry')
            messagebox.showerror('请检查读音', '请填写假名或罗马音，勿包含时间标签、逗号和换行。', parent=self.window)
            self.focus_entry()
            return False
        self._clear_entry_error()
        if reading != self.reading(self.selected):
            self.changes[self.selected.key] = reading
            self.draw()
        return True

    def correct(self):
        self.confirm()

    def confirm(self):
        if not self.selected or not self.commit_entry():
            return
        self.checked.add(self.selected.key)
        self.update_queue()
        self.draw()
        if self.pending:
            self.queue.selection_set('0')
            self.select(self.pending[0], True)
            self.focus_entry()

    def revert(self):
        if self.selected:
            self.changes.pop(self.selected.key, None)
            self.checked.discard(self.selected.key)
            self.value.set(self.reading(self.selected))
            self.update_queue()
            self.draw()

    def relink(self):
        path = filedialog.askopenfilename(
            parent=self.window,
            initialdir=self.editor.folder(),
            title='选择打轴前另存的参考文件',
            filetypes=[('歌词参考', '*.reference.json')],
        )
        if not path:
            return
        try:
            source = positions.relink(self.source, path)
        except (ValueError, OSError, AttributeError) as exc:
            messagebox.showerror('无法载入', str(exc), parent=self.window)
            return
        if not self.commit_entry():
            return
        if self.changes and not messagebox.askyesno('切换注音', '用参考文件替换本窗口尚未应用的修改？', parent=self.window):
            return
        self.source = source
        self.selected = None
        self.changes.clear()
        self.checked.clear()
        self.findings.clear()
        self.origins.clear()
        self.audio_times.clear()
        self.refresh()

    def edit_dictionary(self):
        p = lambda v: ui_theme.px(self.window, v)
        dialog = tk.Toplevel(self.window)
        ui_theme.setup_toplevel(
            dialog, '个人词典', parent=self.window, target_w=520, target_h=440, min_w=400, min_h=320, modal=True
        )

        body = ttk.Frame(dialog, padding=p(16))
        body.pack(fill='both', expand=True)
        ttk.Label(body, text='个人注音词典', style='DialogTitle.TLabel').pack(anchor='w')
        ttk.Label(body, text='跨歌曲通用，每行填写一条规则，格式为「汉字=平假名」，如：空門=そらかど', style='Note.TLabel').pack(
            anchor='w', pady=(p(3), p(10))
        )

        text_box = ui_theme.FocusBox(body)
        text_box.pack(fill='both', expand=True)
        text_box.columnconfigure(0, weight=1)
        text_box.rowconfigure(0, weight=1)

        area = tk.Text(text_box, width=40, height=13, wrap='none', spacing3=p(4))
        ui_theme.style_text_widget(area, font_spec=ui_theme.jp_font(dialog, 11), pad_x=10, pad_y=8)
        text_box.attach(area)

        sb = ttk.Scrollbar(text_box, orient='vertical', command=area.yview)
        sb.grid(row=0, column=1, sticky='ns')
        area.configure(yscrollcommand=sb.set)
        area.grid(row=0, column=0, sticky='nsew')
        area.insert('1.0', '\n'.join(f'{k}={v}' for k, v in self.dictionary.items()))

        err_var = tk.StringVar(dialog)
        err_label = ttk.Label(body, textvariable=err_var, style='StatusErr.TLabel')
        err_label.pack(anchor='w', pady=(p(6), 0))

        def clear_err(_event=None):
            err_var.set('')
            text_box.set_error(False)

        area.bind('<KeyRelease>', clear_err, add='+')

        def close():
            dialog.destroy()
            self.window.grab_set()

        def save():
            entries = {}
            for n, line in enumerate(area.get('1.0', 'end-1c').splitlines(), 1):
                if not line.strip():
                    continue
                word, _, value = line.partition('=')
                word, value = word.strip(), value.strip()
                if not readings.HAN.fullmatch(word) or not readings.KANA.fullmatch(value) or word in entries:
                    msg = f'第 {n} 行格式错误或词条重复（需要：汉字=平假名）'
                    err_var.set(msg)
                    text_box.set_error(True)
                    messagebox.showerror('检查词典', f'第 {n} 行格式错误或词条重复', parent=dialog)
                    return
                entries[word] = value
            lyric_files.save_preferences(dictionary=entries)
            self.dictionary = entries
            close()
            self.refresh()

        footer = ttk.Frame(body)
        footer.pack(fill='x', pady=(p(10), 0))
        ttk.Button(footer, text='保存词典并更新', style='Accent.TButton', command=save).pack(side='right')
        ttk.Button(footer, text='取消', command=close).pack(side='right', padx=(0, p(8)))

        dialog.protocol('WM_DELETE_WINDOW', close)
        dialog.bind('<Escape>', lambda _e: close())
        area.focus_set()

    def show_warnings(self):
        messagebox.showinfo('校对提示', '\n'.join(self.warnings) or '请核对特殊唱法和专有名词。', parent=self.window)

    def apply(self):
        if not self.commit_entry():
            return
        if set(self.changes) - self.lookup.keys():
            messagebox.showwarning('校对位置发生变化', '分词已改变，请恢复原词典或过滤选项后保存本次修改。', parent=self.window)
            return
        changes = {key: self.reading(self.lookup[key]) for key in self.changes}
        result = positions.render(self.result, self.words, changes)
        count = len(positions.local_entries(result))
        status = f'已应用 {len(changes)} 处修改。'
        if count:
            status += f'其中 {count} 处使用位置记录，请保留随稿的参考 JSON。'
        self.editor.change(result, status)
        self.window.destroy()


def show(editor):
    if not editor.text().strip():
        raise ValueError('请先打开或粘贴歌词。')
    return Proofreader(editor).window
