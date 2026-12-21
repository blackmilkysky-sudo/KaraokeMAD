"""MAD quality report. Checks a snapshot and seeks the editor to flagged frames."""
from copy import deepcopy
import json
from pathlib import Path
import threading

from PySide6 import QtCore, QtWidgets as W
from qt_ui.widgets import GlassCard, PillButton
from qt_ui.theme import THEME
import quality


class QualityDialog(W.QDialog):
    finished_check=QtCore.Signal(object,str)
    progress=QtCore.Signal(int,int)
    sheet_done=QtCore.Signal(str)

    def __init__(self,editor):
        super().__init__(editor)
        self.setWindowTitle('MAD · 输出前检查')
        self.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        self.setObjectName('MadQualityDialog')
        self.setStyleSheet(f'QDialog#MadQualityDialog {{ background-color: {THEME.tokens.bg_canvas_top}; }}')
        self.resize(970,530)
        self.editor=editor
        self.project=deepcopy(editor.session.project)
        self.library=deepcopy(editor.shot_library)
        self.stop=threading.Event()
        self.running=False
        self.previews={}
        layout=W.QVBoxLayout(self)
        card=GlassCard('镜头与转场检查',hint='双击任一条目定位，检查结果不会改动工程。角色匹配和角标提示需人工复核。')
        layout.addWidget(card)
        self.summary=W.QLabel()
        self.summary.setWordWrap(True)
        card.body.addWidget(self.summary)
        self.list=W.QTreeWidget()
        self.list.setHeaderLabels(['时间','片段','镜头','类型','检查结果'])
        self.list.setRootIsDecorated(False)
        self.list.itemDoubleClicked.connect(self.jump)
        self.list.setSelectionMode(W.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.itemSelectionChanged.connect(self.selection_changed)
        self.list.currentItemChanged.connect(self.selection_changed)
        content=W.QHBoxLayout()
        content.addWidget(self.list,1)
        self.frame=W.QLabel()
        self.frame.setFixedSize(320,180)
        self.frame.hide()
        content.addWidget(self.frame)
        card.body.addLayout(content,1)
        self.detail=W.QLabel()
        self.detail.setWordWrap(True)
        card.body.addWidget(self.detail)
        self.status=W.QLabel()
        self.status.setWordWrap(True)
        card.body.addWidget(self.status)
        buttons=W.QHBoxLayout()
        self.deep=PillButton('逐镜检查源帧',variant='primary')
        self.deep.clicked.connect(self.scan)
        self.save=PillButton('另存报告',variant='soft')
        self.save.clicked.connect(self.write)
        self.cancel=PillButton('关闭',variant='ghost')
        self.cancel.clicked.connect(self.reject)
        buttons.addWidget(self.deep)
        buttons.addWidget(self.save)
        self.cue_button=PillButton('歌词画面拼图',variant='soft')
        self.cue_button.setToolTip('按歌词关键词的时间点提取对应源帧，另存为 PNG')
        self.cue_button.clicked.connect(self.export_cues)
        self.sheet_done.connect(self.finish_sheet)
        buttons.addWidget(self.cue_button)
        self.exclude=PillButton('另存方案并避开所选镜头',variant='soft')
        self.exclude.clicked.connect(self.export_exclusions)
        self.exclude.setEnabled(False)
        buttons.addWidget(self.exclude)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel)
        card.body.addLayout(buttons)
        self.progress.connect(lambda n,total:self.status.setText(f'正在检查第 {n+1} / {total} 段…'))
        self.finished_check.connect(self.receive)
        self.receive(quality.inspect(self.project,self.library),'')

    def export_cues(self):
        path,_=W.QFileDialog.getSaveFileName(self,'另存歌词画面拼图','lyric-cues.png','PNG (*.png)',
                                              options=W.QFileDialog.Option.DontConfirmOverwrite)
        if not path:
            return
        self.start_task()
        def run():
            try:
                n=quality.cue_sheet(self.project,self.report,path,self.progress.emit,self.stop.is_set)
                self.sheet_done.emit(f'已保存 {n} 个歌词时间点的源帧。'+path)
            except Exception as exc:
                self.sheet_done.emit(str(exc))
        threading.Thread(target=run,daemon=True).start()

    def finish_sheet(self,message):
        self.finish_task()
        self.status.setText(message)

    def start_task(self):
        self.running=True
        self.stop.clear()
        self.cancel.setText('停止检查')
        self.deep.setEnabled(False)
        self.save.setEnabled(False)
        self.exclude.setEnabled(False)
        self.cue_button.setEnabled(False)

    def scan(self):
        self.start_task()
        def run():
            try:
                previews={}
                report=quality.inspect(self.project,self.library,True,self.progress.emit,self.stop.is_set,previews)
                self.previews=previews
                self.finished_check.emit(report,'')
            except Exception as exc:
                self.finished_check.emit(None,str(exc))
        threading.Thread(target=run,daemon=True).start()

    def finish_task(self):
        self.running=False
        self.cancel.setText('关闭')
        self.deep.setEnabled(True)
        self.save.setEnabled(True)
        self.cue_button.setEnabled(bool(getattr(self,'report',{}).get('lyric_cues')))
        self.selection_changed()

    def receive(self,report,error):
        self.finish_task()
        if error:
            self.status.setText(error)
            return
        self.report=report
        self.cue_button.setEnabled(bool(report.get('lyric_cues')))
        motion=report.get('motion_continuity',{})
        enabled=self.project.get('metadata',{}).get('cut_settings',{}).get('motion_continuity')
        detection=report.get('text_detection') or {}
        devices=[p.removesuffix('ExecutionProvider').replace('Dml','DirectML') for p in detection.get('used',())]
        device_text=(' · 文字检测 '+' → '.join(devices)) if devices else ''
        movement=(f"\n画面方向：同向 {motion['same']} · 相反 {motion['opposite']} · 证据不足 {motion['unknown']}（不跨乐段统计）"
                  if motion and (enabled or motion.get('comparable')) else "")
        marks = sum(m.get('kind') == 'lyric' for m in self.project.get('markers', []))
        cues = len(report.get('lyric_cues', []))
        vision = (self.project.get('metadata', {}).get('vision') or {}).get('enabled')
        cue_text = '无可识别意象' if vision else '意象未分析'
        if cues:
            cue_text = f"意象命中 {report.get('cue_matches',0)} / {cues}"
        roles = f"主角匹配 {report['target_matches']} / {report['compared']}" if report['compared'] else '主角未比对'
        self.summary.setText(f"共 {report['clips']} 段    ·    错误 {report['errors']} 项    ·    "
                             f"{roles} · 歌词标记 {marks} · {cue_text} · "
                             f"实查源帧 {report['checked_sources']} 段"+device_text+movement)
        self.list.clear()
        for i in report['issues']:
            kind={'error':'错误','review':'复核','warn':'提示'}[i['level']]
            item=W.QTreeWidgetItem([f"{i['seconds']:.3f} s",i['clip'],i['shot'],kind,i['message']])
            item.setData(0,QtCore.Qt.ItemDataRole.UserRole,i['frame'])
            self.list.addTopLevelItem(item)
        for col in range(4):
            self.list.resizeColumnToContents(col)
        if self.list.topLevelItemCount():
            self.list.setCurrentItem(self.list.topLevelItem(0))
        self.status.setText(('单击查看疑点源帧，可多选。双击定位时间线。' if report['issues'] else '当前检查未发现异常。')+
                            ('源帧检查不包含最终合成效果。' if report['checked_sources'] else '点击逐镜检查可查找片段首尾的异常切换、黑白帧和角标。'))

    def selection_changed(self):
        items=self.list.selectedItems()
        self.exclude.setEnabled(bool(items) and not self.running and bool(self.project['metadata'].get('assets')))
        self.frame.hide()
        self.detail.clear()
        if not items or self.running:
            return
        item=self.list.currentItem()
        if item not in items:
            item=items[0]
        row=self.list.indexOfTopLevelItem(item)
        if row<0 or row>=len(self.report['issues']):
            return
        issue=self.report['issues'][row]
        pos=issue['source_frame']
        location=f" · 源帧 {pos}" if pos is not None else ''
        self.detail.setText(f"镜头 {issue['shot']}{location}    {issue['message']}")
        image=quality.preview_for(self.project,issue,self.previews)
        if image is not None:
            from qt_ui.mad_editor import _pil_to_qpixmap
            self.frame.setPixmap(_pil_to_qpixmap(image.resize((320,180))))
            self.frame.show()

    def export_exclusions(self):
        keys={item.text(2) for item in self.list.selectedItems()}
        try:
            plan=quality.exclusion_plan(self.project,self.library,keys)
            path,_=W.QFileDialog.getSaveFileName(self,'避开所选镜头','reviewed-materials.json','JSON (*.json)',
                                                   options=W.QFileDialog.Option.DontConfirmOverwrite)
            if path:
                with Path(path).open('x',encoding='utf8') as f:
                    json.dump(plan,f,ensure_ascii=False,indent=2)
                self.status.setText(f'新方案避开 {len(keys)} 个镜头。请在自动初剪中导入，原工程已保留。')
        except (ValueError,OSError) as e:
            self.status.setText(str(e))

    def jump(self,item,column):
        if not self.running:
            self.editor.seek_frame(item.data(0,QtCore.Qt.ItemDataRole.UserRole))
            self.accept()

    def write(self):
        path,_=W.QFileDialog.getSaveFileName(self,'另存质检报告','mad_quality.json','JSON (*.json)',
                                              options=W.QFileDialog.Option.DontConfirmOverwrite)
        if path:
            try:
                with Path(path).open('x',encoding='utf8') as f:
                    json.dump(self.report,f,ensure_ascii=False,indent=2)
                self.status.setText('已保存 '+path)
            except OSError as e:
                self.status.setText(str(e))

    def reject(self):
        if self.running:
            self.stop.set()
            self.status.setText('等待当前镜头解码结束…')
        else:
            super().reject()



