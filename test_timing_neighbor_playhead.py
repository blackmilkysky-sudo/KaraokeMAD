"""Editing an adjacent lyric must not be confused with moving the audio transport."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PySide6 import QtCore, QtTest, QtWidgets

import auto_timing
import lyric_files
import workflow_state as ws
from qt_ui.settings_dialog import SettingsDialog
from qt_ui.timing_editor import SyllableRibbonWorkbench


class TimingNeighborPlayhead(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        prefs = patch.object(lyric_files, "SETTINGS", Path(tmp.name) / "settings.json")
        prefs.start()
        self.addCleanup(prefs.stop)
        self.ctx = ws.ProjectContext()
        self.wb = SyllableRibbonWorkbench(self.ctx, Mock())
        self.addCleanup(self.wb.cleanup)
        self.wb.ribbon.resize(900, 240)
        self.wb.audio_path = "test-only.wav"
        self.wb.doc = auto_timing.parse_lrc_document(
            "[01:13.00]あ[01:14.00]い[01:15.00]\n"
            "[01:15.50]え[01:16.50]お[01:18.00]\n"
            "[01:19.00]か[01:20.00]き[01:21.00]\n"
        )
        self.wb._refresh_line_list()
        self._ready()

    def _ready(self):
        wb = self.wb
        wb.select_line(1)
        wb.ribbon.view_start, wb.ribbon.view_end = 73.4, 80.9
        wb.ribbon.playhead_sec = 76.0
        wb._play_timer.setInterval(60000)

    def _click_previous_word(self):
        rb = self.wb.ribbon
        x = round(rb._sec_to_x(74.45))
        y = rb.RIBBON_Y + 42
        self.assertEqual(rb._hit_test(x, y), ("neighbor_line", (0, 1)))
        QtTest.QTest.mouseClick(rb, QtCore.Qt.MouseButton.LeftButton,
                               QtCore.Qt.KeyboardModifier.NoModifier, QtCore.QPoint(x, y))
        self.assertEqual((self.wb.current_line_idx, rb.selected_idx), (0, 1))
        self.assertEqual((rb.view_start, rb.view_end), (73.4, 80.9))

    def test_default_keeps_76_second_playhead_with_previous_word_at_74(self):
        wb = self.wb
        self.assertFalse(ws.load_app_settings()["timing_neighbor_seek"])
        with (patch.object(wb._player, "stop") as stop,
              patch.object(wb._player, "play_window") as play):
            self._click_previous_word()
            self.assertEqual(wb.ribbon.playhead_sec, 76.0)
            stop.assert_not_called()
            play.assert_not_called()
        x = round(wb.ribbon._sec_to_x(75.75))
        QtTest.QTest.mouseClick(wb.ribbon, QtCore.Qt.MouseButton.LeftButton,
                               QtCore.Qt.KeyboardModifier.NoModifier,
                               QtCore.QPoint(x, wb.ribbon.WAVE_TOP+6))
        self.assertAlmostEqual(wb.ribbon.playhead_sec, 75.75, delta=.011)

    def test_continuous_audio_and_editor_selection_do_not_follow_each_other(self):
        wb = self.wb
        wb.sw_continuous.setChecked(True, animate=False)
        with (patch.object(wb._player, "play_window", return_value=True) as play,
              patch.object(wb._player, "stop") as stop,
              patch.object(type(wb._player), "is_playing", True),
              patch.object(wb._player, "current_time", return_value=76.25)):
            wb.toggle_play_line()
            self.assertEqual(play.call_args.args[1], 76.0)
            self._click_previous_word()
            self.assertEqual(wb.ribbon.playhead_sec, 76.0)
            wb._on_play_tick()
            self.assertEqual(wb.ribbon.playhead_sec, 76.25)
            self.assertEqual((wb.current_line_idx, wb.ribbon.selected_idx), (0, 1))
            self.assertTrue(wb._play_timer.isActive())
            play.assert_called_once()
            stop.assert_not_called()
            wb.toggle_play_line()
            self.assertEqual(wb.ribbon.playhead_sec, 76.25)

    def test_auto_next_advances_from_the_auditioned_line_not_the_edited_line(self):
        wb = self.wb
        wb.sw_auto_next.setChecked(True, animate=False)
        with (patch.object(wb._player, "play_window", return_value=True) as play,
              patch.object(wb._player, "stop") as stop,
              patch.object(type(wb._player), "is_playing", True),
              patch.object(wb._player, "current_time", return_value=76.25) as clock):
            wb.toggle_play_line()
            self._click_previous_word()
            self.assertEqual(play.call_count, 1)
            stop.assert_not_called()
            wb.speed_combo.setCurrentIndex(wb.speed_combo.findData(1.25))
            self.assertEqual(play.call_args.args[1], 76.25)
            self.assertEqual(wb.current_line_idx, 0)
            clock.return_value = 78.17
            wb._on_play_tick()
            self.assertEqual(wb.current_line_idx, 2)
            self.assertAlmostEqual(play.call_args.args[1], 78.92)
            self.assertIsNone(wb._playback_edit_anchor)

    def test_settings_toggle_persists_on_reopen_and_restores_click_to_seek(self):
        with patch.object(self.ctx, "environment", return_value={}):
            settings = SettingsDialog(self.ctx)
            self.addCleanup(settings.close)
            self.assertFalse(settings.sw_timing_neighbor_seek.isChecked())
            settings.sw_timing_neighbor_seek.setChecked(True, animate=False)
            QtTest.QTest.mouseClick(settings.btn_save, QtCore.Qt.MouseButton.LeftButton)
            self.assertTrue(settings.saved_settings["timing_neighbor_seek"])
            new_settings = SettingsDialog(self.ctx)
            self.addCleanup(new_settings.close)
            self.assertTrue(new_settings.sw_timing_neighbor_seek.isChecked())
            self._click_previous_word()
            self.assertEqual(self.wb.ribbon.playhead_sec, 74.0)
            QtTest.QTest.mouseClick(new_settings.btn_reset, QtCore.Qt.MouseButton.LeftButton)
            self.assertFalse(new_settings.sw_timing_neighbor_seek.isChecked())
            QtTest.QTest.mouseClick(new_settings.btn_save, QtCore.Qt.MouseButton.LeftButton)
            self._ready()
            self._click_previous_word()
            self.assertEqual(self.wb.ribbon.playhead_sec, 76.0)


if __name__ == "__main__":
    unittest.main()
