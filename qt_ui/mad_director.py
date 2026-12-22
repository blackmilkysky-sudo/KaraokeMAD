"""Review a constrained external director's suggested edits before changing the timeline."""
import json
from pathlib import Path
import tempfile
import threading

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W
from qt_ui.widgets import GlassCard, PillButton
from qt_ui.theme import THEME
from director import DirectorTask, codex_args, find_codex


class DirectorDialog(W.QDialog):
    prepared = C.Signal(object, str)
    comparison_ready = C.Signal(int, object)

    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self.task = DirectorTask(editor.session, editor.shot_library)
        self.reply = None
        self._comparison_generation = 0
        self.process = self.folder = None
        self.cancelled = False
        self.setWindowTitle("Agent 导演 · 审阅初剪")
        self.setObjectName("MadDirector")
        self.setStyleSheet(f"QDialog#MadDirector {{ background: {THEME.tokens.bg_canvas_top}; }}")
        self.resize(850, 680)
        layout = W.QVBoxLayout(self)
        card = GlassCard("让 Agent 来剪辑",
                         hint=f"当前 {len(self.task.clips)} 段 · 可选 {len(self.task.catalog)} 镜头 · 保留切点、音轨和锁定",
                         parent=self)
        layout.addWidget(card, 1)
        self.notes = W.QPlainTextEdit()
        self.notes.setPlaceholderText("例如，前奏多用空镜，进入密集段后突出主角，最后回到开头的场景。")
        self.notes.setPlainText(self.task.instructions)
        self.notes.setMaximumHeight(78)
        card.body.addWidget(self.notes)
        warning = W.QLabel("调用 Codex 会通过已登录的 CLI 将剪辑要求、歌词、角色名、时间线和镜头标签发给模型，"
                           "可能消耗额度。原视频和音频留在本机。")
        warning.setWordWrap(True)
        card.body.addWidget(warning)
        self.images = W.QCheckBox("同时发送候选镜头缩略拼图（仅用于调用 Codex）")
        card.body.addWidget(self.images)
        actions = W.QHBoxLayout()
        card.body.addLayout(actions)
        self.run = self._button(actions, "发送给 Codex 剪辑", self._run, "primary")
        self.copy = self._button(actions, "复制文字任务", self._copy)
        self.paste = self._button(actions, "粘贴导演方案", self._paste)
        self.load = self._button(actions, "导入 JSON", self._load)
        self.status = W.QLabel("也可以复制任务交给其他 Agent，将返回的 JSON 粘贴到这里。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(C.Qt.TextFormat.PlainText)
        card.body.addWidget(self.status)
        self.summary = W.QPlainTextEdit()
        self.summary.setReadOnly(True)
        self.summary.setMaximumHeight(76)
        self.summary.setPlaceholderText("分段思路和剪辑建议会显示在这里。")
        self.summary.setPlainText(self.task.project["metadata"].get("director_summary", ""))
        card.body.addWidget(self.summary)
        self.table = W.QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["采用 · 秒", "原镜头", "新镜头", "换镜理由"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(W.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(W.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemChanged.connect(self._selection_changed)
        self.table.setColumnWidth(0, 105)
        for col in (1, 2):
            self.table.setColumnWidth(col, 140)
        card.body.addWidget(self.table, 1)
        comparison = W.QHBoxLayout()
        self.compare_button = self._button(comparison, "取样对比 · 起 / 中 / 末", self._compare_row)
        self.compare_button.setEnabled(False)
        self.compare_hint = W.QLabel("选择一条建议，再点击取样。")
        self.compare_hint.setWordWrap(True)
        comparison.addWidget(self.compare_hint, 1)
        card.body.addLayout(comparison)
        self.comparison = W.QGridLayout()
        self.sample_labels = []
        for col in range(3):
            title = W.QLabel()
            self.comparison.addWidget(title, 0, col + 1)
            left, right = W.QLabel(), W.QLabel()
            self.comparison.addWidget(left, 1, col + 1)
            self.comparison.addWidget(right, 2, col + 1)
            self.sample_labels.append((title, left, right))
        self.comparison.addWidget(W.QLabel("原镜头"), 1, 0)
        self.comparison.addWidget(W.QLabel("建议镜头"), 2, 0)
        card.body.addLayout(self.comparison)
        self.comparison_ready.connect(self._show_comparison)
        self.table.currentCellChanged.connect(lambda *_: self._reset_comparison())
        footer = W.QHBoxLayout()
        layout.addLayout(footer)
        self.toggle = self._button(footer, "全选 / 全不选", self._toggle)
        footer.addStretch()
        self.cancel = self._button(footer, "关闭", self.reject)
        self.confirm = self._button(footer, "应用所选换镜", self._apply, "primary")
        self.confirm.setEnabled(False)
        self.notes.textChanged.connect(self._clear)
        self.prepared.connect(self._launch)

    def _button(self, layout, label, slot, variant="soft"):
        button = PillButton(label, variant, self)
        button.setAutoDefault(False)
        button.clicked.connect(slot)
        layout.addWidget(button)
        return button

    def _clear(self):
        self.reply = None
        self.confirm.setEnabled(False)
        self.table.setRowCount(0)
        self._reset_comparison()
        self.summary.clear()
        self.status.setText("准备好后发送给 Codex，或复制任务交给其他 Agent。")

    def _copy(self):
        W.QApplication.clipboard().setText(self.task.prompt(self.notes.toPlainText()))
        self.status.setText("文字任务已复制。交给 Agent 后，请粘贴它返回的完整 JSON。")

    def _paste(self):
        self._preview(W.QApplication.clipboard().text())

    def _load(self):
        path, _ = W.QFileDialog.getOpenFileName(self, "导入导演方案", "", "JSON (*.json)")
        if path:
            try:
                self._preview(Path(path).read_text(encoding="utf-8-sig"))
            except OSError as exc:
                self.status.setText(str(exc))

    def _preview(self, text):
        self._clear()
        try:
            reply = json.loads(text.strip().removeprefix("```json").removesuffix("```"))
            self.task.validate(reply)
        except (ValueError, RecursionError) as exc:
            self.status.setText(f"方案未载入，工程保持原样。{exc}")
            return
        self.summary.setPlainText(reply["summary"])
        edits = reply["edits"]
        self.table.setRowCount(len(edits))
        for row, edit in enumerate(edits):
            clip = self.task.clips[edit["clip"]]
            item = W.QTableWidgetItem(f"{clip['seconds']:.2f}")
            item.setCheckState(C.Qt.CheckState.Checked)
            item.setToolTip(edit["clip"] + "  " + clip["lyric"])
            self.table.setItem(row, 0, item)
            self.table.setRowHeight(row, 104)
            for col, key in enumerate((clip["shot"], edit["shot"]), 1):
                block = W.QWidget()
                stack = W.QVBoxLayout(block)
                stack.setContentsMargins(2, 2, 2, 2)
                stack.setSpacing(1)
                if key in self.task.library:
                    idx = self.task.library[key]["source"]
                    source = self.task.project["media"]["videos"][idx]["path"]
                    pm = self.editor._decoder.get_storyboard_pixmap(source, key)
                    if pm:
                        thumb = W.QLabel()
                        thumb.setPixmap(pm)
                        stack.addWidget(thumb)
                caption = W.QLabel()
                caption.setTextFormat(C.Qt.TextFormat.PlainText)
                caption.setText(key)
                stack.addWidget(caption)
                self.table.setCellWidget(row, col, block)
            reason = W.QTableWidgetItem(edit["reason"])
            reason.setToolTip(edit["reason"])
            self.table.setItem(row, 3, reason)
        self.reply = reply
        if edits:
            self.table.selectRow(0)
        self._reset_comparison()
        self._selection_changed()

    def _reset_comparison(self):
        self._comparison_generation += 1
        for group in self.sample_labels:
            for label in group:
                label.clear()
        self.compare_button.setEnabled(bool(self.reply and self.table.currentRow() >= 0))
        self.compare_hint.setText("未取样：缩略图不是实际出入点，建议应用前核对。")

    def _compare_row(self):
        row = self.table.currentRow()
        if not self.reply or not 0 <= row < len(self.reply["edits"]):
            return
        edit = self.reply["edits"][row]
        self._reset_comparison()
        try:
            self.task.check_current(self.editor.session, self.editor.shot_library)
            self.task.check_sources([edit])
            samples = self.task.review_frames(edit["clip"], edit["shot"])
        except (ValueError, KeyError, IndexError) as exc:
            self.compare_hint.setText(str(exc))
            self.confirm.setEnabled(False)
            return
        self.compare_button.setEnabled(False)
        generation = self._comparison_generation
        self.compare_hint.setText("正在读取本机原始帧…")
        decoder = self.editor._decoder
        fps = self.task.fps

        def work():
            rows = []
            cache = {}
            for frame, old, new in samples:
                for key in (old, new):
                    if key not in cache:
                        try:
                            cache[key] = next(iter(decoder._decode_run(*key, fps, 1)), None)
                        except (OSError, ValueError):
                            cache[key] = None
                rows.append((frame, cache[old], cache[new]))
            try:
                self.comparison_ready.emit(generation, rows)
            except RuntimeError:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _show_comparison(self, generation, rows):
        if generation != self._comparison_generation:
            return
        missing = 0
        for column, ((title, old, new), (frame, a, b)) in enumerate(zip(self.sample_labels, rows)):
            title.setText(f"{('起', '中', '末')[column]} · {frame / self.task.fps:.3f}s")
            for label, image in ((old, a), (new, b)):
                if image is None:
                    label.setText("⚠ 取样失败")
                    missing += 1
                else:
                    image = image.convert("RGB")
                    pm = G.QPixmap.fromImage(G.QImage(image.tobytes(), image.width, image.height,
                                                     image.width * 3, G.QImage.Format.Format_RGB888))
                    label.setPixmap(pm.scaled(172, 96, C.Qt.AspectRatioMode.KeepAspectRatio,
                                              C.Qt.TransformationMode.SmoothTransformation))
        self.compare_button.setEnabled(True)
        self.compare_hint.setText(
            f"⚠ {missing} 帧无法验证，请先检查素材。" if missing
            else "原始帧；不包含叠化、缩放或扫色合成。请按时间对照。")

    def _selected(self):
        return [edit for i, edit in enumerate(self.reply["edits"])
                if self.table.item(i, 0).checkState() == C.Qt.CheckState.Checked]

    def _selection_changed(self):
        if not self.reply:
            return
        selected = self._selected()
        alerts = self.task.warnings({e["clip"]: e["shot"] for e in selected})
        with C.QSignalBlocker(self.table):
            for row, edit in enumerate(self.reply["edits"]):
                warning = alerts.get(edit["clip"])
                text = ("⚠ " + warning + "\n" if warning else "") + edit["reason"]
                item = self.table.item(row, 3)
                item.setText(text)
                item.setToolTip(text)
        self.confirm.setEnabled(bool(selected))
        total = len(self.reply["edits"])
        self.status.setText(f"已选 {len(selected)} / {total} 处，{len(alerts)} 处需留意。可一次撤销，保存前不会写入工程。"
                            if total else "Agent 建议保留现有剪辑。")

    def _toggle(self):
        items = [self.table.item(i, 0) for i in range(self.table.rowCount())]
        checked = all(item.checkState() == C.Qt.CheckState.Checked for item in items)
        with C.QSignalBlocker(self.table):
            for item in items:
                item.setCheckState(C.Qt.CheckState.Unchecked if checked else C.Qt.CheckState.Checked)
        self._selection_changed()

    def _apply(self):
        try:
            self.task.apply(self.editor.session, self.editor.shot_library,
                            dict(self.reply, edits=self._selected()), self.notes.toPlainText())
        except (ValueError, KeyError, IndexError) as exc:
            self.status.setText(str(exc))
            self.confirm.setEnabled(False)
            return
        self.accept()

    def _busy(self, busy):
        for widget in (self.run, self.images, self.notes, self.copy, self.paste, self.load):
            widget.setEnabled(not busy)
        self.cancel.setText("停止请求" if busy else "关闭")

    def _run(self):
        self.program = find_codex()
        if not self.program:
            self.status.setText("未找到 Codex CLI。可复制文字任务交给任意 Agent，或安装并登录 Codex CLI 后重试。")
            return
        self._clear()
        self.cancelled = False
        self._busy(True)
        self.status.setText("正在准备镜头数据…")
        send_images = self.images.isChecked()

        def prepare():
            try:
                self.folder = tempfile.TemporaryDirectory(prefix="mad-director-")
                sheets = self.task.sheets(self.folder.name) if send_images else []
                args = codex_args(self.folder.name, sheets)
                self.prepared.emit(args, "")
            except Exception as exc:
                self.prepared.emit([], str(exc))

        threading.Thread(target=prepare, daemon=True).start()

    @C.Slot(object, str)
    def _launch(self, args, error):
        if error or self.cancelled:
            self._finish(error=error)
            return
        self.status.setText("Codex 正在审阅分段和镜头，等待方案…")
        proc = self.process = C.QProcess(self)
        proc.setWorkingDirectory(self.folder.name)
        proc.setStandardOutputFile(C.QProcess.nullDevice())
        proc.started.connect(self._send)
        proc.finished.connect(self._finish)
        proc.errorOccurred.connect(self._error)
        proc.start(self.program, args)

    def _send(self):
        if self.cancelled:
            self.process.kill()
            return
        self.process.write(self.task.prompt(self.notes.toPlainText()).encode("utf8"))
        self.process.closeWriteChannel()

    def _error(self, code):
        if code == C.QProcess.ProcessError.FailedToStart:
            self._finish(error=self.process.errorString())

    def _finish(self, code=-1, state=None, error=""):
        try:
            if self.cancelled:
                self.status.setText("已停止，未改动时间线。")
            elif error or code or state != C.QProcess.ExitStatus.NormalExit:
                if not error and self.process:
                    error = bytes(self.process.readAllStandardError()).decode("utf8", "replace")[-320:]
                self.status.setText(f"未得到方案，可检查 CLI 版本和登录，或复制文字任务。{error}")
            else:
                self._preview((Path(self.folder.name)/"reply.json").read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError) as exc:
            self.status.setText(f"读取方案失败。{exc}")
        finally:
            if self.process:
                self.process.deleteLater()
                self.process = None
            if self.folder:
                try:
                    self.folder.cleanup()
                except OSError:
                    self.status.setText(self.status.text() + f" 临时目录未能清理，请检查 {self.folder.name}")
                self.folder = None
            self._busy(False)

    def reject(self):
        if not self.run.isEnabled():
            self.cancelled = True
            if self.process:
                self.process.kill()
            self.status.setText("正在停止…")
            return
        super().reject()