class TransitionDialog(W.QDialog):
    """Review an existing render against a read-only timeline snapshot."""
    completed=QtCore.Signal(object,str)
    progress=QtCore.Signal(str)

    def __init__(self,editor,video):
        super().__init__(editor)
        self.setWindowTitle('成片转场检查')
        self.resize(880,470)
        self.editor=editor
        self.project=deepcopy(editor.session.project)
        self.video=video
        self.running=False
        self.stop=threading.Event()
        self.report=None
        box=W.QVBoxLayout(self)
        card=GlassCard('切点与片尾',hint='请使用当前时间线导出的恒定帧率成片。双击疑点定位到编辑器。')
        box.addWidget(card)
        self.status=W.QLabel()
        self.status.setWordWrap(True)
        card.body.addWidget(self.status)
        self.list=W.QTreeWidget()
        self.list.setHeaderLabels(['秒','输出帧','片段','检查依据'])
        self.list.setRootIsDecorated(False)
        self.list.itemDoubleClicked.connect(self.jump)
        card.body.addWidget(self.list,1)
        actions=W.QHBoxLayout()
        self.save=PillButton('另存报告',variant='soft')
        self.save.clicked.connect(self.write)
        self.save.setEnabled(False)
        self.close_btn=PillButton('停止检查',variant='ghost')
        self.close_btn.clicked.connect(self.reject)
        actions.addWidget(self.save)
        actions.addStretch(1)
        actions.addWidget(self.close_btn)
        card.body.addLayout(actions)
        self.progress.connect(self.status.setText)
        self.completed.connect(self.receive)

    def start(self):
        self.running=True
        self.status.setText('正在读取成片…')
        def update(i,n,message):
            if self.stop.is_set():
                raise InterruptedError('已停止检查')
            self.progress.emit(f'{i+1}/{n}  {message}')
        def work():
            try:
                from transition_qc import inspect_transitions
                result=inspect_transitions(self.project,self.video,progress=update)
                self.completed.emit(result,'')
            except Exception as exc:
                self.completed.emit(None,str(exc))
        threading.Thread(target=work,daemon=True).start()

    def receive(self,report,error):
        self.running=False
        self.close_btn.setText('关闭')
        if self.stop.is_set():
            self.reject()
            return
        if error:
            self.status.setText(error)
            return
        self.report=report
        self.save.setEnabled(True)
        state = "检查完成" if report.get("coverage_complete", True) else "有未核验的画面"
        self.status.setText(f"{state}，已查 {report['checked_boundaries']} 个切点，{report['finding_count']} 处疑点。"
                            +' '.join(report['warnings']))
        for hit in report['findings']:
            item=W.QTreeWidgetItem([str(hit['seconds']),str(hit['output_frame']),hit['clip_id'],hit['basis']])
            item.setToolTip(3,hit['basis']+'  '+hit.get('confidence_note',''))
            self.list.addTopLevelItem(item)

    def jump(self,item,column):
        self.editor.seek_frame(round(float(item.text(0))*self.editor.session.fps))
        self.accept()

    def write(self):
        name,_=W.QFileDialog.getSaveFileName(self,'另存转场检查报告','transitions.json','JSON (*.json)',
                                              options=W.QFileDialog.Option.DontConfirmOverwrite)
        if name:
            try:
                with Path(name).open('x',encoding='utf8') as stream:
                    json.dump(self.report,stream,ensure_ascii=False,indent=2)
                self.status.setText('已保存 '+name)
            except OSError as exc:
                self.status.setText(str(exc))

    def reject(self):
        if self.running:
            self.stop.set()
            self.status.setText('等待当前窗口解码结束…')
        else:
            super().reject()
