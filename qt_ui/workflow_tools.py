"""Qt entry points for standalone diagnostics and the single-song runner."""
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import threading

from PySide6 import QtCore, QtGui, QtWidgets as W
from qt_ui.widgets import FrostedMenu, GlassCard, PillButton, ToggleSwitch

ROOT = Path(__file__).resolve().parents[1]


def describe(r):
    if r.get("schema") == "utatsumugi.adobe_pcm.v1":
        video, pcm = r["video"], r["pcm"]
        return ["无损封装与完整性检查通过", r["output"],
                f"{video['decoded_frames']} 帧 · {video['fps']} fps · 视频码流未变",
                f"{pcm['sample_rate']} Hz · {pcm['codec']} · PCM 样本未变",
                r["note"]]
    if 'requested_versions' in r and 'versions' in r:
        labels = {'pass': '通过', 'review': '待复核', 'fail': '未通过'}
        rows = ['交付一致性核对 · ' + labels[r['status']], r['note']]
        for key in r['requested_versions']:
            v = r['versions'][key]
            video, drift = v.get('video') or {}, v.get('drift') or {}
            delay = drift.get('max_reliable_abs_offset_ms')
            detail = f'最大偏差 {delay} ms' if delay is not None else '暂无可靠音频偏差'
            rows.append(f"{v['label']} · {labels[v['status']]} · {video.get('decoded_frames', '—')} 帧"
                        f" · {video.get('fps', '—')} fps · {detail}\n{v['output_path']}")
            if v.get('master_path'):
                rows[-1] += f"\n母带 {v['master_path']}"
        rows.extend(item['message'] for item in r['findings'])
        return rows
    if r.get('schema') == 'utatsumugi.batch_run_result.v1':
        labels = {'done': '完成', 'skipped': '跳过', 'error': '失败', 'cancelled': '已取消'}
        rows = ['批量执行 · 汇总' + ('（已取消）' if r.get('cancelled') else '')]
        rows.append('    '.join(f'{labels.get(k, k)} {v}' for k, v in r.get('counts', {}).items()) or '无可处理工程')
        for item in r.get('items', []):
            rows.append(f"{item['title']}    {labels.get(item['status'], item['status'])}")
            if item.get('reason'):
                rows.append('    ' + item['reason'])
        return rows
    if str(r.get('schema', '')).startswith('utatsumugi.batch_project_'):
        labels = {'ready': '可创建', 'review': '创建后需核对', 'created': '已创建',
                  'skipped': '略过', 'error': '失败'}
        rows = ['计划 · 尚未写入' if r['schema'].endswith('plan.v1') else '批量建歌 · 结果']
        rows.append('    '.join(f'{labels[k]} {v}' for k, v in r['counts'].items()) or '没有歌曲子目录')
        for item in r['items']:
            status = item['status']
            rows.append(f"{item['title']}    {labels[status]}")
            if item.get('reason'):
                rows.append('  ' + item['reason'])
            rows.extend('  ' + w for w in item.get('warnings', []))
            if status != 'skipped' and status != 'error':
                rows.append('  ' + item['destination'])
        return rows
    if 'capabilities' in r:
        return ['基础环境' + ('可用' if r['summary']['core_ready'] else '需要检查')] + [
            ('✓ ' if c['available'] else '○ ') + c['label'] + '    ' + c['notes'] for c in r['capabilities']
        ] + list(map(str, r['suggestions']))
    if 'classification' in r:
        return [r['recommendation'], f"可靠窗口 {r['reliable_windows']} / {r['total_windows']}",
                '偏移量为正代表目标音轨提前。不会改动原音频。'] + [
                    f"{k}    {v} ms" for k,v in [('中位偏移',r['median_offset_ms']),('累计漂移',r['estimated_cumulative_drift_ms'])] if v is not None]
    if 'lexicon' in r:
        s=r['summary']
        return [f"建议 {s['suggest']}    待确认 {s['ambiguous']}    跳过 {s['skipped']}"] + [
            str(e) for e in r['lexicon']['errors']+r['lexicon']['conflicts']] + [
            f"第 {i['line']} 行    {i['surface']}    {i.get('adopted_kana') or i['candidates']}    {i['reason']}"
            for i in r['suggestions']]
    if 'checked_count' in r:
        return [f"抽查 {r['checked_count']} 个时间点    未覆盖 {r['uncovered_count']}    疑点 {r['finding_count']}",
                *map(str,r['warnings']),*[f"{i.get('seconds','')} s    {i['message']}" for i in r['findings']]]
    if 'steps' in r:
        steps=r['steps']
        if isinstance(steps,list):
            return ['执行计划 · 尚未写入文件']+[f"{i['id']}   {i['action']}   {i.get('reason','')}" for i in steps]
        rows=[{'ok':'执行完成','partial_awaiting_confirmation':'部分步骤等待确认','failed':'执行失败'}.get(r.get('overall_status'),'执行记录'),r.get('work_dir','')]
        for name,step in steps.items():
            rows.append(f"{name}   {step.get('status','')}   {step.get('error') or step.get('reason','')}")
            gui_cmds = step.get('gui_commands')
            if isinstance(gui_cmds, dict):
                for gk, gv in gui_cmds.items():
                    rows.append(f"  [{gk}] {gv}")
            rows.extend(f"  提示：{w}" for w in step.get('warnings',[]))
            rows.extend(map(str,step.get('outputs',[])))
        return rows
    return [r['output'], f"{r['line_count']} 行    {r['fps']} fps    请在 AE 中运行脚本并复核。",*map(str,r['warnings'])]


