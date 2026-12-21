"""Unit tests for qt_ui.project_health (Task E · Project File & Output Health Checker)."""
from __future__ import annotations

import copy
import gc
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtWidgets

from qt_ui.project_health import (
    ProjectHealthDialog,
    inspect_manifest,
    probe_single_file,
    validate_relink_candidate,
)
from qt_ui.theme import THEME


def _ensure_app() -> QtWidgets.QApplication:
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication(["test_project_health"])
    return app


class TestProjectHealth(unittest.TestCase):
    def test_relink_failed_write_rolls_back_and_retry_survives_reopen(self):
        import workflow_state as ws
        from qt_ui.pages import ProjectPage
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = ws.ProjectContext()
            manifest = ctx.create_project(root)
            old = str(root / "missing.wav")
            ctx.update(source_audio=old)
            original = manifest.read_bytes()
            replacement = root / "relinked.wav"
            replacement.write_bytes(b"fixture")
            page = ProjectPage(ctx, mock.Mock())
            def confirm(dialog):
                self.assertTrue(dialog.wait_for_scan(timeout=3.0))
                self.assertTrue(dialog.stage_relink("source_audio", str(replacement))[0])
                dialog.accept()
                return dialog.result()
            try:
                with mock.patch.object(ProjectHealthDialog, "exec", confirm):
                    with mock.patch.object(ctx, "save", side_effect=PermissionError("locked")):
                        page.project_health()
                    self.assertEqual(ctx.source_audio, old)
                    self.assertEqual(manifest.read_bytes(), original)
                    self.assertEqual(page.shell.toast.call_args.kwargs["tone"], "error")
                    page.project_health()
                reopened = ws.ProjectContext()
                reopened.open_project(manifest)
                self.assertEqual(reopened.source_audio, str(replacement.resolve()))
            finally:
                page.close()
                page.deleteLater()

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_legacy_manifest_relative_paths_empty_and_optional_tracks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "audio").mkdir()
            (base / "audio" / "main.flac").write_bytes(b"FLAC_DATA" * 10)
            (base / "lyrics.lrc").write_bytes(b"")  # 0-byte empty file

            # Legacy karaokemad.project.v1 snapshot missing newer optional fields
            legacy_manifest = {
                "schema": "karaokemad.project.v1",
                "song_title": "旧版工程",
                "source_audio": "audio/main.flac",  # relative path
                "lyrics_file": "lyrics.lrc",        # relative empty file
                "timed_lrc": "missing/timed.lrc",   # relative missing file
            }
            orig = copy.deepcopy(legacy_manifest)

            items = inspect_manifest(legacy_manifest, base)
            self.assertEqual(legacy_manifest, orig)  # Strictly read-only

            by_key = {it["key"]: it for it in items}
            for it in items:
                self.assertTrue({"key", "path", "status", "size_bytes", "optional"}.issubset(it.keys()))
                self.assertIn(it["status"], {"ok", "missing", "empty", "unset", "inaccessible"})

            self.assertEqual(by_key["source_audio"]["status"], "ok")
            self.assertEqual(by_key["source_audio"]["size_bytes"], 90)
            self.assertFalse(by_key["source_audio"]["optional"])
            self.assertEqual(by_key["source_audio"]["path"], str((base / "audio" / "main.flac").resolve()))

            self.assertEqual(by_key["lyrics_file"]["status"], "empty")
            self.assertEqual(by_key["lyrics_file"]["size_bytes"], 0)
            self.assertFalse(by_key["lyrics_file"]["optional"])

            self.assertEqual(by_key["timed_lrc"]["status"], "missing")
            self.assertIsNone(by_key["timed_lrc"]["size_bytes"])
            self.assertTrue(by_key["timed_lrc"]["optional"])

            # Unconfigured optional audio tracks
            for opt_key in ("instrumental_audio", "vocals_audio", "chorus_audio"):
                self.assertEqual(by_key[opt_key]["status"], "unset")
                self.assertIsNone(by_key[opt_key]["size_bytes"])
                self.assertTrue(by_key[opt_key]["optional"])

    def test_inaccessible_permission_error_and_directory_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret = base / "locked.wav"
            secret.write_bytes(b"RIFF1234")
            subdir = base / "a_folder"
            subdir.mkdir()

            # Simulate ACL read denial (stat succeeds, open raises PermissionError)
            with mock.patch("builtins.open", side_effect=PermissionError("Access denied")):
                st, sz = probe_single_file(str(secret))
                self.assertEqual(st, "inaccessible")
                self.assertEqual(sz, 8)

            # Simulate stat PermissionError directly via inspect_manifest
            with mock.patch("os.stat", side_effect=PermissionError("No permission")):
                items = inspect_manifest({"source_audio": str(secret)}, base)
                by_key = {i["key"]: i for i in items}
                self.assertEqual(by_key["source_audio"]["status"], "inaccessible")
                self.assertIsNone(by_key["source_audio"]["size_bytes"])

            # Passing a directory path for a file slot is treated as missing (not empty file!)
            st_dir, sz_dir = probe_single_file(str(subdir))
            self.assertEqual(st_dir, "missing")
            self.assertIsNone(sz_dir)

    def test_duplicate_references_and_folding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vid = base / "BG_Video.mp4"
            vid.write_bytes(b"MP4DATA" * 16)

            manifest = {
                "song_title": "重复引用测试",
                "mad_videos": [str(vid), str(vid).lower().replace("\\", "/")],
                "exports": {
                    "mad_video": "BG_Video.mp4",
                    "karaoke_on": str(vid).upper(),
                },
            }
            orig = copy.deepcopy(manifest)

            dlg = ProjectHealthDialog(manifest, base)
            try:
                self.assertTrue(dlg.wait_for_scan(timeout=3.0))
                dlg.set_filter("ok")
                # Unfolded: 4 distinct keys referencing the same file
                self.assertEqual(len(dlg.visible_keys()), 4)

                # Folded: collapses all 4 case/slash/relative duplicates into 1 row
                dlg.set_collapse_duplicates(True)
                self.assertEqual(len(dlg.visible_keys()), 1)
                self.assertIn("4 处引用", dlg.meta_shared_lbl.text())

                # Copy path copies full resolved path cleanly
                copied = dlg.copy_current_path()
                self.assertEqual(copied, str(vid.resolve()))
            finally:
                dlg.close()
                dlg.deleteLater()
            self.assertEqual(manifest, orig)

    def test_relink_validation_accept_cancel_and_forbidden_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            good_audio = base / "new_song.flac"
            good_audio.write_bytes(b"FLAC_OK" * 20)
            good_mp4 = base / "new_on_vocal.mp4"
            good_mp4.write_bytes(b"MP4_OK" * 20)
            good_bg = base / "new_bg.mkv"
            good_bg.write_bytes(b"MKV_OK" * 20)
            wrong_txt = base / "wrong_type.txt"
            wrong_txt.write_text("hello", encoding="utf-8")
            empty_mp4 = base / "zero.mp4"
            empty_mp4.write_bytes(b"")
            export_dir = base / "exports"
            export_dir.mkdir()

            manifest = {
                "song_title": "重连验证",
                "source_audio": str(base / "old_missing.flac"),
                "lyrics_file": str(wrong_txt),  # ok
                "mad_videos": [str(base / "old_missing_bg.mp4")],
                "export_dir": str(export_dir),
                "mad_work_dir": str(base / "mad"),
                "exports": {
                    "karaoke_on": str(export_dir / "old_missing_on.mp4"),
                },
            }
            orig = copy.deepcopy(manifest)

            dlg = ProjectHealthDialog(manifest, base)
            try:
                self.assertTrue(dlg.wait_for_scan(timeout=3.0))

                # Output & work directories are strictly forbidden from relinking
                ok_dir, _ = dlg.stage_relink("export_dir", str(good_mp4))
                self.assertFalse(ok_dir)
                ok_mad_dir, _ = dlg.stage_relink("mad_work_dir", str(good_mp4))
                self.assertFalse(ok_mad_dir)

                # Category mismatch, missing file, and empty file are rejected
                ok_cat, msg_cat = dlg.stage_relink("source_audio", str(wrong_txt))
                self.assertFalse(ok_cat)
                self.assertIn("类别不匹配", msg_cat)

                ok_empty, msg_empty = dlg.stage_relink("exports.karaoke_on", str(empty_mp4))
                self.assertFalse(ok_empty)
                self.assertIn("空文件", msg_empty)

                ok_missing, _ = dlg.stage_relink("source_audio", str(base / "still_missing.flac"))
                self.assertFalse(ok_missing)

                # Valid relinks for source_audio, exports.karaoke_on, mad_videos.0
                self.assertTrue(dlg.stage_relink("source_audio", str(good_audio))[0])
                self.assertTrue(dlg.stage_relink("exports.karaoke_on", str(good_mp4))[0])
                self.assertTrue(dlg.stage_relink("mad_videos.0", str(good_bg))[0])

                # Accept returns exact changed relinks dict (JSON serializable)
                dlg.accept()
                expected = {
                    "source_audio": str(good_audio.resolve()),
                    "mad_videos.0": str(good_bg.resolve()),
                    "exports.karaoke_on": str(good_mp4.resolve()),
                }
                self.assertEqual(dlg.relinks, expected)
                self.assertEqual(json.loads(json.dumps(dlg.relinks)), expected)
            finally:
                dlg.close()
                dlg.deleteLater()

            # Cancel returns empty dict even after staging relinks
            dlg_cancel = ProjectHealthDialog(manifest, base)
            try:
                self.assertTrue(dlg_cancel.wait_for_scan(timeout=3.0))
                self.assertTrue(dlg_cancel.stage_relink("source_audio", str(good_audio))[0])
                dlg_cancel.reject()
                self.assertEqual(dlg_cancel.relinks, {})
            finally:
                dlg_cancel.close()
                dlg_cancel.deleteLater()

            # Manifest untouched & disk files intact
            self.assertEqual(manifest, orig)
            self.assertTrue(good_audio.is_file() and good_mp4.is_file() and good_bg.is_file())

    def test_slow_network_path_non_blocking_close_and_large_list_lifecycle(self) -> None:
        gate = threading.Event()
        entered = threading.Event()

        def slow_probe(path_str: str) -> tuple[str, int | None]:
            entered.set()
            gate.wait(timeout=3.0)
            return "missing", None

        manifest = {
            "song_title": "慢盘网络路径测试",
            "source_audio": r"\\slow-nas\share\song.flac",
            "mad_videos": [f"Z:/fake_share/clip_{i:04d}.mp4" for i in range(1650)],
        }
        t0 = time.perf_counter()
        dlg = ProjectHealthDialog(manifest, None, probe_fn=slow_probe)
        elapsed_open = time.perf_counter() - t0
        # Opening must return promptly without waiting on slow_probe
        self.assertLess(elapsed_open, 1.5)
        self.assertGreaterEqual(dlg._model.rowCount(), 1650)

        dlg.show()
        self.app.processEvents()
        self.assertTrue(entered.wait(timeout=2.0))

        THEME.set_dark(True)
        self.app.processEvents()
        # Close while slow network probe is still blocked -> must NOT hang and must discard late results
        t_close = time.perf_counter()
        dlg.reject()
        dlg.close()
        dlg.deleteLater()
        self.app.processEvents()
        self.assertLess(time.perf_counter() - t_close, 1.0)
        self.assertEqual(dlg.relinks, {})

        # Unblock worker AFTER dialog destroyed -> must not crash or write back
        gate.set()
        time.sleep(0.05)
        self.app.processEvents()
        gc.collect()
        THEME.set_dark(False)


if __name__ == "__main__":
    unittest.main()
