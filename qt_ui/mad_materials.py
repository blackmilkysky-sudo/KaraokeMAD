"""Material review shared by the standalone and embedded MAD workbench."""
from pathlib import Path
import json

from PySide6 import QtCore, QtWidgets as W
from qt_ui.widgets import GlassCard, PillButton, InfoHint, ToggleSwitch
import assets
import ort_backend
from qt_ui.theme import THEME


class MaterialDialog(W.QDialog):
    def __init__(self, plan, parent=None):
        super().__init__(parent)
        self.setWindowTitle("素材用途")
        self.setObjectName("MaterialDialog")
        self.setStyleSheet(f"QDialog#MaterialDialog {{ background-color: {THEME.tokens.bg_canvas_top}; }}")
        self.resize(1000, 710)
        self.plan = plan
        layout = W.QVBoxLayout(self)
        card = GlassCard("确认素材用途", hint="自动建议基于文件名与类型。主素材优先入选，穿插适合 CG。指定时间会使用覆盖该时间的剪辑段。双击文件名可打开原素材。", parent=self)
        layout.addWidget(card)
        bar = W.QHBoxLayout()
        self.summary = W.QLabel()
        bar.addWidget(self.summary, 1)
        for label, callback in [('全部跳过', self.skip_all), ('恢复建议', self.restore), ('保存方案',self.save_plan)]:
            button = PillButton(label, variant='soft', parent=card)
            button.clicked.connect(callback)
            bar.addWidget(button)
        card.body.addLayout(bar)
        self.table = W.QTableWidget(len(plan['assets']), 4)
        self.table.setHorizontalHeaderLabels(['文件 · 双击查看','用途','歌曲时间','建议依据'])
        self.table.setShowGrid(False)
        self.table.setCornerButtonEnabled(False)
        self.table.verticalHeader().setDefaultSectionSize(46)
        self.table.setEditTriggers(W.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(QtCore.Qt.TextElideMode.ElideNone)
        self.table.cellDoubleClicked.connect(self.open_source)
        card.body.addWidget(self.table,1)
        self.rows = []
        for i,item in enumerate(plan['assets']):
            path = Path(item['path'])
            folder = plan.get('folder')
            name = str(path.relative_to(folder)) if folder and path.is_relative_to(folder) else path.name
            for column,text in ((0,name),(3,item.get('reason',''))):
                cell = W.QTableWidgetItem(text)
                cell.setToolTip(str(path) if column==0 else text)
                self.table.setItem(i,column,cell)
            role = W.QComboBox()
            for key,label in assets.ROLES.items():
                role.addItem(label,key)
            role.setCurrentIndex(max(0,role.findData(item['role'])))
            self.table.setCellWidget(i,1,role)
            time = W.QLineEdit(str(item.get('time','')))
            time.setPlaceholderText('分:秒')
            self.table.setCellWidget(i,2,time)
            self.rows.append((item,role,time))
            role.currentIndexChanged.connect(self.refresh)
        self.table.resizeColumnsToContents()
        self.table.setColumnWidth(1,140)
        self.table.setColumnWidth(2,118)
        self.table.horizontalHeader().setStretchLastSection(True)
        settings=plan.get('vision') or {}
        device_row=W.QHBoxLayout()
        device_row.addWidget(W.QLabel("视觉推理"))
        self.backend=W.QComboBox()
        available=ort_backend.available()
        for value,label in (('auto','自动 · GPU 优先（推荐）'),('directml','DirectML'),
                            ('cuda','CUDA'),('cpu','CPU（较慢，不建议日常使用）')):
            if value in ('directml','cuda') and ort_backend.NAMES[value] not in available:
                label+='（不可用，将回退 CPU）'
            self.backend.addItem(label,value)
        self.backend.setCurrentIndex(max(0,self.backend.findData(settings.get('backend','auto'))))
        device_row.addWidget(self.backend)
        hint=W.QLabel('加速人脸和文字检测，GPU 不可用时自动回退。CLIP 使用 CPU。')
        hint.setProperty('role','subtitle')
        hint.setWordWrap(True)
        device_row.addWidget(hint,1)
        card.body.addLayout(device_row)
        self.refs=list(settings.get('references',[]))
        self.avoid=list(settings.get('avoid_references',[]))
        controls=W.QHBoxLayout()
        self.vision=ToggleSwitch(bool(settings.get('enabled') or self.refs),'识别场景')
        controls.addWidget(self.vision)
        self.multi_frame=ToggleSwitch(bool(settings.get('multi_frame',not settings)),'多帧复核')
        self.multi_frame.setToolTip('每个视频镜头检查三帧，辅助识别人物、场景与整曲相似构图。首次分析较慢，可关闭以使用单帧。')
        self.multi_frame.setEnabled(self.vision.isChecked())
        self.vision.toggled.connect(self.multi_frame.setEnabled)
        controls.addWidget(self.multi_frame)
        self.character=W.QLineEdit(settings.get('character',''))
        self.character.setPlaceholderText('角色名称')
        self.character.setMaximumWidth(155)
        controls.addWidget(self.character)
        self.pick=PillButton('参考图',variant='soft')
        self.pick.clicked.connect(self.gallery)
        controls.addWidget(self.pick)
        self.clear=PillButton('清空',variant='ghost')
        self.clear.clicked.connect(self.clear_refs)
        controls.addWidget(self.clear)
        self.strict=ToggleSwitch(bool(settings.get('strict')),'仅主角')
        controls.addWidget(self.strict)
        controls.addWidget(InfoHint('按镜头缩略图在本机分析。选择同一角色的多张单人参考图，可加易混淆角色的排除图。仅主角模式保留人工锁定和指定用途，候选不足时会提示。角色名称仅用于显示。'))
        controls.addStretch(1)
        card.body.addLayout(controls)
        self.show_refs()
        notes = W.QHBoxLayout()
        notes.addWidget(W.QLabel('给 Agent 的剪辑要求'))
        notes.addWidget(InfoHint("随工程保存。初剪后点「让 Agent 来剪辑」交给导演审阅。离线初剪只执行用途和时间等设置。"))
        notes.addStretch()
        card.body.addLayout(notes)
        self.prompt = W.QPlainTextEdit()
        self.prompt.setMaximumHeight(82)
        self.prompt.setPlaceholderText('例如：主角空门苍，第二段副歌用夜蝶，避开剧透。')
        self.prompt.setPlainText(plan.get('instructions',''))
        card.body.addWidget(self.prompt)
        self.message = W.QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        footer = W.QHBoxLayout()
        footer.addStretch()
        for label,callback,style in [('取消',self.reject,'ghost'),('采用方案',self.confirm,'primary')]:
            button = PillButton(label,variant=style,parent=self)
            button.clicked.connect(callback)
            footer.addWidget(button)
        layout.addLayout(footer)
        self.refresh()

    def gallery(self):
        from qt_ui.reference_gallery import ReferenceGalleryDialog
        dlg=ReferenceGalleryDialog(self.refs[:],self.avoid[:],self.character.text(),parent=self)
        if dlg.exec()!=W.QDialog.DialogCode.Accepted or dlg.result_data is None:
            return
        result=dlg.result_data
        self.refs=list(result['references'])
        self.avoid=list(result['avoid_references'])
        self.character.setText(result['character'])
        if self.refs:
            self.vision.setChecked(True)
        else:
            self.strict.setChecked(False)
        self.show_refs()

    def clear_refs(self):
        self.refs=[]
        self.avoid=[]
        self.strict.setChecked(False)
        self.show_refs()

    def show_refs(self):
        self.pick.setText(f'角色图库 · 主角 {len(self.refs)} / 排除 {len(self.avoid)}')
        self.pick.setToolTip('\n'.join(self.refs+self.avoid) or '添加主角参考图和易混角色排除图')
        self.clear.setVisible(bool(self.refs or self.avoid))

    def open_source(self,row,column):
        if column==0:
            from PySide6.QtGui import QDesktopServices
            path = Path(self.rows[row][0]['path'])
            if path.suffix.lower() in assets.IMAGES | assets.VIDEOS:
                QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path)))

    def refresh(self):
        active = 0
        for _,role,time in self.rows:
            active += role.currentData()!='skip'
            time.setEnabled(role.currentData()=='at')
        self.summary.setText(f'选用 {active} / {len(self.rows)} 份素材')

    def skip_all(self):
        self.reset_roles(True)

    def restore(self):
        self.reset_roles(False)

    def reset_roles(self, skip):
        for row,role,_ in self.rows:
            with QtCore.QSignalBlocker(role):
                role.setCurrentIndex(role.findData('skip' if skip else assets.suggest(row['path'])['role']))
        self.refresh()

    def collect(self):
        rows = []
        for item,role,time in self.rows:
            if role.currentData()=='at':
                assets.seconds(time.text())
            rows.append(dict(item,role=role.currentData(),time=time.text()))
        plan = dict(self.plan,assets=rows,instructions=self.prompt.toPlainText().strip())
        enabled=self.vision.isChecked()
        manual=(self.plan.get('vision') or {}).get('shots',{})
        marked=any(isinstance(m,dict) and m.get('target') and not m.get('skip') for m in manual.values())
        if self.strict.isChecked() and not (marked or (self.refs and enabled)):
            raise ValueError('仅主角模式需要已确认的主角镜头，或开启识别并选择单人参考图')
        if enabled and self.avoid and not self.refs:
            raise ValueError('请先选择主角参考图')
        plan['vision']=dict(self.plan.get('vision') or {},enabled=enabled,multi_frame=self.multi_frame.isChecked(),
                            backend=self.backend.currentData(),
                            character=self.character.text().strip(),strict=self.strict.isChecked(),
                            references=self.refs if enabled else [],avoid_references=self.avoid if enabled else [])
        assets.selected(plan)
        return plan

    def save_plan(self):
        try:
            draft = self.collect()
            name,_ = W.QFileDialog.getSaveFileName(self,'保存素材方案','materials.json','JSON (*.json)')
            if name:
                Path(name).write_text(json.dumps(draft,ensure_ascii=False,indent=2),encoding='utf8')
                self.message.setText('已保存 '+name)
        except (ValueError,OSError) as exc:
            self.message.setText(str(exc))

    def confirm(self):
        try:
            self.plan = self.collect()
        except ValueError as exc:
            self.message.setText(str(exc))
            return
        self.accept()

