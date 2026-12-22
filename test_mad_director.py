"""Local-only tests, including an imitation CLI subprocess with no account or network."""
import json
import os
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "mad"), str(ROOT / "ui_vendor")]
import director
from atomic_files import retry_windows_lock
import project_ir as ir
from PIL import Image


class DirectorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(retry_windows_lock, folder.cleanup)
        self.root = Path(folder.name)
        self.media = self.root / "private.mp4"
        self.media.touch()
        cuts = [dict(start=i*48, length=48, source=0, frame=i*80, shot=f"1-{i+1}",
                     lyric="雨が降る", effect="push") for i in range(3)]
        self.session = ir.TimelineSession(ir.from_legacy_timeline(
            dict(duration=6, sources=[dict(path=str(self.media))], cuts=cuts)))
        self.session.project["metadata"].update(instructions="雨夜", cut_settings={"shots": {"3": "1-3"}})
        self.lib = {f"1-{i+1}": dict(source=0, start=i*80, end=i*80+70, motion=i,
                                    vision=dict(tags=["雨"], target=i%2 == 0))
                    for i in range(5)}
        self.task = director.DirectorTask(self.session, self.lib)
        self.reply = dict(task=self.task.token, summary="后段回望",
                          edits=[dict(clip="c001", shot="1-4", reason="雨景"),
                                 dict(clip="c002", shot="1-5", reason="近景")])

    def test_prompt_and_contact_sheets(self):
        with Image.new("RGB", (640, 88), "blue") as board:
            board.save(self.root / "private_1.jpg")
        text = self.task.prompt("雨夜")
        self.assertNotIn(str(self.root), text)
        self.assertNotIn("private.mp4", text)
        self.assertIn("雨が降る", text)
        self.assertIn("雨夜", text)
        sheets = self.task.sheets(self.root)
        self.assertTrue(sheets[0].is_file())
        args = director.codex_args(self.root, sheets)
        self.assertIn("--image", args)
        self.assertIn("read-only", args)
        self.assertNotIn("雨夜", args)
        self.assertNotIn("--image", director.codex_args(self.root, []))

    def test_single_undo_and_save(self):
        original = deepcopy(self.session.project)
        self.task.apply(self.session, self.lib, self.reply, "雨夜")
        self.assertEqual([c["shot"] for c in self.session.video_clips], ["1-4", "1-5", "1-3"])
        self.assertEqual(self.session.video_clips[0]["frame"], 251)
        self.assertEqual(self.session.video_clips[0]["effect"], "push")
        self.assertTrue(self.session.dirty)
        self.assertTrue(self.session.undo())
        self.assertEqual(self.session.project, original)
        self.assertTrue(self.session.redo())
        dest = self.session.save(self.root / "copy.json")
        reloaded = ir.TimelineSession.load(dest)
        self.assertIn("近景", reloaded.video_clips[1]["note"])
        self.assertEqual(reloaded.project["metadata"]["director_summary"], "后段回望")

    def test_invalid_batch_never_partially_applies(self):
        for modification in (dict(clip="c003"), dict(clip="c001"), dict(clip="bogus"),
                             dict(shot="1-8"), dict(shot="1-2"), dict(reason=""), dict(op="delete_clip")):
            reply = deepcopy(self.reply)
            reply["edits"][1].update(modification)
            with self.assertRaises(ValueError):
                self.task.apply(self.session, self.lib, reply, "")
            self.assertFalse(self.session.can_undo)
            self.assertEqual(self.task.project, self.session.project)
        with self.assertRaises(ValueError):
            self.task.validate(dict(self.reply, task="other"))
        retry_windows_lock(self.media.unlink)
        with self.assertRaises(ValueError):
            self.task.apply(self.session, self.lib, self.reply, "")

    def test_constraints(self):
        meta = self.session.project["metadata"]
        meta["vision"] = {"strict": True}
        meta["cut_settings"]["exclude"] = ["1-1"]
        self.lib["1-3"]["vision"]["skip"] = True
        self.lib["1-5"]["end"] = 335
        self.session.video_clips[1]["speed"] = 1.25
        t = director.DirectorTask(self.session, self.lib)
        self.assertEqual(list(t.catalog), ["1-5"])
        self.assertTrue(t.clips["c002"]["protected"])
        self.assertTrue(t.clips["c003"]["protected"])
        with self.assertRaises(ValueError):
            t.validate(dict(self.reply, task=t.token, edits=[dict(clip="c001", shot="1-5", reason="短")]))
        self.session.video_clips[0]["locked"] = True
        with self.assertRaises(ValueError):
            director.DirectorTask(self.session, self.lib)
        self.session.video_clips[0]["locked"] = False
        meta["assets"] = [dict(role="at")]
        with self.assertRaises(ValueError):
            director.DirectorTask(self.session, self.lib)

    def test_stale_input(self):
        self.session.video_clips[0]["note"] = "manual"
        with self.assertRaises(ValueError):
            self.task.apply(self.session, self.lib, self.reply, "")
        self.session.video_clips[0]["note"] = ""
        self.lib["1-4"]["vision"]["skip"] = True
        with self.assertRaises(ValueError):
            self.task.apply(self.session, self.lib, self.reply, "")

    def test_warnings_follow_partial_swap_and_cues(self):
        self.session.project["metadata"]["lyric_events"] = [dict(seconds=1.2, tag="雨")]
        self.lib["1-2"]["vision"]["tags"] = []
        task = director.DirectorTask(self.session, self.lib)
        issues = task.warnings({"c001": "1-2"})
        for label in ("重复用镜", "丢失意象 雨", "失去主角匹配"):
            self.assertIn(label, issues["c001"])
        self.assertNotIn("重复用镜", task.warnings({"c001": "1-2", "c002": "1-1"})["c001"])

    def test_qt_review_and_cli(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W, QtCore as C
        from qt_ui.mad_editor import QtMadEditorWidget
        from qt_ui.mad_director import DirectorDialog
        app = W.QApplication.instance() or W.QApplication([])
        editor = QtMadEditorWidget()
        try:
            editor.session = self.session
            editor.shot_library = self.lib
            self.assertEqual(editor.btn_director.text(), "让 Agent 来剪辑")
            dlg = DirectorDialog(editor)
            dlg.show()
            app.processEvents()
            self.assertFalse(dlg.images.isChecked())
            self.assertEqual(dlg.notes.toPlainText(), "雨夜")
            dlg._preview("bad")
            self.assertFalse(dlg.confirm.isEnabled())
            mock_cli = ("import sys, pathlib, json; "
                        "data=sys.stdin.buffer.read().decode('utf8'); "
                        "assert '雨夜' in data; "
                        "pathlib.Path('reply.json').write_text(" + repr(json.dumps(self.reply)) + ",encoding='utf8')")
            def wait_finish():
                end = time.monotonic()+8
                while not dlg.run.isEnabled() and time.monotonic()<end:
                    app.processEvents()
                    time.sleep(.01)
                self.assertTrue(dlg.run.isEnabled(), dlg.status.text())
                self.assertIsNone(dlg.folder)
            with patch("qt_ui.mad_director.find_codex", return_value=sys.executable), \
                    patch("qt_ui.mad_director.codex_args", return_value=["-X", "utf8", "-c", mock_cli]):
                dlg.run.click()
                wait_finish()
            self.assertEqual(dlg.table.rowCount(), 2, dlg.status.text())
            self.assertFalse(self.session.dirty)
            dlg.toggle.click()
            self.assertFalse(dlg.confirm.isEnabled())
            dlg.toggle.click()
            self.assertTrue(dlg.confirm.isEnabled())
            dlg.table.item(1, 0).setCheckState(C.Qt.CheckState.Unchecked)
            dlg.confirm.click()
            self.assertEqual(dlg.result(), W.QDialog.DialogCode.Accepted)
            self.assertEqual(self.session.video_clips[0]["shot"], "1-4")
            self.assertEqual(self.session.video_clips[1]["shot"], "1-2")
            self.assertTrue(self.session.undo())
            with patch("qt_ui.mad_director.find_codex", return_value=sys.executable), \
                    patch("qt_ui.mad_director.codex_args", return_value=["-c", "import time; time.sleep(20)"]):
                dlg.run.click()
                end = time.monotonic()+4
                while dlg.process is None and time.monotonic()<end:
                    app.processEvents()
                    time.sleep(.01)
                self.assertIsNotNone(dlg.process)
                dlg.cancel.click()
                wait_finish()
            self.assertIn("已停止", dlg.status.text())
            with patch("qt_ui.mad_director.find_codex", return_value=str(self.root/"missing-cli.exe")):
                dlg.run.click()
                wait_finish()
            self.assertIn("未得到方案", dlg.status.text())
            with patch("qt_ui.mad_director.find_codex", return_value=None):
                dlg.run.click()
                self.assertIn("未找到", dlg.status.text())
            self.assertEqual(self.session.project, self.task.project)
        finally:
            editor.cleanup()
            editor.close()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