class Report(W.QDialog):
    finished_job=QtCore.Signal(object,str)
    progress=QtCore.Signal(str)

    def __init__(self,parent,title,work,*,cancel=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(820,540)
        self.busy=True
        self.result_data=None
        self.cancel=cancel
        box=W.QVBoxLayout(self)
        card=GlassCard(title,hint='运行期间请保留此窗口。报告可另存为 JSON。')
        box.addWidget(card)
        self.status=W.QLabel('正在准备…')
        self.status.setWordWrap(True)
        card.body.addWidget(self.status)
        self.tabs=W.QTabWidget()
        self.summary=W.QPlainTextEdit()
        self.detail=W.QPlainTextEdit()
        for label,area in [('结果',self.summary),('详细数据',self.detail)]:
            area.setReadOnly(True)
            self.tabs.addTab(area,label)
        card.body.addWidget(self.tabs,1)
        self.buttons=W.QHBoxLayout()
        self.save=PillButton('另存报告',variant='soft')
        self.save.setEnabled(False)
        self.save.clicked.connect(self.write)
        self.buttons.addWidget(self.save)
        self.open_nle_btn=PillButton('发送到本地 After Effects',variant='soft')
        self.open_nle_btn.hide()
        self.open_nle_btn.clicked.connect(self._open_exported_in_nle)
        self.buttons.addWidget(self.open_nle_btn)
        self.buttons.addStretch()
        self.close_btn=PillButton('关闭',variant='primary')
        self.close_btn.clicked.connect(self._close_or_cancel)
        self.close_btn.setEnabled(cancel is not None)
        if cancel is not None:
            self.close_btn.setText('停止核对')
        self.buttons.addWidget(self.close_btn)
        card.body.addLayout(self.buttons)
        self.progress.connect(self.status.setText)
        self.finished_job.connect(self.receive)
        def run():
            try:
                data=work(self.progress.emit)
                self.finished_job.emit(data,'')
            except Exception as exc:
                self.finished_job.emit(None,str(exc) or type(exc).__name__)
        threading.Thread(target=run,daemon=True).start()

    def _close_or_cancel(self):
        if not self.busy:
            self.accept()
        elif self.cancel is not None:
            self.cancel.set()
            self.close_btn.setEnabled(False)
            self.status.setText('正在停止核对…')

    def receive(self,data,error):
        self.busy=False
        self.close_btn.setText('关闭')
        self.close_btn.setEnabled(True)
        if self.cancel is not None and self.cancel.is_set():
            self.status.setText('已停止核对，成片未改动。')
            return
        self.status.setText('执行失败' if error else '已生成报告')
        if error:
            self.summary.setPlainText(error)
            return
        self.result_data=data
        self.save.setEnabled(True)
        out_path = str(data.get('output') or '') if isinstance(data, dict) else ''
        if out_path.lower().endswith('.jsx') and Path(out_path).is_file():
            self._nle_target = ('after_effects', out_path)
            self.open_nle_btn.setText('发送到本地 After Effects')
            self.open_nle_btn.show()
        self.detail.setPlainText(json.dumps(data,ensure_ascii=False,indent=2,default=str))
        try:
            self.summary.setPlainText('\n\n'.join(describe(data)))
        except (KeyError,TypeError,ValueError):
            self.summary.setPlainText('请切换到详细数据查看完整结果。')

    def _open_exported_in_nle(self):
        pair = getattr(self, '_nle_target', None)
        if not pair:
            return
        import nle_launcher
        tool_key, path = pair
        res = nle_launcher.launch_tool(tool_key, path)
        self.status.setText(res.get('message') if res.get('ok') else res.get('error', '无法启动本地软件'))

    def write(self):
        path=new_file(self,'报告','report.json','JSON (*.json)')
        if path:
            try:
                with Path(path).open('x',encoding='utf8') as f:
                    f.write(self.detail.toPlainText())
                self.status.setText('已保存 '+path)
            except OSError as exc:
                self.status.setText(str(exc))

    def reject(self):
        if not self.busy:
            super().reject()
        elif self.cancel is not None:
            self._close_or_cancel()


def new_file(parent,title,name,filters):
    return W.QFileDialog.getSaveFileName(parent,title,str(name),filters,
        options=W.QFileDialog.Option.DontConfirmOverwrite)[0]


def choose(parent,title,filters='JSON (*.json)',initial=''):
    return W.QFileDialog.getOpenFileName(parent,title,str(initial),filters)[0]


def audio(page):
    ref=page.f_ref.path() or page.ctx.source_audio
    target=page.f_tgt.path() or page.ctx.instrumental_audio
    if not all(Path(p).is_file() for p in (ref,target)):
        page.c_al.set_expanded(True)
        page.shell.toast('请先在波形对齐面板选择参考和目标音轨',tone='warn')
        return
    def work(progress):
        from audio_drift import analyze_drift
        return analyze_drift(ref,target,progress=progress)
    Report(page,'整曲音轨漂移诊断',work).exec()


def personal_dict_to_lexicon_entries(dictionary: dict[str, str]) -> list[dict[str, str]]:
    """Convert Step 3 personal dictionary ({surface: kana}) to reading_lexicon entries."""
    return [
        {'surface': str(k).strip(), 'kana': str(v).strip(), 'source': '个人注音词典'}
        for k, v in (dictionary or {}).items()
        if str(k).strip() and str(v).strip()
    ]


def apply_lexicon_suggestions(text: str, items: list[dict]) -> tuple[str, int]:
    """Apply confirmed reading_lexicon suggestions to lyrics text via ruby_positions.render."""
    import ruby_positions as rp

    targets: list[tuple[int, int, str, str]] = []
    for item in items:
        row = int(item.get('line') or 0)
        offset = int(item.get('offset', -1))
        surface = str(item.get('surface') or '')
        kana = str(item.get('kana') or item.get('adopted_kana') or '').strip()
        if row <= 0 or offset < 0 or not surface or not kana:
            continue
        alignment = item.get('alignment') or []
        if (
            isinstance(alignment, list)
            and alignment
            and all(isinstance(p, dict) and p.get('kind') == 'okurigana_aligned' for p in alignment)
        ):
            for part in alignment:
                k_sub = str(part.get('kanji') or '')
                r_sub = str(part.get('kana') or '').strip()
                p_start = int(part.get('start', 0))
                if k_sub and r_sub:
                    targets.append((row, offset + p_start, k_sub, r_sub))
        else:
            targets.append((row, offset, surface, kana))
    if not targets:
        return text, 0
    extra_bases = tuple(sorted({base for _, _, base, _ in targets}))
    _, words = rp.index_text(text, extra_bases=extra_bases)
    by_key = {w.key: w for w in words}
    changes: dict[tuple[int, int, str], str] = {}
    for row, off, base, kana in targets:
        word = by_key.get((row, off, base))
        if word is not None:
            changes[word.key] = kana
    if not changes:
        return text, 0
    return rp.render(text, words, changes), len(changes)


class LexiconReport(Report):
    """Report subclass adding interactive ToggleSwitch selection and undoable apply-back for Step 3."""

    def __init__(self, page, title, work):
        self._page = page
        self._row_controls: list[tuple[dict, ToggleSwitch, W.QComboBox | None]] = []
        self.applied_count = 0
        super().__init__(page, title, work)
        self.apply_btn = PillButton('应用选中到歌词', variant='primary')
        self.apply_btn.hide()
        self.apply_btn.clicked.connect(self._on_apply_clicked)
        self.buttons.insertWidget(self.buttons.count() - 1, self.apply_btn)

    def receive(self, data, error):
        super().receive(data, error)
        if error or not isinstance(data, dict):
            return
        editor = getattr(self._page, 'edit', None)
        if editor is None:
            return
        actionable = [
            s for s in (data.get('suggestions') or [])
            if isinstance(s, dict) and s.get('status') in ('suggest', 'ambiguous')
        ]
        if not actionable:
            return
        scroll = W.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        holder = W.QWidget()
        v = W.QVBoxLayout(holder)
        v.setContentsMargins(8, 8, 8, 8)
        v.setSpacing(6)
        self._row_controls.clear()
        for item in actionable:
            row_box = W.QHBoxLayout()
            row_box.setSpacing(8)
            is_suggest = item.get('status') == 'suggest'
            sw = ToggleSwitch(
                is_suggest,
                f"第 {item['line']} 行 · {item['surface']}",
                hint=str(item.get('reason') or ''),
                parent=holder,
            )
            row_box.addWidget(sw, 0)
            combo: W.QComboBox | None = None
            if is_suggest:
                kana_lbl = W.QLabel(f"→  {item.get('adopted_kana', '')}", holder)
                kana_lbl.setProperty('role', 'mono')
                row_box.addWidget(kana_lbl, 0)
            else:
                combo = W.QComboBox(holder)
                combo.setMinimumWidth(130)
                for cand in item.get('candidates') or []:
                    k = str(cand.get('kana') or '').strip()
                    if k:
                        src = str(cand.get('source') or '').strip()
                        combo.addItem(f"{k}（{src}）" if src else k, k)
                row_box.addWidget(combo, 0)
            reason = W.QLabel(str(item.get('reason') or ''), holder)
            reason.setProperty('role', 'muted')
            reason.setWordWrap(True)
            row_box.addWidget(reason, 1)
            v.addLayout(row_box)
            self._row_controls.append((item, sw, combo))
        v.addStretch(1)
        scroll.setWidget(holder)
        self.tabs.insertTab(0, scroll, f'勾选回写 ({len(actionable)})')
        self.tabs.setCurrentIndex(0)
        self.apply_btn.show()

    def apply_selected(self) -> int:
        editor = getattr(self._page, 'edit', None)
        if editor is None or not self._row_controls:
            return 0
        chosen: list[dict] = []
        for item, sw, combo in self._row_controls:
            if not sw.isChecked():
                continue
            kana = str(combo.currentData() or '') if combo is not None else str(item.get('adopted_kana') or '')
            if not kana:
                continue
            entry = dict(item)
            entry['kana'] = kana
            if combo is not None:
                from reading_lexicon import _compute_okurigana_alignment
                entry['alignment'] = _compute_okurigana_alignment(str(item.get('surface') or ''), kana)
            chosen.append(entry)
        if not chosen:
            return 0
        current = editor.toPlainText()
        updated, count = apply_lexicon_suggestions(current, chosen)
        if count <= 0 or updated == current:
            return 0
        replacer = getattr(self._page, '_replace_editor_text_undoable', None)
        if callable(replacer):
            replacer(updated)
        else:
            editor.setPlainText(updated)
        self.applied_count = count
        return count

    def _on_apply_clicked(self) -> None:
        try:
            count = self.apply_selected()
        except Exception as exc:
            self.status.setText(f'回写失败：{exc}')
            return
        if count <= 0:
            self.status.setText('未勾选可回写的建议项（或目标词位置已变动）')
            return
        self.status.setText(f'已回写 {count} 处注音到编辑器（支持 Ctrl+Z 一键撤回）')
        shell = getattr(self._page, 'shell', None)
        if shell is not None and hasattr(shell, 'toast'):
            shell.toast('词典校对已回写', f'已应用 {count} 处注音，支持 Ctrl+Z 撤回。', tone='ok')
        self.accept()


def lexicon(page):
    path=choose(page,'选择读音校对词典')
    if path:
        text=page.edit.toPlainText()
        def work(progress):
            from reading_lexicon import analyze_lyrics
            return analyze_lyrics(text,json.loads(Path(path).read_text(encoding='utf-8-sig')))
        LexiconReport(page,'词典校对 · 勾选后可回写歌词',work).exec()


def lexicon_from_personal(page):
    import lyric_files
    dictionary = dict(lyric_files.load_preferences().get('dictionary', {}))
    entries = personal_dict_to_lexicon_entries(dictionary)
    if not entries:
        shell = getattr(page, 'shell', None)
        if shell is not None and hasattr(shell, 'toast'):
            shell.toast('个人注音词典为空', '请先在「个人注音词典」或改音栏存入词条。', tone='warn')
        return
    text = page.edit.toPlainText()
    def work(progress):
        from reading_lexicon import analyze_lyrics
        return analyze_lyrics(text, entries)
    LexiconReport(page, f'个人词典校对（{len(entries)} 条）· 勾选可回写', work).exec()


def environment(page,hashes=False):
    def work(progress):
        from portable_check import check_portable
        return check_portable(ROOT,verify_hashes=hashes,progress=progress)
    Report(page,'便携环境自检',work).exec()


def export_song_archive_ui(page):
    import workflow_state as ws

    ctx = page.ctx
    default_name = f"{ctx.song_title or 'song'}_archive.zip"
    target = new_file(page, '打包单曲便携归档', Path(ctx.working_dir()) / default_name, 'ZIP 归档 (*.zip)')
    if not target:
        return
    inc_video = False
    if (ctx.get_extra('karaoke_video') or {}).get('path'):
        ans = W.QMessageBox.question(
            page,
            '是否包含背景视频？',
            '是否把背景视频也一并打入归档 ZIP？（背景视频通常较大，默认仅打包音频、歌词、模板与样式）',
            W.QMessageBox.StandardButton.Yes | W.QMessageBox.StandardButton.No,
            W.QMessageBox.StandardButton.No,
        )
        inc_video = ans == W.QMessageBox.StandardButton.Yes
    stop = threading.Event()

    def work(progress):
        return ws.export_project_archive(
            ctx,
            target,
            include_video=inc_video,
            include_exports=False,
            progress=progress,
            cancelled=stop.is_set,
        )

    Report(page, '打包单曲便携归档', work, cancel=stop).exec()


def import_song_archive_ui(page):
    import workflow_state as ws

    src = choose(page, '选择单曲归档 (.zip)', 'ZIP 归档 (*.zip)', str(page.ctx.working_dir()))
    if not src:
        return
    dest = W.QFileDialog.getExistingDirectory(page, '选择解压保存的目标文件夹', str(page.ctx.working_dir()))
    if not dest:
        return
    target_dir = Path(dest) / Path(src).stem
    try:
        res = ws.import_project_archive(src, target_dir)
        page.ctx.open_project(res['project_file'])
        page.refresh()
        if getattr(page, 'shell', None) is not None and hasattr(page.shell, 'toast'):
            page.shell.toast('已导入单曲归档', f"{res['song_title']}（恢复 {res['files_restored']} 个文件）", tone='ok')
    except Exception as exc:
        if getattr(page, 'shell', None) is not None and hasattr(page.shell, 'toast'):
            page.shell.toast('导入单曲归档失败', str(exc), tone='error')


def project_menu(page,button):
    menu=FrostedMenu(page)
    menu.add_header('工程与环境')
    menu.add_action('单曲自动工作流…',lambda:Runner(page).exec(),'制定计划、生成工程或从断点继续')
    menu.add_action('批量建歌…',lambda:BatchProjects(page).exec(),'扫描歌曲子目录，可复用样式模板与批量执行')
    menu.add_separator()
    menu.add_action('打包单曲归档 (.zip)…',lambda:export_song_archive_ui(page),'打包单曲音频、歌词、样式与相对路径清单')
    menu.add_action('导入单曲归档 (.zip)…',lambda:import_song_archive_ui(page),'解压便携归档并自动重连素材路径')
    menu.add_separator()
    menu.add_action('便携环境自检',lambda:environment(page))
    menu.add_action('环境及模型完整性检查',lambda:environment(page,True),'包含模型 SHA-256 校验，耗时较长')
    menu.popup_under(button)


class BatchProjects(W.QDialog):
    """Create only from the read-only preview currently shown to the user, with optional resumable batch queue."""

    _run_progress = QtCore.Signal(str)
    _run_song_done = QtCore.Signal(object)
    _run_finished = QtCore.Signal(object, str)

    def __init__(self, page):
        super().__init__(page)
        self.setWindowTitle('批量建歌与队列执行')
        self.resize(690, 560)
        self.page = page
        self._queue_preview = None
        self.base = page.ctx.project_dir or Path.home()
        self.plan = None
        self._running = False
        self._pause_ev = threading.Event()
        self._cancel_ev = threading.Event()

        root_lay = W.QVBoxLayout(self)
        root_lay.setSpacing(10)

        card = GlassCard('批量建歌', hint='每个歌曲一个子文件夹。新工程另存，只引用原素材，不复制、不出片。')
        root_lay.addWidget(card)
        self.fields = {}
        for key, label in (
            ('source', '歌曲总目录'), ('output', '新工程保存到'), ('template', '字幕样式模板（可选）'),
        ):
            row = W.QHBoxLayout()
            row.addWidget(W.QLabel(label))
            field = W.QLineEdit()
            field.setObjectName('batch_' + key)
            field.textChanged.connect(self.reset_plan)
            self.fields[key] = field
            row.addWidget(field, 1)
            button = PillButton('选择', variant='soft')
            button.clicked.connect(lambda _, k=key, title=label: self.pick(k, title))
            row.addWidget(button)
            card.body.addLayout(row)
        self.status = W.QLabel('先查看计划。多个候选不会自动绑定。')
        self.status.setWordWrap(True)
        card.body.addWidget(self.status)
        bar = W.QHBoxLayout()
        preview = PillButton('查看计划', variant='soft')
        preview.clicked.connect(self.preview)
        bar.addWidget(preview)
        self.create_button = PillButton('创建工程', variant='primary')
        self.create_button.setEnabled(False)
        self.create_button.clicked.connect(self.create)
        bar.addWidget(self.create_button)
        bar.addStretch(1)
        card.body.addLayout(bar)

        # Optional Resumable Batch Execution Queue (B7a)
        q_card = GlassCard('批量执行队列（可选）', hint='对「新工程保存到」目录内的歌曲工程依次执行所选步骤，支持暂停、取消与断点续跑。')
        root_lay.addWidget(q_card, 1)
        step_row = W.QHBoxLayout()
        step_row.setSpacing(10)
        self.step_switches = {
            'separate': ToggleSwitch(False, '伴奏分离'),
            'align': ToggleSwitch(False, '自动打轴'),
            'export_ass': ToggleSwitch(True, '导出 ASS'),
            'export_srt': ToggleSwitch(False, '导出 SRT'),
            'export_vtt': ToggleSwitch(False, '导出 VTT'),
        }
        for sw in self.step_switches.values():
            step_row.addWidget(sw)
        step_row.addStretch(1)
        q_card.body.addLayout(step_row)

        ctrl_row = W.QHBoxLayout()
        self.sw_skip_done = ToggleSwitch(True, '断点续跑（跳过已完成）')
        self.btn_run_queue = PillButton('开始批量执行', variant='primary')
        self.btn_run_queue.clicked.connect(self.start_batch_run)
        self.btn_pause_queue = PillButton('暂停', variant='soft')
        self.btn_pause_queue.setVisible(False)
        self.btn_pause_queue.clicked.connect(self.toggle_pause_run)
        self.btn_cancel_queue = PillButton('取消', variant='ghost')
        self.btn_cancel_queue.setVisible(False)
        self.btn_cancel_queue.clicked.connect(self.cancel_batch_run)
        ctrl_row.addWidget(self.sw_skip_done)
        ctrl_row.addStretch(1)
        preview_queue = PillButton('只读预览任务', variant='soft')
        preview_queue.clicked.connect(self.preview_queue)
        review_queue = PillButton('到第④步复核', variant='soft')
        review_queue.clicked.connect(self.open_timing_review)
        approve_queue = PillButton('确认所选已保存轴', variant='soft')
        approve_queue.clicked.connect(self.confirm_timing_review)
        ctrl_row.addWidget(preview_queue)
        ctrl_row.addWidget(self.btn_run_queue)
        ctrl_row.addWidget(self.btn_pause_queue)
        ctrl_row.addWidget(self.btn_cancel_queue)
        q_card.body.addLayout(ctrl_row)
        review_row = W.QHBoxLayout()
        review_row.addWidget(review_queue)
        review_row.addWidget(approve_queue)
        review_row.addStretch(1)
        q_card.body.addLayout(review_row)

        self.run_status = W.QLabel('创建工程后（或直接选择已有批量工程目录），可在此批量执行。')
        self.run_status.setProperty('role', 'subtitle')
        self.run_status.setWordWrap(True)
        q_card.body.addWidget(self.run_status)

        self.run_tree = W.QTreeWidget()
        self.run_tree.setHeaderLabels(['歌曲', '状态', '明细'])
        self.run_tree.setRootIsDecorated(False)
        self.run_tree.setMinimumHeight(110)
        self.run_tree.header().setSectionResizeMode(0, W.QHeaderView.ResizeMode.ResizeToContents)
        self.run_tree.header().setSectionResizeMode(1, W.QHeaderView.ResizeMode.ResizeToContents)
        self.run_tree.header().setSectionResizeMode(2, W.QHeaderView.ResizeMode.Stretch)
        q_card.body.addWidget(self.run_tree, 1)

        self._run_progress.connect(self.run_status.setText)
        self._run_song_done.connect(self._append_run_row)
        self._run_finished.connect(self._on_batch_run_finished)

    def _selected_steps(self) -> list[str]:
        return [k for k, sw in self.step_switches.items() if sw.isChecked()]

    def preview_queue(self):
        if self._running:
            return
        from batch_projects import preview_batch_projects
        target_dir = self.fields['output'].text().strip()
        steps = self._selected_steps()
        self._queue_preview = None
        if not target_dir or not Path(target_dir).is_dir() or not steps:
            self.run_status.setText('请选择批量工程目录并勾选步骤。')
            return
        try:
            preview = preview_batch_projects(target_dir, steps=steps)
        except (OSError, ValueError) as exc:
            self.run_status.setText(str(exc))
            return
        self._queue_preview = (target_dir, steps, preview)
        self.run_tree.clear()
        for item in preview['items']:
            self._append_run_row(item)
        self.run_status.setText('只读预览：未写入文件。核对各歌状态后再执行。')

    def _selected_project(self):
        row = self.run_tree.currentItem()
        value = row.data(0, QtCore.Qt.ItemDataRole.UserRole) if row else None
        return Path(value) if value else None

    def open_timing_review(self):
        project = self._selected_project()
        if self._running or project is None:
            return
        try:
            from qt_ui.shell import UtatsumugiWindow
            session = UtatsumugiWindow(initial_step='timing')
            session.ctx.open_project(project)
            session.go_to('timing')
            session.show()
            owner = self.page.window()
            windows = getattr(owner, '_batch_timing_windows', None)
            if windows is None:
                windows = owner._batch_timing_windows = []
            windows.append(session)
            session.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
            session.destroyed.connect(lambda *_: windows.remove(session) if session in windows else None)
            self.accept()
        except Exception as exc:
            self.run_status.setText(f'无法打开逐字打轴：{exc}')

    def confirm_timing_review(self):
        project = self._selected_project()
        if self._running or project is None:
            return
        from batch_projects import approve_batch_timing, timing_review_snapshot
        try:
            snapshot = timing_review_snapshot(project)
            dialog = W.QDialog(self)
            dialog.setWindowTitle('只确认这一首的已保存时间轴')
            dialog.resize(680, 500)
            layout = W.QVBoxLayout(dialog)
            heading = W.QLabel('请先在第④步听检并保存。下方是即将确认的文件原文。')
            heading.setWordWrap(True)
            layout.addWidget(heading)
            location = W.QLabel(snapshot['path'])
            location.setWordWrap(True)
            layout.addWidget(location)
            transcript = W.QPlainTextEdit()
            transcript.setReadOnly(True)
            transcript.setPlainText(snapshot['text'])
            layout.addWidget(transcript)
            buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok | W.QDialogButtonBox.StandardButton.Cancel)
            buttons.button(W.QDialogButtonBox.StandardButton.Ok).setText('我已复核，确认本首')
            buttons.button(W.QDialogButtonBox.StandardButton.Cancel).setDefault(True)
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout.addWidget(buttons)
            if dialog.exec() == W.QDialog.DialogCode.Accepted:
                approve_batch_timing(project, expected_sha256=snapshot['sha256'])
                self.preview_queue()
        except (OSError, ValueError) as exc:
            self.run_status.setText(str(exc))

    def start_batch_run(self):
        if self._running:
            return
        target_dir = self.fields['output'].text().strip()
        if not target_dir or not Path(target_dir).is_dir():
            self.run_status.setText('请先选择有效的「新工程保存到」批量工程目录。')
            return
        steps = self._selected_steps()
        if not steps:
            self.run_status.setText('请至少勾选一个执行步骤。')
            return
        from batch_projects import preview_batch_projects, run_batch_projects
        if self._queue_preview is None:
            self.run_status.setText('请先点击「只读预览任务」。')
            return
        try:
            fresh = preview_batch_projects(target_dir, steps=steps)
        except (OSError, ValueError) as exc:
            self.run_status.setText(str(exc))
            return
        if self._queue_preview != (target_dir, steps, fresh):
            self._queue_preview = None
            self.run_status.setText('队列已变动，请重新预览任务。')
            return
        self._queue_preview = None

        self._pause_ev = threading.Event()
        self._cancel_ev = threading.Event()
        pause_ev, cancel_ev = self._pause_ev, self._cancel_ev
        skip_done = self.sw_skip_done.isChecked()
        self._running = True
        self.run_tree.clear()
        self.btn_run_queue.setEnabled(False)
        self.btn_pause_queue.setText('暂停')
        self.btn_pause_queue.setEnabled(True)
        self.btn_pause_queue.setVisible(True)
        self.btn_cancel_queue.setEnabled(True)
        self.btn_cancel_queue.setVisible(True)
        self.run_status.setText('正在启动批量队列…')

        def _work():
            try:
                res = run_batch_projects(
                    target_dir,
                    steps=steps,
                    skip_completed=skip_done,
                    pause_event=pause_ev,
                    cancel_event=cancel_ev,
                    progress=lambda msg: self._run_progress.emit(str(msg)),
                    on_song_done=lambda item: self._run_song_done.emit(item),
                )
                self._run_finished.emit(res, '')
            except Exception as exc:
                self._run_finished.emit(None, str(exc))

        threading.Thread(target=_work, daemon=True).start()

    def toggle_pause_run(self):
        if not self._running:
            return
        if self._pause_ev.is_set():
            self._pause_ev.clear()
            self.btn_pause_queue.setText('暂停')
            self.run_status.setText('已恢复批量执行…')
        else:
            self._pause_ev.set()
            self.btn_pause_queue.setText('继续')
            self.run_status.setText('已暂停（当前单曲步骤完成后挂起）…')

    def cancel_batch_run(self):
        if not self._running:
            return
        self._cancel_ev.set()
        self._pause_ev.clear()
        self.btn_cancel_queue.setEnabled(False)
        self.btn_pause_queue.setEnabled(False)
        self.run_status.setText('正在取消批量队列…')

    def _append_run_row(self, item):
        if not isinstance(item, dict):
            return
        labels = {'done': '✓ 完成', 'skipped': '○ 跳过', 'error': '✕ 失败',
                  'cancelled': '⚠ 已取消', 'needs_review': '待复核', 'partial': '部分完成',
                  'preview': '只读预览'}
        row = W.QTreeWidgetItem([str(item.get('title', '')),
                                 labels.get(item.get('status', ''), str(item.get('status', ''))),
                                 str(item.get('reason', ''))])
        row.setData(0, QtCore.Qt.ItemDataRole.UserRole, str(item.get('project', '')))
        self.run_tree.addTopLevelItem(row)

    def _on_batch_run_finished(self, res, err):
        self._running = False
        self.btn_run_queue.setEnabled(True)
        self.btn_pause_queue.setVisible(False)
        self.btn_cancel_queue.setVisible(False)
        if err or not isinstance(res, dict):
            self.run_status.setText('批量执行失败：' + (err or '未知错误'))
            return
        counts = res.get('counts') or {}
        summary = (
            f"批量队列已{'取消' if res.get('cancelled') else '完成'}："
            f"完成 {counts.get('done', 0)} · 待复核 {counts.get('needs_review', 0)} · 部分完成 {counts.get('partial', 0)} · 跳过 {counts.get('skipped', 0)} · 失败 {counts.get('error', 0)}"
        )
        self.run_status.setText(summary)

    def closeEvent(self, event):
        if self._running:
            self.run_status.setText('批量队列正在运行，请先点击「取消」停止后再关闭。')
            event.ignore()
            return
        super().closeEvent(event)

    def reset_plan(self):
        if self.plan is not None:
            self.plan = None
            self.create_button.setEnabled(False)
            self.status.setText('位置或模板已改，请重新查看计划。')

    def pick(self, key, title):
        field = self.fields[key]
        initial = field.text().strip() or str(self.base)
        path = (choose(self, title, initial=initial) if key == 'template'
                else W.QFileDialog.getExistingDirectory(self, title, initial))
        if path:
            field.setText(path)

    def preview(self):
        from batch_projects import plan_projects
        paths = {k: f.text().strip() for k, f in self.fields.items()}
        self.reset_plan()
        if not (paths['source'] and paths['output']):
            self.status.setText('请选择歌曲总目录和新工程的保存位置。')
            return
        report = Report(self, '批量建歌 · 计划', lambda progress: plan_projects(
            paths['source'], paths['output'], template=paths['template'], progress=progress))
        report.exec()
        plan = report.result_data
        if not plan:
            self.status.setText('没有可用计划，请检查预览报告中的提示。')
            return
        count = sum(plan['counts'].get(k, 0) for k in ('ready', 'review'))
        review = plan['counts'].get('review', 0)
        self.plan = plan
        self.create_button.setEnabled(count > 0)
        self.create_button.setText(f'创建 {count} 个工程' if count else '创建工程')
        self.status.setText(f'{count} 个可创建，其中 {review} 个需核对素材。')

    def create(self):
        from batch_projects import create_projects
        if self.plan is None:
            return
        plan = self.plan
        report = Report(self, '批量建歌 · 结果', lambda progress: create_projects(plan, progress=progress))
        report.exec()
        self.reset_plan()
        self.create_button.setText('创建工程')
        if report.result_data:
            r = report.result_data
            self.status.setText(f"已创建 {r['counts'].get('created', 0)} 个工程：{r['output']}")
        else:
            self.status.setText('未完成，请检查报告并重新查看计划。')


