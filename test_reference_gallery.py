"""Unit tests for qt_ui.reference_gallery (Task D · Character Reference & Avoid Gallery)."""
from __future__ import annotations

import copy
import gc
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6 import QtCore, QtGui, QtWidgets

from qt_ui.reference_gallery import (
    ReferenceGalleryDialog,
    canonical_path_key,
    load_image_with_exif,
    probe_image_thumbnail,
)
from qt_ui.theme import THEME


def _ensure_app() -> QtWidgets.QApplication:
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication(["test_reference_gallery"])
    return app


def _write_png(path: Path, size: tuple[int, int] = (48, 36), color: tuple[int, int, int] = (37, 116, 234)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "PNG")
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestReferenceGalleryDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_empty_lists_allowed_to_clear_and_avoid_alone_blocked(self) -> None:
        # Both empty -> valid clear
        dlg_empty = ReferenceGalleryDialog([], [], character="空门苍")
        try:
            self.assertEqual(dlg_empty.validate(), [])
            dlg_empty.accept()
            self.assertEqual(
                dlg_empty.result_data,
                {"character": "空门苍", "references": [], "avoid_references": []},
            )
        finally:
            dlg_empty.close()
            dlg_empty.deleteLater()

        # Avoid-only without protagonist references -> blocked
        with tempfile.TemporaryDirectory() as tmp:
            a1 = _write_png(Path(tmp) / "other.png")
            dlg_avoid = ReferenceGalleryDialog([], [str(a1)], character="空门苍")
            try:
                codes = {e["code"] for e in dlg_avoid.validate()}
                self.assertIn("avoid_without_references", codes)
                dlg_avoid.accept()
                self.assertIsNone(dlg_avoid.result_data)
                # Clearing all allows accept
                dlg_avoid.clear_all()
                dlg_avoid.accept()
                self.assertEqual(
                    dlg_avoid.result_data,
                    {"character": "空门苍", "references": [], "avoid_references": []},
                )
            finally:
                dlg_avoid.close()
                dlg_avoid.deleteLater()

    def test_duplicates_case_slash_brackets_japanese_and_same_name_diff_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = _write_png(root / "[Sub] 夢見鳥" / "空門蒼 [01].png")
            p2 = _write_png(root / "[Sub] 夢見鳥" / "空門蒼 [02].png")
            # Exact same filename in a different directory MUST NOT be falsely treated as duplicate/conflict!
            p1_other_dir = _write_png(root / "another_dir" / "空門蒼 [01].png", color=(200, 80, 120))

            p1_slash_upper = str(p1).replace("\\", "/").upper()
            self.assertEqual(canonical_path_key(str(p1)), canonical_path_key(p1_slash_upper))
            self.assertNotEqual(canonical_path_key(str(p1)), canonical_path_key(str(p1_other_dir)))

            in_refs = [str(p2), str(p1), p1_slash_upper]
            in_avoid = [str(p1_other_dir)]
            orig_refs = copy.deepcopy(in_refs)
            orig_avoid = copy.deepcopy(in_avoid)

            dlg = ReferenceGalleryDialog(in_refs, in_avoid, character="空门苍")
            try:
                # Preserves original order [p2, p1] while deduplicating case/slash variant of p1
                self.assertEqual(dlg.reference_paths(), [str(p2.resolve()), str(p1.resolve())])
                self.assertEqual(dlg.avoid_paths(), [str(p1_other_dir.resolve())])
                self.assertEqual(dlg.validate(), [])

                # Adding duplicate via add_paths skips same-column duplicate & ignores opposite-column item
                res = dlg.add_paths("references", [p1_slash_upper, str(p1_other_dir)])
                self.assertEqual(res, {"added": 0, "skipped_same": 1, "skipped_other": 1})

                dlg.character_edit.setText("空门苍（修改）")
                dlg.accept()
                self.assertIsNotNone(dlg.result_data)
                self.assertEqual(dlg.result_data["character"], "空门苍（修改）")
                self.assertEqual(dlg.result_data["references"], [str(p2.resolve()), str(p1.resolve())])
                self.assertEqual(dlg.result_data["avoid_references"], [str(p1_other_dir.resolve())])
                # JSON serializable
                json.dumps(dlg.result_data, ensure_ascii=False)
            finally:
                dlg.close()
                dlg.deleteLater()

            # Input lists strictly read-only
            self.assertEqual(in_refs, orig_refs)
            self.assertEqual(in_avoid, orig_avoid)

    def test_exif_orientation_display(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jpg = Path(tmp) / "portrait_[exif6]_蒼.jpg"
            img = Image.new("RGB", (60, 30), (30, 120, 240))
            exif = img.getexif()
            exif[274] = 6  # Rotate 90 CW -> displayed dimensions MUST be 30x60
            img.save(jpg, "JPEG", exif=exif)

            qimg, err = load_image_with_exif(str(jpg))
            self.assertIsNotNone(qimg)
            self.assertEqual(err, "")
            self.assertEqual((qimg.width(), qimg.height()), (30, 60))

            status, perr, dims, thumb = probe_image_thumbnail(str(jpg))
            self.assertEqual(status, "ok")
            self.assertEqual(perr, "")
            self.assertEqual(dims, (30, 60))
            self.assertIsNotNone(thumb)
            self.assertLess(thumb.width(), thumb.height())

    def test_corrupt_missing_and_cross_column_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = _write_png(root / "good.png")
            corrupt = root / "corrupt.png"
            corrupt.write_bytes(b"\x89PNG\r\n\x1a\nCORRUPT_DATA_BYTES")
            empty_file = root / "zero.png"
            empty_file.write_bytes(b"")
            missing = root / "does_not_exist.png"

            # Corrupt + missing + cross-column conflict (via Windows case/slash diff)
            good_variant = str(good).replace("\\", "/").upper()
            dlg = ReferenceGalleryDialog(
                [str(good), str(corrupt), str(empty_file), str(missing)],
                [good_variant],
                character="测试",
            )
            try:
                errs = dlg.validate()
                codes = {e["code"] for e in errs}
                self.assertIn("corrupt", codes)
                self.assertIn("missing", codes)
                self.assertIn("cross_column", codes)
                self.assertTrue(dlg.is_cross_column_conflict(canonical_path_key(str(good))))

                # Accept MUST be blocked while invalid
                dlg.accept()
                self.assertIsNone(dlg.result_data)

                # Remove bad items (indices 1, 2, 3 in references) & duplicate in avoid -> valid!
                self.assertEqual(dlg.remove_indices("references", [1, 2, 3]), 3)
                self.assertEqual(dlg.remove_indices("avoid_references", [0]), 1)
                self.assertEqual(dlg.validate(), [])
                dlg.accept()
                self.assertEqual(
                    dlg.result_data,
                    {"character": "测试", "references": [str(good.resolve())], "avoid_references": []},
                )
            finally:
                dlg.close()
                dlg.deleteLater()

    def test_cross_column_move_cancel_and_source_file_integrity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = _write_png(root / "a.png", color=(20, 80, 200))
            p2 = _write_png(root / "b.png", color=(40, 140, 220))
            p3 = _write_png(root / "c.png", color=(200, 60, 90))
            hashes_before = {p: _sha256(p) for p in (p1, p2, p3)}

            dlg = ReferenceGalleryDialog([str(p1), str(p2)], [str(p3)], character="空门苍")
            try:
                # Move p2 from references -> avoid_references (preserves order)
                self.assertEqual(dlg.move_indices("references", [1]), 1)
                self.assertEqual(dlg.reference_paths(), [str(p1.resolve())])
                self.assertEqual(dlg.avoid_paths(), [str(p3.resolve()), str(p2.resolve())])

                # Move p3 back to references
                self.assertEqual(dlg.move_indices("avoid_references", [0]), 1)
                self.assertEqual(dlg.reference_paths(), [str(p1.resolve()), str(p3.resolve())])
                self.assertEqual(dlg.avoid_paths(), [str(p2.resolve())])

                # Remove from list + clear_all MUST NEVER touch source files on disk
                self.assertEqual(dlg.remove_indices("references", [0]), 1)
                dlg.clear_all()
                self.assertEqual(dlg.reference_paths(), [])
                self.assertEqual(dlg.avoid_paths(), [])

                # Cancel returns None
                dlg.reject()
                self.assertIsNone(dlg.result_data)
            finally:
                dlg.close()
                dlg.deleteLater()

            # Verify every source file is completely intact (exists + identical SHA-256)
            for p, expected_hash in hashes_before.items():
                self.assertTrue(p.is_file(), f"Source file unexpectedly missing: {p}")
                self.assertEqual(_sha256(p), expected_hash)

    def test_large_gallery_async_close_and_theme_lifecycle_safety(self) -> None:
        # 1,650 missing synthetic paths exercises async background prober + immediate close without crash
        many_refs = [f"Z:/nonexistent_gallery_dir/ref_{i:04d}.png" for i in range(1650)]
        dlg = ReferenceGalleryDialog(many_refs, [], character="大量测试")
        dlg.show()
        self.app.processEvents()
        self.assertEqual(dlg._ref_model.rowCount(), 1650)
        THEME.set_dark(True)
        self.app.processEvents()
        # Close while async prober may still be running -> must cleanly join and never write back
        dlg.reject()
        self.assertIsNone(dlg.result_data)
        dlg.close()
        dlg.deleteLater()
        self.app.processEvents()
        gc.collect()
        THEME.set_dark(False)


if __name__ == "__main__":
    unittest.main()
