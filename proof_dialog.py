"""Optional evidence sources for the furigana proofreader."""
from pathlib import Path
import gc
from queue import Queue, Empty
from threading import Event, Thread
from tkinter import ttk, filedialog, messagebox
import tkinter as tk
import subprocess

import model_kit
import proofing
import readings
import ruby_positions as rp
import lyrics
import ui_theme


def snapshot(view):
    base = view.source
    if view.filter.get():
        base = lyrics.filter_ruby(base, [k for k, state in view.editor.ruby.items() if state.get()])
    draft = readings.annotate(base, 'kana', view.dictionary)[0]
    lines, words = rp.index_text(draft)
    protected = {w.key for w in rp.index_text(base)[1] if w.raw or w.local}
    # Reuse the source clock after stripping tags or wrapping lines.
    original = getattr(view.editor, 'original', '')
    if original and not any(w.tick is not None for w in words):
        old = [(c, t) for _, body, times in rp.lyric_rows(original) for c, t in zip(body, times) if not c.isspace()]
        new = [(w, c) for w in words for c in w.base if not c.isspace()]
        if [c for c, t in old] == [c for w, c in new]:
            for (c, t), (w, _) in zip(old, new):
                if w.tick is None:
                    w.tick = t
    for w in words:
        if w.key in view.changes and readings.KANA.fullmatch(view.changes[w.key]):
            w.raw = view.changes[w.key]
        if w.base in view.dictionary or w.key in view.checked or w.key in view.changes:
            protected.add(w.key)
    return lines, words, protected


def dialog(view, title, target_w=None, target_h=None, min_w=None, min_h=None):
    win = tk.Toplevel(view.window)
    ui_theme.setup_toplevel(
        win,
        title,
        parent=view.window,
        target_w=target_w,
        target_h=target_h,
        min_w=min_w,
        min_h=min_h,
        modal=True,
    )

    def close():
        win.destroy()
        view.window.grab_set()

    win.protocol('WM_DELETE_WINDOW', close)
    panel = ttk.Frame(win, padding=ui_theme.px(win, 16))
    panel.pack(fill='both', expand=True)
    return panel, close


def background(view, title, worker, finish):
    parent, close = dialog(view, title, target_w=540, target_h=185, min_w=460, min_h=170)
    win = parent.winfo_toplevel()
    p = lambda v: ui_theme.px(win, v)

    ttk.Label(parent, text=title, style='DialogTitle.TLabel').pack(anchor='w')
    note = tk.StringVar(win, value='正在准备…')
    note_label = ttk.Label(parent, textvariable=note, style='Status.TLabel', justify='left')
    note_label.pack(anchor='w', fill='x', pady=(p(6), p(10)))
    ui_theme.bind_dynamic_wrap(note_label, parent, pad=32, minimum=260)

    bar = ttk.Progressbar(parent, maximum=1, style='Horizontal.TProgressbar')
    bar.pack(fill='x', pady=(0, p(12)))

    stop = Event()
    queue = Queue()

    def cancel():
        stop.set()
        cancel_btn.configure(state='disabled', text='正在取消…')
        note.set('正在取消，请等待当前步骤结束…')

    win.protocol('WM_DELETE_WINDOW', cancel)
    cancel_btn = ttk.Button(parent, text='取消', command=cancel)
    cancel_btn.pack(anchor='e')

    def report(p_val, msg):
        if stop.is_set():
            raise InterruptedError
        queue.put(('progress', p_val, msg))

    def work():
        try:
            queue.put(('done', worker(report), None))
        except Exception as exc:
            queue.put(('error', str(exc), None))

    def poll():
        while True:
            try:
                kind, data, msg = queue.get_nowait()
            except Empty:
                win.after(90, poll)
                return
            if kind == 'progress':
                if not stop.is_set():
                    bar.configure(value=data)
                    note.set(msg)
                continue
            close()
            if not stop.is_set():
                if kind == 'done':
                    finish(data)
                else:
                    messagebox.showerror(title, data, parent=view.window)
            break

    # Dispose closed Tk dialogs on the UI thread before allocating model objects.
    gc.collect()
    Thread(target=work, daemon=True).start()
    win.after(90, poll)


