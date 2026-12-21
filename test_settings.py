"""Deterministic tests for global Settings persistence, default save paths, and SettingsDialog UI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor"), str(ROOT / "audio_vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtWidgets

import lyric_files
import singing
import workflow_state as ws
from qt_ui.karaoke_studio import default_dir
from qt_ui.settings_dialog import SettingsDialog
from qt_ui.shell import UtatsumugiWindow
from qt_ui.theme import THEME


class TestSettings(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings_file = self.tmp_dir / "settings.json"
        self.legacy_file = self.tmp_dir / "legacy_settings.json"
        self._p1 = patch.object(lyric_files, "SETTINGS", self.settings_file)
        self._p2 = patch.object(lyric_files, "LEGACY_SETTINGS", self.legacy_file)
        self._p1.start()
        self._p2.start()

    def tearDown(self) -> None:
        self._p1.stop()
        self._p2.stop()
        self._tmp.cleanup()

    def test_settings_save_load_reset_and_default_save_dirs(self) -> None:
        proj_root = self.tmp_dir / "Projects"
        audio_out = self.tmp_dir / "AudioOut"
        lyrics_dir = self.tmp_dir / "Lyrics"
        export_dir = self.tmp_dir / "Exports"
        lex_file = self.tmp_dir / "my_lex.json"
        for d in (proj_root, audio_out, lyrics_dir, export_dir):
            d.mkdir(parents=True, exist_ok=True)
        lex_file.write_text(
            json.dumps({"entries": [{"surface": "夢見鳥", "kana": "ゆめみどり"}]}, ensure_ascii=False),
            encoding="utf-8",
        )

        # Preserve unrelated prefs (like personal dictionary) across save & reset
        lyric_files.save_preferences(dictionary={"空門": "そらかど"})

        saved = ws.save_app_settings(
            {
                "default_project_root": str(proj_root),
                "default_audio_output_dir": str(audio_out),
                "default_lyrics_dir": str(lyrics_dir),
                "default_export_dir": str(export_dir),
                "default_lexicon_file": str(lex_file),
                "theme_mode": "dark",
                "default_step": "lyrics",
                "audio_backend": "cpu",
                "default_lyrics_lang": "ja",
                "default_delivery_format": "mp4",
                "default_delivery_engine": "ass",
                "ctc_auto_fix": False,
                "upload_url": "https://studio.youtube.com",
            }
        )
        loaded = ws.load_app_settings()
        self.assertEqual(loaded, saved)
        self.assertEqual(loaded["default_step"], "lyrics")
        self.assertFalse(loaded["ctc_auto_fix"])
        self.assertEqual(lyric_files.load_preferences().get("dictionary"), {"空門": "そらかど"})

        # Default save directory resolution
        ctx = ws.ProjectContext()
        self.assertEqual(ctx.working_dir(), proj_root)
        self.assertEqual(ws.default_save_dir("project", ctx), proj_root)
        self.assertEqual(ws.default_save_dir("audio", ctx), audio_out)
        self.assertEqual(ws.default_save_dir("lyrics", ctx), lyrics_dir)
        self.assertEqual(ws.default_save_dir("export", ctx), export_dir)
        self.assertEqual(default_dir(ctx), export_dir)

        # New project respects global default_export_dir as per-song subdir
        song_folder = proj_root / "SummerSong"
        ctx.create_project(song_folder)
        self.assertEqual(Path(ctx.export_dir), (export_dir / "SummerSong").resolve())

        # singing.py loads both dictionary and default_lexicon_file, and respects ctc_auto_fix=False
        merged_lex = singing._load_default_lexicon()
        self.assertIn("そらかど", merged_lex.get("空門", []))
        self.assertIn("ゆめみどり", merged_lex.get("夢見鳥", []))
        self.assertFalse(singing._ctc_auto_fix_enabled())

        # Reset restores defaults while preserving personal dictionary
        ws.reset_app_settings()
        after_reset = ws.load_app_settings()
        self.assertEqual(after_reset["default_export_dir"], "")
        self.assertEqual(after_reset["default_step"], "mad")
        self.assertTrue(after_reset["ctc_auto_fix"])
        self.assertEqual(lyric_files.load_preferences().get("dictionary"), {"空門": "そらかど"})

    def test_settings_dialog_roundtrip_and_shell_entry(self) -> None:
        old_mode = THEME.mode
        try:
            win = UtatsumugiWindow(initial_step="project")
            self.assertTrue(hasattr(win, "settings_btn"))
            self.assertTrue(hasattr(win, "open_settings"))

            dlg = SettingsDialog(win.ctx, shell=win, parent=win)
            out_dir = self.tmp_dir / "OutExports"
            out_dir.mkdir(parents=True, exist_ok=True)
            dlg.f_export_dir.set_path(str(out_dir), emit=False)
            dlg._set_combo(dlg.cmb_theme, "light")
            dlg._set_combo(dlg.cmb_step, "timing")
            dlg._set_combo(dlg.cmb_fmt, "mp4")
            dlg.sw_ctc_auto.setChecked(False, animate=False)
            dlg.ed_upload_url.setText("https://member.bilibili.com/platform/upload/video/frame")

            events: list[dict] = []
            win.ctx.subscribe("settings.changed", lambda p: events.append(p))
            dlg._on_save()

            self.assertIsNotNone(dlg.saved_settings)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["default_export_dir"], str(out_dir))
            self.assertEqual(events[0]["default_step"], "timing")
            self.assertEqual(events[0]["default_delivery_format"], "mp4")
            self.assertFalse(events[0]["ctc_auto_fix"])
            self.assertEqual(THEME.mode, "light")

            # Reset button resets dialog controls back to defaults
            dlg2 = SettingsDialog(win.ctx, shell=win, parent=win)
            self.assertEqual(dlg2.f_export_dir.path(), str(out_dir))
            dlg2._on_reset()
            self.assertEqual(dlg2.f_export_dir.path(), "")
            self.assertTrue(dlg2.sw_ctc_auto.isChecked())

            dlg.close()
            dlg2.close()
            win.close()
        finally:
            THEME.set_mode(old_mode)


if __name__ == "__main__":
    unittest.main()