def needs_review_confirmation(path) -> tuple[bool, str]:
    """Return (True, reason) when a runner_state.json is paused at human_review."""
    try:
        state = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return False, ''
    if not isinstance(state, dict):
        return False, ''
    params = state.get('params') or {}
    if params.get('review_confirmed'):
        return False, ''
    hr = (state.get('steps') or {}).get('human_review') or {}
    if hr.get('status') == 'awaiting_confirmation':
        return True, str(hr.get('reason') or '当前断点停在注音/打轴人工核对阶段。')
    return False, ''


def resume_checked(path, progress, *, confirm_review: bool = False):
    from song_runner import resume_song
    state=json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if any(state['params'].get(k) for k in ('render_mad','deliver_enabled')):
        raise ValueError('此断点包含渲染或交付，请在命令行确认任务后继续。')
    if Path(state['work_dir']).resolve()!=Path(path).resolve().parent or Path(state['state_file']).resolve()!=Path(path).resolve():
        raise ValueError('断点位置与工作目录不符')
    p_ov = {'review_confirmed': True} if confirm_review else None
    return resume_song(path,params_override=p_ov,progress=progress)


class Runner(W.QDialog):
    def __init__(self,page):
        super().__init__(page)
        self.ctx=page.ctx
        self.setWindowTitle('单曲自动工作流')
        self.resize(720,440)
        card=GlassCard('单曲自动工作流',hint='使用当前单曲清单，保留已有时间轴与伴奏。运行会新建目录，不生成成片。恢复断点将沿用其原配置，产物留在工作目录。')
        W.QVBoxLayout(self).addWidget(card)
        card.body.addWidget(W.QLabel(self.ctx.song_title or '当前单曲'))
        self.paths={}
        for key,label in [('materials_plan','MAD 素材方案'),('lexicon','个人读音词典')]:
            line=W.QHBoxLayout()
            field=W.QLineEdit()
            field.setPlaceholderText(label+'（可选）')
            self.paths[key]=field
            btn=PillButton('选择',variant='soft')
            btn.clicked.connect(lambda _,f=field,l=label:f.setText(choose(self,l) or f.text()))
            line.addWidget(field)
            line.addWidget(btn)
            card.body.addLayout(line)
        self.flags={}
        for key,label in [
            ('auto_timing','缺轴时生成初稿'),
            ('require_review','注音/自动打轴后暂停等待人工核对'),
            ('export_ae_jsx','导出 AE 字幕脚本'),
            ('export_n3proj','导出 NicoKara 工程（不需要模板）'),
            ('qc_gates','生成后质检'),
        ]:
            sw=ToggleSwitch(key == 'require_review',label,parent=card)
            self.flags[key]=sw
            card.body.addWidget(sw)
        self.sep=W.QComboBox()
        self.sep.addItem('不自动分离伴奏','')
        self.sep.addItem('缺少时生成伴奏和留和声版','both')
        card.body.addWidget(self.sep)
        import nle_launcher
        self.open_in=W.QComboBox()
        self.open_in.addItem('完成后不打开外部软件','')
        for info in nle_launcher.available_tools():
            tag='✓ 已检测' if info['found'] else '未安装'
            short={'after_effects':'ae','premiere':'pr','audition':'au','davinci':'davinci','nicokara':'nicokara'}.get(info['key'],info['key'])
            self.open_in.addItem(f"完成后用 {info['label']} 打开（{tag}）", short)
        card.body.addWidget(self.open_in)
        bar=W.QHBoxLayout()
        for title,mode in [('查看计划','plan'),('新建并执行','run'),('恢复断点…','resume')]:
            b=PillButton(title,variant='primary' if mode=='run' else 'soft')
            b.clicked.connect(lambda _,m=mode:self.launch(m))
            bar.addWidget(b)
        card.body.addLayout(bar)

    def launch(self,mode):
        if mode=='resume':
            state=choose(self,'打开可信的 runner_state.json','断点 (runner_state.json)')
            if not state:
                return
            confirm_review = False
            awaiting, reason = needs_review_confirmation(state)
            if awaiting:
                ans = W.QMessageBox.question(
                    self,
                    '确认已完成人工核对',
                    f"{reason}\n\n是否已核对完注音与打轴并放行后续字幕/工程步骤？",
                    W.QMessageBox.StandardButton.Yes | W.QMessageBox.StandardButton.No,
                    W.QMessageBox.StandardButton.Yes,
                )
                if ans != W.QMessageBox.StandardButton.Yes:
                    return
                confirm_review = True
            work=lambda progress:resume_checked(state,progress,confirm_review=confirm_review)
        else:
            manifest=deepcopy(self.ctx.to_dict())
            base=self.ctx.project_dir or Path.cwd()
            opts={k:f.text().strip() or None for k,f in self.paths.items()}
            opts.update({k:f.isChecked() for k,f in self.flags.items()})
            preview_script=getattr(self.ctx,'preview_script',None)
            if opts['export_n3proj'] and callable(preview_script) and preview_script(self.ctx.timed_lrc):
                self.ctx_error_unsaved()
                return
            opts.update(base_dir=base,auto_separate=self.sep.currentData(),open_in=self.open_in.currentData() or '')
            if mode=='run':
                directory=W.QFileDialog.getExistingDirectory(self,'选择工作目录的上级文件夹',str(base))
                if not directory:
                    return
                dest=Path(directory)/datetime.now().strftime('workflow_%Y%m%d_%H%M%S_%f')
            def work(progress):
                from song_runner import plan_song,run_song
                for key in ('materials_plan','lexicon'):
                    if opts[key] and not Path(opts[key]).is_file():
                        raise ValueError('文件不可用 '+opts[key])
                if mode=='plan':
                    return plan_song(manifest,**opts)
                return run_song(manifest,dest,progress=progress,**opts)
        Report(self,self.windowTitle(),work).exec()

    def ctx_error_unsaved(self):
        W.QMessageBox.warning(self,'主歌词字形尚未保存',
                              '请在第 3 步另存带字形设置的编辑稿，再从该稿生成 NicoKara 工程。')


