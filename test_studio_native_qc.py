"""Offscreen Step 5 checks, including edits while the native inspector is busy."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
ROOT = Path(__file__).resolve().parent
for folder in ('vendor', 'audio_vendor', 'ui_vendor', 'mad'):
    if str(ROOT / folder) not in sys.path:
        sys.path.insert(0, str(ROOT / folder))

from PySide6 import QtWidgets
import karaoke
import lyrics
import nico_renderer
import workflow_state
from qt_ui.karaoke_studio import Studio

app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class TestStudioNativeQC(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'song.lrc'
        self.path.write_text('[00:00.50]あ[00:01.20]お[00:02.00]\n', encoding='utf8')
        self.ctx = workflow_state.ProjectContext()
        self.ctx.update(timed_lrc=str(self.path))
        self.studio = Studio(self.ctx, Mock())
        self.addCleanup(self.studio.close)
        self.addCleanup(self.studio.cleanup)

    def wait_for_check(self):
        deadline = time.monotonic() + 30
        while not self.studio.check.isEnabled() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        self.assertTrue(self.studio.check.isEnabled())
        self.assertTrue(self.studio.play.isEnabled())
        self.assertTrue(self.studio.roles_button.isEnabled())

    @staticmethod
    def report():
        message = '第 1 行 1.25s · 字幕像素触边或被裁切'
        return dict(engine='nico', width=1280, height=720, line_count=1, blocking_count=1,
                    samples=[1.25], findings=[dict(message=message, seconds=1.253)],
                    warnings=[message, '第 1 行请复核时间'])

    def test_real_native_check_without_background(self):
        with patch.object(karaoke, 'make_ass', side_effect=AssertionError('unexpected ASS check')):
            self.studio.check.click()
            self.wait_for_check()
        status = self.studio.status.text()
        self.assertIn('默认画布 1920×1080', status)
        self.assertIn('1 行', status)
        self.assertIn('0 项阻断', status)
        self.assertFalse(self.ctx.extras)

    def test_current_draft_style_roles_video_and_issue_seek(self):
        studio = self.studio
        self.ctx.set_preview_script(self.path, self.path.stat().st_mtime_ns, 'katakana')
        roles = dict(version=1, assignments={'1': 'a'},
                     roles=[dict(id='a', before='#FFFFFF', after='#0000FF')],
                     signature=studio.line_signature(karaoke.parse_lrc(lyrics.read_draft(self.path)[0])[0]))
        self.ctx.set_extra('singer_roles', roles)
        video = str(self.path.with_suffix('.mp4'))
        self.ctx.update(exports={'mad_video': video})
        studio.lyrics_interval.setValue(8)
        with patch.object(nico_renderer, 'inspect_pixels_subprocess', return_value=self.report()) as inspect:
            studio.check.click()
            self.wait_for_check()
        draft, config, background, captured = inspect.call_args.args
        self.assertIn('@KMMainKana=katakana', draft)
        self.assertEqual(config.layout.lyrics_interval, 8)
        self.assertEqual(background, video)
        self.assertEqual(captured, roles)
        self.assertIn('1280×720', studio.status.text())
        self.assertIn('1 项阻断', studio.status.text())
        self.assertEqual(studio.issues.count(), 2)
        self.assertAlmostEqual(studio.issues.itemData(0), 1.253)
        studio.jump_issue(0)
        self.assertEqual(studio.seconds.value(), 1.25)
        studio.jump_issue(1)
        self.assertEqual(studio.seconds.value(), .5)
        studio.lyrics_interval.setValue(12)
        self.assertEqual(config.layout.lyrics_interval, 8)
        self.assertEqual(studio.issues.count(), 0)
        self.assertIn('重新检查', studio.status.text())

    def test_late_results_discarded_after_style_reference_role_or_song_change(self):
        studio = self.studio
        other = self.path.with_name('other.lrc')
        other.write_text('[00:03.00]そら[00:04.00]\n', encoding='utf8')
        changes = (
            lambda: studio.lyrics_interval.setValue(9),
            lambda: lyrics.reference_path(self.path).write_text('{}', encoding='utf8'),
            lambda: self.ctx.set_extra('singer_roles', {'assignments': {}}),
            lambda: self.ctx.update(timed_lrc=str(other)),
        )
        for change in changes:
            pending = threading.Event()
            def inspect(*_):
                pending.wait(5)
                return self.report()
            with patch.object(nico_renderer, 'inspect_pixels_subprocess', side_effect=inspect):
                studio.check.click()
                try:
                    self.assertFalse(studio.check.isEnabled())
                    change()
                finally:
                    pending.set()
                self.wait_for_check()
            self.assertEqual(studio.issues.count(), 0)
            self.assertNotIn('项阻断', studio.status.text())
        self.assertEqual(studio.lrc.path(), str(other))

    def test_error_or_wrong_engine_cannot_pass(self):
        for outcome in (RuntimeError('invalid video'), dict(self.report(), engine='ass')):
            with patch.object(nico_renderer, 'inspect_pixels_subprocess', side_effect=[outcome]):
                self.studio.check.click()
                self.wait_for_check()
            self.assertIn('Nico 检查失败', self.studio.status.text())
            self.assertNotIn('项阻断', self.studio.status.text())
            self.assertTrue(self.studio.status.toolTip())

    def test_one_native_style_import_is_confirmed_and_preserves_song(self):
        import json
        import nico_style_transfer as transfer
        from qt_ui import workflow_tools as tools
        s = self.studio
        path = self.path.with_suffix('.json')
        s.lyrics_interval.setValue(9)
        tools._save_nico_style(s, path)
        with self.assertRaises(FileExistsError):
            tools._save_nico_style(s, path)
        payload = json.loads(path.read_text('utf8'))
        self.assertNotIn('cue_font_file', str(payload))
        s.lyrics_interval.setValue(2)
        original = s.nico_config(persist=False).to_dict()
        self.ctx.set_extra('singer_roles', {'assignments': {}})
        with patch.object(QtWidgets.QMessageBox, 'exec', return_value=QtWidgets.QMessageBox.StandardButton.No):
            tools._import_nico_style(s, payload)
        self.assertEqual(original, s.nico_config(persist=False).to_dict())
        with patch.object(QtWidgets.QMessageBox, 'exec', return_value=QtWidgets.QMessageBox.StandardButton.Yes):
            tools._import_nico_style(s, payload)
        self.assertEqual(self.ctx.get_extra('singer_roles'), {'assignments': {}})
        original['layout']['lyrics_interval'] = 9
        self.assertEqual(s.nico_config(persist=False).to_dict(), original)
        self.assertEqual(self.ctx.get_extra('nicokara_studio'), original)
        for field, value in [('version', 2), ('source_path', 'song.wav')]:
            with self.assertRaises(ValueError):
                transfer.preview_style(s.nico_config(persist=False), dict(payload, **{field:value}))

    def test_preview_uses_output_metrics_and_resets_when_background_removed(self):
        studio = self.studio
        studio.size.setValue(83)
        studio.lyrics_interval.setValue(7)
        studio._rebuild_compositor()
        correct = nico_renderer.NicoFrameCompositor(
            lyrics.read_draft(self.path)[0], studio.nico_config(persist=False))
        self.assertEqual(studio._compositor.render_overlay_rgba_bytes(1.0),
                         correct.render_overlay_rgba_bytes(1.0))
        video = self.path.with_suffix('.mp4')
        karaoke.ffmpeg(['-f', 'lavfi', '-i', 'color=s=360x640:r=24:d=2',
                        '-c:v', 'libx264', video.name], video.parent)
        self.ctx.update(exports={'mad_video': str(video)})
        studio.refresh()
        deadline = time.monotonic() + 10
        while studio._bg_canvas is None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        self.assertEqual((studio._compositor.width, studio._compositor.height), (360, 640))
        old = studio._bg_req_id
        self.ctx.update(exports={})
        studio.refresh()
        studio._on_bg_frame_ready(old, ((360, 640), None))
        self.assertEqual((studio._compositor.width, studio._compositor.height), (1920, 1080))
        self.assertIsNone(studio.stage._bg_image)