def names(view):
    if not view.commit_entry():
        return
    lines, words, protected = snapshot(view)
    options = proofing.name_list(lines)
    panel, close = dialog(view, '联网核对人名', target_w=560, target_h=430, min_w=440, min_h=330)
    win = panel.winfo_toplevel()
    p = lambda v: ui_theme.px(win, v)

    ttk.Label(panel, text='联网核对人名', style='DialogTitle.TLabel').pack(anchor='w')
    hint = ttk.Label(
        panel,
        text='将以下姓名逐个提交给日语维基百科查询。可增删名单，每行一位汉字姓名。',
        style='Note.TLabel',
        justify='left',
    )
    hint.pack(anchor='w', fill='x', pady=(p(3), p(10)))
    ui_theme.bind_dynamic_wrap(hint, panel, pad=32, minimum=260)

    box = ui_theme.FocusBox(panel)
    box.pack(fill='both', expand=True)
    box.columnconfigure(0, weight=1)
    box.rowconfigure(0, weight=1)

    area = tk.Text(box, height=9, width=46, wrap='none', spacing3=p(4))
    ui_theme.style_text_widget(area, font_spec=ui_theme.jp_font(win, 11), pad_x=10, pad_y=8)
    box.attach(area)

    sb = ttk.Scrollbar(box, orient='vertical', command=area.yview)
    sb.grid(row=0, column=1, sticky='ns')
    area.configure(yscrollcommand=sb.set)
    area.grid(row=0, column=0, sticky='nsew')
    area.insert('1.0', '\n'.join(options))

    note_var = tk.StringVar(win, value='仅列出的姓名会用于检索；未查到明确读音时保留原注音。')
    note_label = ttk.Label(panel, textvariable=note_var, style='Note.TLabel', justify='left')
    note_label.pack(anchor='w', fill='x', pady=(p(8), 0))
    ui_theme.bind_dynamic_wrap(note_label, panel, pad=32, minimum=260)

    def clear_err(_event=None):
        box.set_error(False)
        note_label.configure(style='Note.TLabel')
        note_var.set('仅列出的姓名会用于检索；未查到明确读音时保留原注音。')

    area.bind('<KeyRelease>', clear_err, add='+')

    def go():
        items = list(dict.fromkeys(''.join(x.split()) for x in area.get('1.0', 'end').splitlines() if x.strip()))
        if not items or any(len(x) > 16 or not readings.HAN.fullmatch(x) for x in items):
            box.set_error(True)
            note_label.configure(style='StatusErr.TLabel')
            note_var.set('请填写歌词中的汉字姓名，每行一位，最多 16 字。')
            messagebox.showwarning('检查人名', '请填写歌词中的汉字姓名，每行一位，最多 16 字。', parent=panel)
            return
        missing = [x for x in items if not any(proofing.occurrences(lines, words, x))]
        if missing:
            box.set_error(True)
            note_label.configure(style='StatusErr.TLabel')
            note_var.set('正文中未匹配到：' + '、'.join(missing))
            messagebox.showwarning('未找到独立姓名', '请检查正文和分词。未匹配到 ' + '、'.join(missing), parent=panel)
            return
        close()
        background(
            view,
            '联网核对人名',
            lambda report: proofing.check_names(items, lines, words, report),
            lambda results: merge(view, results, protected, '人名'),
        )

    footer = ttk.Frame(panel)
    footer.pack(fill='x', pady=(p(12), 0))
    ttk.Button(footer, text='联网核对', command=go, style='Accent.TButton').pack(side='right')
    ttk.Button(footer, text='取消', command=close).pack(side='right', padx=(0, p(8)))

    win.bind('<Escape>', lambda _e: close())
    area.focus_set()