def subtitle_menu(studio,button):
    menu=FrostedMenu(studio)
    menu.add_header('字幕工具')
    for label,mode in [('检查 ASS 实际画面…','pixels'),('导出 AE 字幕脚本 (.jsx)…','ae'),
                       ('导出 SRT 字幕 (.srt)…','srt'),('导出 WebVTT 字幕 (.vtt)…','vtt'),
                       ('复制简介时间戳（B站 / YouTube）','timestamps')]:
        menu.add_action(label,lambda m=mode:subtitle_action(studio,m))
    menu.add_separator()
    for label,mode in [('保存当前 Nico 样式…','save_nico'),('导出 Nico 样式组…','save_nico_group'),('保存 ASS 样式与声部配色…','save'),
                       ('导入样式预设…','load')]:
        menu.add_action(label,lambda m=mode:subtitle_action(studio,m))
    menu.popup_under(button)


def _write_nico_style_file(path, payload):
    from tempfile import TemporaryDirectory
    import atomic_files

    target = Path(path)
    with TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp)
        (stage / target.name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf8')
        atomic_files.publish_new_files(stage, target.parent, [target.name])


def _save_nico_style(studio, path):
    import nico_style_transfer as transfer

    _write_nico_style_file(path, transfer.export_style(studio.nico_config(persist=False)))
    studio.status.setText('已保存当前 Nico 样式与排版间距，不含声部分配和文件路径。')


def _choose_nico_group(studio, title, names, *, active=None, layout_changes=None, preflight=None):
    dialog = W.QDialog(studio)
    dialog.setWindowTitle(title)
    box = W.QVBoxLayout(dialog)
    box.addWidget(W.QLabel('勾选需要的样式。导入只添加新样式，不替换或切换当前样式。'))
    rows = W.QListWidget()
    box.addWidget(rows)
    for i, name in enumerate(names):
        item = W.QListWidgetItem(name)
        item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(QtCore.Qt.CheckState.Checked if i == active else QtCore.Qt.CheckState.Unchecked)
        rows.addItem(item)
    shared = W.QCheckBox('同时应用共享排版间距（影响本曲所有样式）')
    if layout_changes:
        box.addWidget(shared)
        details = W.QPlainTextEdit('\n'.join(layout_changes))
        details.setReadOnly(True)
        details.setMaximumHeight(105)
        box.addWidget(details)
    if preflight is not None:
        report = W.QPlainTextEdit()
        report.setObjectName("nicoGroupPreflight")
        report.setReadOnly(True)
        box.addWidget(report)
    buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok | W.QDialogButtonBox.StandardButton.Cancel)
    box.addWidget(buttons)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)

    def selection():
        return [i for i in range(rows.count()) if rows.item(i).checkState() == QtCore.Qt.CheckState.Checked]

    def update():
        selected = selection()
        buttons.button(W.QDialogButtonBox.StandardButton.Ok).setEnabled(0 < len(selected) <= 64)
        if preflight is not None:
            report.setPlainText(preflight(selected))

    rows.itemChanged.connect(update)
    update()
    dialog.resize(520, 400)
    if dialog.exec() != W.QDialog.DialogCode.Accepted:
        return [], False
    return selection(), shared.isChecked()


