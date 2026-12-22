"""Stage 7 local Adobe export / PCM remix entry."""
from pathlib import Path
import threading

from PySide6 import QtWidgets as W
from qt_ui.widgets import GlassCard, PathField, PillButton


class AdobePCMDialog(W.QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Adobe 无损音轨封装")
        self.resize(590, 360)
        lay = W.QVBoxLayout(self)
        card = GlassCard("Adobe 无损音轨封装",
                         hint="Adobe 内从同一序列入点、出点导出成片及 PCM WAV 或 AIFF。"
                              "这一步用该混音替换原音轨，直拷首条视频到新 MKV。")
        lay.addWidget(card)
        self.video = PathField("Adobe 导出的成片", filters="视频 (*.mp4 *.m4v *.mov *.mkv *.avi *.mxf)")
        self.mix = PathField("同范围无损混音", filters="PCM 混音 (*.wav *.wave *.aif *.aiff *.aifc)")
        self.folder = PathField("另存目录", mode="open_dir")
        for field in (self.video, self.mix, self.folder):
            card.body.addWidget(field)
            field.changed.connect(self.refresh)
        self.video.changed.connect(self._suggest_folder)
        self.start = PillButton("封装并核对", variant="primary")
        self.start.clicked.connect(self.run)
        card.body.addWidget(self.start)
        self.refresh()

    def _suggest_folder(self, path):
        if path and not self.folder.path():
            self.folder.set_path(str(Path(path).parent))

    def refresh(self, *_):
        if hasattr(self, "start"):
            self.start.setEnabled(all(field.path() for field in (self.video, self.mix, self.folder)))

    def run(self):
        from adobe_pcm import remux_adobe_pcm
        from qt_ui.workflow_tools import Report
        video, mix, directory = (field.path() for field in (self.video, self.mix, self.folder))
        stop = threading.Event()

        def remux(progress):
            return remux_adobe_pcm(video, mix, directory, cancelled=stop.is_set, progress=progress)

        report = Report(self, "封装并核对 Adobe 无损音轨", remux, cancel=stop)
        self.last_report = report
        report.exec()