def audio(view):
    if not view.commit_entry():
        return
    import singing
    from audio_dialog import AUDIO

    editor = view.editor
    panel, close = dialog(view, '根据演唱核对读音', target_w=680, target_h=245, min_w=540, min_h=225)
    win = panel.winfo_toplevel()
    p = lambda v: ui_theme.px(win, v)

    filepath = tk.StringVar(panel)
    extract = tk.BooleanVar(panel, value=False)
    if editor.path:
        stems = editor.path.parent / (editor.path.stem + ' - 分离音轨') / 'vocals.wav'
        candidates = [stems] + [editor.path.with_suffix(s) for s in ('.flac', '.wav', '.mp3', '.m4a')]
        default = next((cand for cand in candidates if cand.is_file()), None)
        if default:
            filepath.set(str(default))
            extract.set(default != stems)

    ttk.Label(panel, text='根据演唱核对读音', style='DialogTitle.TLabel').pack(anchor='w')
    ttk.Label(panel, text='选择演唱音频或已分离的人声（vocals.wav）。音频仅在本机处理，不会上传。', style='Note.TLabel').pack(
        anchor='w', pady=(p(3), p(10))
    )

    row = ttk.Frame(panel)
    row.pack(fill='x', pady=(0, p(10)))
    row.columnconfigure(0, weight=1)

    path_entry = ttk.Entry(row, textvariable=filepath, width=56)
    path_entry.grid(row=0, column=0, sticky='ew')
    ui_theme.bind_path_entry(path_entry, filepath)
    filepath.trace_add('write', lambda *_a: path_entry.configure(style='TEntry'))

    def browse():
        chosen = filedialog.askopenfilename(parent=panel, initialdir=editor.folder(), filetypes=AUDIO)
        if chosen:
            filepath.set(chosen)
            extract.set(Path(chosen).stem.lower() not in ('vocals', 'vocal', '人声'))

    ttk.Button(row, text='选择…', style='Compact.TButton', command=browse).grid(row=0, column=1, padx=(p(8), 0))

    ttk.Checkbutton(
        panel, text='原唱含伴奏，先分离人声（较慢，临时文件自动清理）', variable=extract
    ).pack(anchor='w')

    explain = ttk.Label(
        panel,
        text='优先使用逐字时间轴定位；没有时间轴时按全文演唱顺序匹配。两次识别不稳定的字会排入左侧待核对列表。',
        style='Note.TLabel',
        justify='left',
    )
    explain.pack(anchor='w', fill='x', pady=(p(8), p(12)))
    ui_theme.bind_dynamic_wrap(explain, panel, pad=32, minimum=300)

    def start():
        raw = filepath.get().strip()
        path = Path(raw) if raw else None
        if not path or not path.is_file():
            path_entry.configure(style='Error.TEntry')
            messagebox.showerror('选择演唱音频', '请先选择有效文件。', parent=panel)
            path_entry.focus_set()
            return
        split = extract.get()
        required = [model_kit.KANA, model_kit.VOCAB] + ([model_kit.MDX] if split else [])
        missing = [name for name in required if not model_kit.ready(name)]
        if missing and not messagebox.askyesno(
            '一键安装',
            f'需下载约 {sum(model_kit.FILES[n][1] for n in missing) / 1048576:.1f} MB 的模型。现在安装并核对？',
            parent=panel,
        ):
            return
        lines, words, protected = snapshot(view)
        close()

        def worker(report):
            if missing:
                model_kit.install(missing, lambda p_val, msg: report(p_val / 100, msg))
            return singing.run(path, lines, words, report, split)

        def finish(result):
            findings, times = result
            view.audio_source = path
            view.audio_times = times
            merge(view, findings, protected, '听音')

        background(view, '正在核对演唱', worker, finish)

    footer = ttk.Frame(panel)
    footer.pack(side='bottom', fill='x', pady=(p(6), 0))
    ttk.Button(footer, text='开始核对', style='Accent.TButton', command=start).pack(side='right')
    ttk.Button(footer, text='取消', command=close).pack(side='right', padx=(0, p(8)))

    win.bind('<Escape>', lambda _e: close())
    path_entry.focus_set()


def merge(view, findings, protected, kind):
    previous = {key: f for key, f in view.findings.items() if view.origins.get(key) != kind}
    view.findings = previous.copy()
    auto = 0
    for item in findings:
        key = item.key
        if key not in view.lookup:
            continue
        if key in previous and view.origins.get(key) != kind:
            first = previous[key]
            if item.verified or (first.url and not first.verified):
                continue
            if not first.verified:
                item.auto = False
        if item.auto and key not in protected and key not in view.changes and key not in view.checked:
            view.changes[key] = item.kana
            auto += 1
        view.findings[key] = item
        view.origins[key] = kind
    view.update_queue()
    view.draw()
    if view.pending:
        view.queue.selection_set('0')
        view.select(view.pending[0], True)
    elif view.selected:
        view.select(view.selected)
    checked = len({f.note for f in findings if f.verified})
    status = f'人名读音相符 {checked} 个' if kind == '人名' else f'听音核对了 {len(view.audio_times)} 处'
    view.note.set(f'{status}，自动修正 {auto} 处。当前待核对 {len(view.pending)} 处。')


def audition(view):
    if not view.selected or view.selected.key not in view.audio_times:
        return
    import imageio_ffmpeg
    import winsound

    at = max(0, view.audio_times[view.selected.key] - 1.2)
    result = subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(),
            '-v',
            'error',
            '-ss',
            str(at),
            '-i',
            str(view.audio_source),
            '-t',
            '3.6',
            '-vn',
            '-ar',
            '44100',
            '-ac',
            '2',
            '-f',
            's16le',
            '-',
        ],
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode or len(result.stdout) < 80:
        messagebox.showerror('试听失败', '无法读取对应位置的音频。', parent=view.window)
        return
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, 'wb') as out:
        out.setparams((2, 2, 44100, 0, 'NONE', 'not compressed'))
        out.writeframes(result.stdout)
    Thread(
        target=winsound.PlaySound,
        args=(buf.getvalue(), winsound.SND_MEMORY | winsound.SND_NODEFAULT),
        daemon=True,
    ).start()