def _nico_group_preflight(config, items, selected, families, variant_ready):
    """Preview against the active style without mutating the project."""
    import nico_style_transfer as transfer

    if not selected:
        return "勾选样式后查看字体与差异。"
    installed = {name.casefold() for name in families}
    lines = []
    for i in selected:
        item = items[i]
        style = item["style"]
        changes = [d for d in transfer.preview_style(config, item) if d.startswith("style.")]
        changes = [d for d in changes if not d.startswith("style.name")]
        lines.append(f"「{style['name']}」：相对当前样式 {len(changes)} 项不同；仅作为新样式添加。")
        for change in changes[:3]:
            lines.append(change.split("（", 1)[-1][:160])
        main = style["main_font"]
        roles = [("正文", main["font_name"]),
                 ("正文假名", main["kana_font_name"] or main["font_name"]),
                 ("正文英数", main["latin_font_name"] or main["font_name"]),
                 ("注音（使用时）", style["ruby_font"]["font_name"]),
                 ("罗马音（使用时）", style["romaji_font"]["font_name"])]
        missing = [f"{role}：{name}" for role, name in roles if name.casefold() not in installed]
        if missing:
            lines.append("本机 Qt 未找到字体，预览可能回退：" + "；".join(missing))
        else:
            lines.append("本机 Qt 可见上述字体；未检查字形覆盖或外部软件渲染。")
    lines.append("随包变体假名补充字体：" + ("Qt 已识别（仅扩展假名）" if variant_ready else "未确认可用"))
    lines.append("样式组不含标题字体；注音或罗马音是否显示由本曲设置决定。")
    return "\n".join(lines)


