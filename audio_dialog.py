"""Background processing for instrumental / vocal stems."""
from pathlib import Path
from queue import Queue, Empty
from threading import Thread, Event
import os
import model_kit
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from separate import separate, import_instrumental, DEFAULT_MODEL
import ui_theme

AUDIO = [('歌曲', '*.wav *.flac *.mp3 *.m4a *.ogg *.aac *.wma *.mp4 *.mkv'), ('全部文件', '*.*')]


def show(editor, on_complete=None):
    win = tk.Toplevel(editor.root)
    ui_theme.setup_toplevel(
        win,
        '伴奏与人声分离',
        parent=editor.root,
        target_w=780,
        target_h=410,
        min_w=640,
        min_h=360,
    )
    win.columnconfigure(0, weight=1)
    win.rowconfigure(2, weight=1)

    p = lambda v: ui_theme.px(win, v)

    source = tk.StringVar(win)
    output = tk.StringVar(win)
    model = tk.StringVar(win, value=str(DEFAULT_MODEL))
    existing = tk.BooleanVar(win, value=False)
    note = tk.StringVar(win, value='使用包内模型，输出 instrumental.wav 和 vocals.wav。')
    state = tk.StringVar(win)
    percent_var = tk.StringVar(win, value='0%')

    # --- 1. Engine Status Banner ---
    banner = ttk.Frame(win, style='OkBar.TFrame', padding=(p(16), p(10)))
    banner.grid(row=0, column=0, sticky='ew')

    banner_dot = ttk.Label(banner, image=ui_theme.icon(win, 'dot_ok', 'dot'), style='BannerOk.TLabel')
    banner_dot.pack(side='left', padx=(0, p(7)))
    banner_text = ttk.Label(banner, textvariable=state, style='BannerOk.TLabel')
    banner_text.pack(side='left', fill='x', expand=True)

    repair = ttk.Button(banner, text='一键安装', style='Soft.TButton', command=lambda: run(True))
    repair.pack(side='right', padx=(p(10), 0))

    ttk.Frame(win, style='Divider.TFrame', height=1).grid(row=1, column=0, sticky='ew')

    # --- 2. Form & Progress Body ---
    body = ttk.Frame(win, style='Surface.TFrame', padding=(p(18), p(16), p(18), p(12)))
    body.grid(row=2, column=0, sticky='nsew')
    body.columnconfigure(1, weight=1)

    queue = Queue()
    stop = Event()
    directory = editor.folder()

    if editor.path:
        for suffix in ('.flac', '.wav', '.mp3', '.m4a'):
            song = editor.path.with_suffix(suffix)
            if song.is_file():
                source.set(str(song))
                break

    def suggest():
        path = Path(source.get())
        if path.is_file():
            output.set(str(path.parent / (path.stem + ' - 分离音轨')))

    suggest()

    def choose(var):
        if var is output:
            selected = filedialog.askdirectory(parent=win, initialdir=directory, title='选择新目录或空目录')
        elif var is source:
            selected = filedialog.askopenfilename(parent=win, initialdir=directory, filetypes=AUDIO)
        else:
            selected = filedialog.askopenfilename(
                parent=win, initialdir=DEFAULT_MODEL.parent, filetypes=[('MDX 模型', '*.onnx')]
            )
        if selected:
            var.set(selected)
            if var is source:
                suggest()

    inputs = []
    entries_by_var = {}
    source_label = None
    for i, (label, var) in enumerate([('歌曲文件', source), ('MDX 模型', model), ('输出目录', output)]):
        lbl = ttk.Label(body, text=label, style='Surface.TLabel')
        lbl.grid(row=i, column=0, padx=(0, p(12)), pady=p(7), sticky='w')
        if i == 0:
            source_label = lbl
        entry = ttk.Entry(body, textvariable=var, width=56)
        entry.grid(row=i, column=1, pady=p(7), sticky='ew')
        ui_theme.bind_path_entry(entry, var)
        var.trace_add('write', lambda *_a, e=entry: e.configure(style='TEntry'))
        btn = ttk.Button(body, text='选择…', style='Compact.TButton', command=lambda v=var: choose(v))
        btn.grid(row=i, column=2, padx=(p(8), 0), pady=p(7))
        inputs.extend([entry, btn])
        entries_by_var[id(var)] = entry

    mdx_controls = (inputs[2], inputs[3])

    ttk.Label(body, text='悬停在路径输入框上方可查看完整路径，默认显示路径末尾文件名。', style='SurfaceMuted.TLabel').grid(
        row=3, column=1, columnspan=2, sticky='w', pady=(0, p(10))
    )

    # Progress & Status Row
    prog_row = ttk.Frame(body, style='Surface.TFrame')
    prog_row.grid(row=4, column=0, columnspan=3, sticky='ew', pady=(p(6), p(6)))
    prog_row.columnconfigure(0, weight=1)

    progress = ttk.Progressbar(prog_row, maximum=100, style='Horizontal.TProgressbar')
    progress.grid(row=0, column=0, sticky='ew')
    ttk.Label(prog_row, textvariable=percent_var, style='SurfacePath.TLabel', width=5, anchor='e').grid(
        row=0, column=1, padx=(p(8), 0)
    )

    note_row = ttk.Frame(body, style='Surface.TFrame')
    note_row.grid(row=5, column=0, columnspan=3, sticky='ew', pady=(p(2), 0))
    note_dot = ttk.Label(note_row, image=ui_theme.icon(win, 'dot_info', 'dot'), style='Surface.TLabel')
    note_dot.pack(side='left', padx=(0, p(6)), anchor='n', pady=p(3))
    note_label = ttk.Label(note_row, textvariable=note, style='SurfacePath.TLabel', justify='left')
    note_label.pack(side='left', fill='x', expand=True)
    ui_theme.bind_dynamic_wrap(note_label, note_row, pad=30, minimum=260)

    def set_note(message, tone='info'):
        note.set(message)
        mapping = {
            'info': ('dot_info', 'SurfacePath.TLabel'),
            'ok': ('dot_ok', 'SurfaceOk.TLabel'),
            'warn': ('dot_warn', 'SurfaceWarn.TLabel'),
            'error': ('dot_err', 'SurfaceErr.TLabel'),
        }
        dot_name, style_name = mapping.get(tone, ('dot_info', 'SurfacePath.TLabel'))
        note_dot.configure(image=ui_theme.icon(win, dot_name, 'dot'))
        note_label.configure(style=style_name)

    def check():
        ok = model_kit.ready(model_kit.MDX)
        if existing.get():
            state.set('导入模式  ·  直接将已有 Inst. 转换为 44.1 kHz 双声道 instrumental.wav')
            banner.configure(style='Subtle.TFrame')
            banner_dot.configure(image=ui_theme.icon(win, 'dot_info', 'dot'), style='BannerSubtle.TLabel')
            banner_text.configure(style='BannerSubtle.TLabel')
        elif ok:
            state.set('已就绪  ·  内置伴奏分离引擎（离线运行，无需启动服务）')
            banner.configure(style='OkBar.TFrame')
            banner_dot.configure(image=ui_theme.icon(win, 'dot_ok', 'dot'), style='BannerOk.TLabel')
            banner_text.configure(style='BannerOk.TLabel')
        else:
            state.set('分离模型缺失或损坏  ·  点击右侧「一键安装」下载约 64 MB')
            banner.configure(style='WarnBar.TFrame')
            banner_dot.configure(image=ui_theme.icon(win, 'dot_warn', 'dot'), style='BannerWarn.TLabel')
            banner_text.configure(style='BannerWarn.TLabel')
        repair.configure(state='disabled' if ok or existing.get() else 'normal')
        if not ok and not existing.get() and model.get() == str(DEFAULT_MODEL):
            set_note('可一键安装分离模型。已有伴奏可以直接勾选下方导入。', 'warn')

    def report(percent, message):
        if stop.is_set() and percent < 100:
            raise InterruptedError('已取消分离。')
        queue.put(('progress', percent, message))

    def work(song, dest, onnx, use_existing, install):
        try:
            if install:
                model_kit.install([model_kit.MDX], report)
                queue.put(('installed', 100, '内置分离模型已安装。'))
                return
            stems = import_instrumental(song, dest, report) if use_existing else separate(song, dest, report, onnx)
            queue.put(('ok', 100, '音轨已保存到 ' + str(stems[0].parent)))
        except Exception as exc:
            queue.put(('error', 0, str(exc)))

    def poll():
        while True:
            try:
                status, value, message = queue.get_nowait()
            except Empty:
                win.after(120, poll)
                return
            progress.configure(value=value)
            percent_var.set(f'{int(round(value))}%')
            if status == 'progress':
                set_note(message, 'info')
                continue
            for widget in inputs + [start]:
                widget.configure(state='normal')
            if existing.get():
                for control in mdx_controls:
                    control.configure(state='disabled')
            cancel.configure(state='disabled')
            if status == 'installed':
                model.set(str(DEFAULT_MODEL))
            check()
            set_note(message, 'ok' if status in ('ok', 'installed') else 'error')
            if status == 'ok':
                open_dir.configure(state='normal')
                if on_complete is not None:
                    try:
                        on_complete(source.get(), output.get(), existing.get())
                    except Exception:
                        pass
            return

    def run(install=False):
        if not install:
            missing_vars = []
            if not source.get().strip():
                missing_vars.append(source)
            if not existing.get() and not model.get().strip():
                missing_vars.append(model)
            if not output.get().strip():
                missing_vars.append(output)
            if missing_vars:
                for mv in missing_vars:
                    entries_by_var[id(mv)].configure(style='Error.TEntry')
                set_note('请先补全标红的必填路径。', 'error')
                messagebox.showerror(
                    '请选择文件',
                    '请选择伴奏和输出目录。' if existing.get() else '请选择歌曲、MDX 模型和输出目录。',
                    parent=win,
                )
                return
        for widget in inputs + [start, open_dir, repair]:
            widget.configure(state='disabled')
        cancel.configure(state='normal', text='取消安装' if install else '取消任务')
        stop.clear()
        open_dir.configure(command=lambda dest=output.get(): os.startfile(dest))
        set_note('正在准备音频…', 'info')
        progress.configure(value=0)
        percent_var.set('0%')
        Thread(target=work, args=(source.get(), output.get(), model.get(), existing.get(), install), daemon=True).start()
        win.after(120, poll)

    def close():
        if not cancel.instate(['disabled']):
            stop.set()
            set_note('正在取消，当前分块处理完即可关闭。', 'warn')
            return
        win.destroy()

    win.protocol('WM_DELETE_WINDOW', close)

    def change_mode():
        for entry in entries_by_var.values():
            entry.configure(style='TEntry')
        check()
        source.set('')
        output.set('')
        open_dir.configure(state='disabled')
        for control in mdx_controls:
            control.configure(state='disabled' if existing.get() else 'normal')
        source_label.configure(text='伴奏文件' if existing.get() else '歌曲文件')
        start.configure(text='导入伴奏' if existing.get() else '开始分离')
        set_note(
            '请选择已有的 Inst. 文件，将导入为 instrumental.wav。'
            if existing.get()
            else '请选择原唱歌曲，将分离出伴奏和人声。',
            'info',
        )

    # --- 3. Bottom Action Footer ---
    ttk.Frame(win, style='Divider.TFrame', height=1).grid(row=3, column=0, sticky='ew')
    actions = ttk.Frame(win, style='TFrame', padding=(p(16), p(10)))
    actions.grid(row=4, column=0, sticky='ew')

    toggle = ttk.Checkbutton(actions, text='已有 Inst.，直接导入', variable=existing, command=change_mode)
    toggle.pack(side='left')
    inputs.append(toggle)

    start = ttk.Button(actions, text='开始分离', style='Accent.TButton', command=run)
    start.pack(side='right')
    cancel = ttk.Button(actions, text='取消分离', state='disabled', command=stop.set)
    cancel.pack(side='right', padx=(0, p(8)))
    open_dir = ttk.Button(actions, text='打开输出目录', state='disabled')
    open_dir.pack(side='right', padx=(0, p(8)))

    check()
    return win