def _import_nico_group(studio, data):
    import nico_style_transfer as transfer

    items = transfer.validate_collection(data)
    cfg = studio.nico_config(persist=False)
    layout = [change for change in transfer.preview_style(cfg, items[0]) if change.startswith("layout.")]
    import hentaigana_font
    variant_ready = bool(hentaigana_font.qt_family())
    families = QtGui.QFontDatabase.families()
    selected, shared = _choose_nico_group(studio, '导入 Nico 样式组',
                                         [item['style']['name'] for item in items], layout_changes=layout,
                                         preflight=lambda selected: _nico_group_preflight(
                                             cfg, items, selected, families, variant_ready))
    if not selected:
        return
    updated = transfer.apply_collection(cfg, data, selected, include_layout=shared)
    extras = dict(studio.ctx.extras, nicokara_studio=updated.to_dict())
    studio.ctx.update(extras=extras, require_save=True)
    studio.last_style = studio.cache_key = None
    studio.refresh()
    studio._rebuild_compositor()
    studio.status.setText(f'已添加 {len(selected)} 个 Nico 样式，当前样式不变。')


def _import_nico_style(studio, data):
    from dataclasses import asdict
    import n3_model
    import nico_style_transfer as transfer

    cfg = studio.nico_config(persist=False)
    changes = transfer.preview_style(cfg, data)
    if not changes:
        studio.status.setText('当前 Nico 样式与导入文件相同。')
        return
    dialog = W.QMessageBox(studio)
    dialog.setWindowTitle('确认导入 Nico 样式')
    dialog.setText(f'将更新当前样式「{cfg.active_preset.name}」的 {len(changes)} 项设置。'
                   '保留其他样式、读音模式、提示点和本曲声部分配。')
    dialog.setInformativeText('\n'.join(changes[:5]))
    if len(changes) > 5:
        dialog.setDetailedText('\n'.join(changes))
    dialog.setStandardButtons(W.QMessageBox.StandardButton.Yes | W.QMessageBox.StandardButton.No)
    dialog.setDefaultButton(W.QMessageBox.StandardButton.No)
    if dialog.exec() != W.QMessageBox.StandardButton.Yes:
        return
    updated = transfer.apply_style(cfg, data)
    style = asdict(n3_model.config_to_karaoke_style(updated))
    ctx = studio.ctx
    ctx.update(extras=dict(ctx.extras, nicokara_studio=updated.to_dict(), ass_style=style), require_save=True)
    studio.last_style = None
    studio.cache_key = None
    studio.refresh()
    studio._rebuild_compositor()
    studio.status.setText('已应用 Nico 样式，请复核预览并重新检查整曲。')


def subtitle_action(studio,mode):
    try:
        ctx=studio.ctx
        if mode=='pixels':
            ass=choose(studio,'选择已导出的 ASS','ASS (*.ass)',ctx.exports.get('karaoke_ass',''))
            if not ass:
                return
            count,ok=W.QInputDialog.getInt(studio,'字幕画面检查','最多抽查的时间点数',24,1,300)
            if not ok:
                return
            def work(progress):
                from subtitle_pixels import inspect_subtitles
                return inspect_subtitles(ass,max_samples=count,progress=lambda i,n,s:progress(f'{i+1}/{n}  {s}'))
            Report(studio,'字幕像素检查',work).exec()
            return
        if mode=='ae':
            from dataclasses import asdict
            path=Path(studio.lrc.path())
            if not path.is_file():
                raise ValueError('请选择逐字 LRC')
            roles=studio.roles_for(path)
            fps,ok=W.QInputDialog.getItem(studio,'AE 字幕合成','帧率',['60','30','24','23.976'],0,False)
            if not ok:
                return
            output=new_file(studio,'导出 AE 字幕脚本',path.with_suffix('.jsx'),'ExtendScript (*.jsx)')
            if not output:
                return
            style=asdict(studio.style_data())
            nico_cfg=studio.nico_config(persist=False)
            def work(progress):
                from ae_lyrics import write_ae_jsx
                return write_ae_jsx(path,output,fps=float(fps),singer_roles=roles,nico_config=nico_cfg,**style)
            dlg=Report(studio,'导出 AE 可编辑字幕',work)
            dlg.exec()
            if dlg.result_data:
                ctx.update(exports={**ctx.exports,'ae_lyrics':output})
            return
        if mode in ('srt', 'vtt'):
            import karaoke
            path=Path(studio.lrc.path())
            if not path.is_file():
                raise ValueError('请选择逐字 LRC')
            reading=studio.style_data(persist=False).reading
            ext='srt' if mode=='srt' else 'vtt'
            flt='SubRip 字幕 (*.srt)' if ext=='srt' else 'WebVTT 字幕 (*.vtt)'
            output=new_file(studio,f'导出 {ext.upper()} 字幕',path.with_suffix('.'+ext),flt)
            if not output:
                return
            out_p=(karaoke.write_srt if ext=='srt' else karaoke.write_vtt)(path,output,reading=reading)
            ctx.update(exports={**ctx.exports,f'karaoke_{ext}':str(out_p)})
            studio.status.setText(f'已导出 {ext.upper()} 字幕：{out_p.name}')
            if getattr(studio,'shell',None) is not None and hasattr(studio.shell,'toast'):
                studio.shell.toast(f'已导出 {ext.upper()} 字幕',out_p.name,tone='ok')
            return
        if mode=='timestamps':
            import karaoke
            import lyrics as _lyrics
            path=Path(studio.lrc.path())
            if not path.is_file():
                raise ValueError('请选择逐字 LRC')
            text=_lyrics.read_draft(path)[0]
            stamps=karaoke.build_description_timestamps(text)
            W.QApplication.clipboard().setText(stamps)
            count=len([ln for ln in stamps.splitlines() if ln.strip()])
            studio.status.setText(f'已复制 {count} 条 B站 / YouTube 简介时间戳到剪贴板。')
            if getattr(studio,'shell',None) is not None and hasattr(studio.shell,'toast'):
                studio.shell.toast('已复制简介时间戳',f'共 {count} 条，可直接粘贴到投稿简介。',tone='ok')
            return
        import style_presets as presets
        if mode=='save_nico_group':
            import nico_style_transfer as transfer
            cfg = studio.nico_config(persist=False)
            selected, _ = _choose_nico_group(studio, '导出 Nico 样式组',
                                              [p.name for p in cfg.presets], active=cfg.active_preset_index)
            if selected:
                path = new_file(studio, '导出 Nico 样式组', 'nico-styles.json', 'JSON (*.json)')
                if path:
                    _write_nico_style_file(path, transfer.export_collection(cfg, selected))
                    studio.status.setText(f'已导出 {len(selected)} 个 Nico 样式及共享排版间距。')
            return
        if mode=='save_nico':
            path=new_file(studio,'保存当前 Nico 样式','nico-style.json','JSON (*.json)')
            if path:
                _save_nico_style(studio,path)
            return
        if mode=='save':
            path=new_file(studio,'保存样式预设','style.json','JSON (*.json)')
            if path:
                studio.style_data()
                presets.save_preset_file(presets.extract_preset_from_project(ctx.to_dict()),path)
                studio.status.setText('已保存预设，仅包含样式与声部配色。')
            return
        path=choose(studio,'导入样式预设')
        if not path:
            return
        with Path(path).open('rb') as source:
            raw = source.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError('样式文件超过 4 MiB')
        data=json.loads(raw.decode('utf-8-sig'))
        if isinstance(data,dict) and data.get('schema')=='utatsumugi.nico_style_collection.v1':
            _import_nico_group(studio,data)
            return
        if isinstance(data,dict) and data.get('schema')=='utatsumugi.nico_style.v1':
            _import_nico_style(studio,data)
            return
        old=ctx.get_extra('singer_roles') or {}
        preview=presets.preview_import(presets.validate_preset(data),current_style=studio.style_data(persist=False),
                                       current_singer_roles=old or None)
        payload=preview['apply_payload']
        extras=dict(ctx.extras,ass_style=payload['ass_style'])
        incoming=payload['new_song_singer_roles']
        if incoming is not None:
            allowed={r['id'] for r in incoming['roles']}
            incoming['assignments']={k:v for k,v in old.get('assignments',{}).items() if v in allowed}
            if old.get('signature'):
                incoming['signature']=old['signature']
            extras['singer_roles']=incoming
        message='样式变化\n'+'\n'.join(f"{d['label']}    {d['current']} → {d['incoming']}" for d in preview['style_diff'] if d['changed'])
        if incoming is not None:
            message+='\n保留同 ID 的当前歌曲声部分配，移除无对应声部的分配。'
        if incoming is not None:
            message+='\n声部配色：'+'、'.join(r['name'] for r in incoming['roles'])
        message+='\n'+'\n'.join(w['message'] for w in preview['compatibility']['warnings'])
        if W.QMessageBox.question(studio,'确认导入预设',message)!=W.QMessageBox.StandardButton.Yes:
            return
        # A saved native config takes precedence on reload. Synchronize the
        # compatible fields now so importing a legacy preset survives reopen.
        import n3_model
        import karaoke
        cfg=deepcopy(studio.nico_config(persist=False))
        n3_model.apply_karaoke_style(cfg,karaoke.Style(**payload['ass_style']))
        extras['nicokara_studio']=cfg.to_dict()
        ctx.update(extras=extras,require_save=True)
        studio.last_style=None
        studio.cache_key=None
        studio.refresh()
        studio.status.setText('已应用样式预设，请预览并重新导出 ASS。')
    except Exception as exc:
        studio.status.setText(str(exc))

