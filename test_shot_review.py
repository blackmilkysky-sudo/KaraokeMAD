"""Qt unit tests for qt_ui.shot_review.ShotReviewDialog using temporary fixtures."""
from __future__ import annotations

from contextlib import redirect_stderr
from copy import deepcopy
import gc
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PySide6 import QtCore, QtGui, QtWidgets

from qt_ui.shot_review import (
    CELL_HEIGHT,
    CELL_WIDTH,
    HD_CACHE_MAX_ITEMS,
    HD_FRAME_TARGET_WIDTH,
    SHEET_COLS,
    SHEET_PER_PAGE,
    SHEET_ROWS,
    THUMB_HEIGHT,
    THUMB_WIDTH,
    ShotReviewDialog,
    build_ffmpeg_frame_command,
    compute_shot_frame,
    resolve_thumbnail_spec,
)
from qt_ui.theme import THEME


def _create_contact_sheet(
    path: Path,
    cell_colors: dict[int, tuple[int, int, int]],
    *,
    width: int = SHEET_COLS * CELL_WIDTH,
    height: int = SHEET_ROWS * CELL_HEIGHT,
) -> Path:
    """Create a synthetic storyboard JPEG where each slot's top 128x72 has a distinct RGB color."""
    img = QtGui.QImage(width, height, QtGui.QImage.Format.Format_RGB32)
    img.fill(QtGui.QColor(18, 24, 36))
    painter = QtGui.QPainter(img)
    for slot, (r, g, b) in cell_colors.items():
        col = slot % SHEET_COLS
        row = slot // SHEET_COLS
        x = col * CELL_WIDTH
        y = row * CELL_HEIGHT
        painter.fillRect(x, y, THUMB_WIDTH, THUMB_HEIGHT, QtGui.QColor(r, g, b))
        # Distinct bright bar in the bottom 16px caption area to ensure it is NOT cropped into the frame
        painter.fillRect(x, y + THUMB_HEIGHT, CELL_WIDTH, CELL_HEIGHT - THUMB_HEIGHT, QtGui.QColor(255, 255, 0))
    painter.end()
    ok = img.save(str(path), "JPG", 98)
    assert ok, f"Failed to save synthetic contact sheet: {path}"
    return path


class TestShotReviewDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        THEME.set_dark(False)

    def _pump(self) -> None:
        QtWidgets.QApplication.processEvents()

    def _wait_until(self, predicate, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            QtWidgets.QApplication.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        QtWidgets.QApplication.processEvents()
        return bool(predicate())

    def _make_hd_qimage(self, r: int, g: int, b: int, width: int = 800, height: int = 450) -> QtGui.QImage:
        img = QtGui.QImage(width, height, QtGui.QImage.Format.Format_RGB32)
        img.fill(QtGui.QColor(r, g, b))
        return img

    def _sample_project_and_library(self, root: Path) -> tuple[dict, dict]:
        video_a = root / "ep01.mp4"
        video_b = root / "cg01.mp4"
        # Contact sheets only (intentionally no .mp4 files to prove no video decoding occurs)
        _create_contact_sheet(
            root / "ep01_1.jpg",
            {
                0: (220, 40, 40),   # 1-1 -> red
                1: (40, 180, 70),   # 1-2 -> green
                2: (40, 90, 220),   # 1-3 -> blue
                3: (210, 140, 30),  # 1-4 -> orange
                79: (170, 50, 200), # 1-80 -> purple
            },
        )
        _create_contact_sheet(
            root / "ep01_2.jpg",
            {
                0: (30, 190, 200),  # 1-81 -> cyan
                71: (230, 60, 150), # 1-152 -> magenta (slot 71 = row 7, col 1)
            },
        )
        _create_contact_sheet(
            root / "ep01_3.jpg",
            {
                14: (120, 210, 80), # 1-175 -> lime
            },
        )
        # Single-cell 128x88 still sheet (matching mad/engine.py still format)
        _create_contact_sheet(root / "cg01_1.jpg", {0: (90, 150, 240)}, width=128, height=88)

        project = {
            "schema": "utatsumugi.timeline.v1",
            "name": "测试 MAD 工程",
            "fps": {"num": 24000, "den": 1001},
            "media": {
                "videos": [
                    {
                        "id": "v1",
                        "path": str(video_a),
                        "original": str(root / "orig" / "EP01_1080p.mkv"),
                        "fps": 24000 / 1001,
                    },
                    {
                        "id": "v2",
                        "path": str(video_b),
                        "original": str(root / "orig" / "CG_Night.png"),
                        "fps": 24000 / 1001,
                    },
                ],
                "audios": [],
            },
            "metadata": {
                "vision": {
                    "enabled": True,
                    "character": "空门苍",
                    "threshold": 0.88,
                }
            },
        }
        library = {
            "1-1": {
                "source": 0,
                "start": 24,
                "end": 96,
                "motion": 2.45,
                "vision": {
                    "tags": ["特写", "微笑"],
                    "character": "空门苍",
                    "similarity": 0.9234,
                    "target": True,
                    "faces": 1,
                    "manual": False,
                    "note": "正脸清晰",
                },
            },
            "1-2": {
                "source": 0,
                "start": 100,
                "end": 180,
                "motion": 1.80,
                "vision": {
                    "tags": ["有角色", "街道"],
                    "character": "空门苍",
                    "similarity": 0.812,
                    "target": False,
                    "faces": 1,
                    "manual": False,
                    "note": "侧脸略暗",
                },
            },
            "1-3": {
                "source": 0,
                "start": 200,
                "end": 288,
                "motion": 0.65,
                "vision": {
                    "tags": ["星空", "海边"],
                    "character": "空门苍",
                    "similarity": 0.0,
                    "target": False,
                    "faces": 0,
                    "manual": False,
                    "note": "",
                },
            },
            "1-4": {
                "source": 0,
                "start": 300,
                "end": 372,
                "motion": 3.10,
                "vision": {
                    "tags": ["花", "背影"],
                    "character": "空门苍",
                    "similarity": 0.71,
                    "target": True,
                    "faces": 1,
                    "manual": True,
                    "note": "历史人工确认",
                },
            },
            "1-152": {
                "source": 0,
                "start": 4800,
                "end": 4896,
                "motion": 4.20,
                "vision": {
                    "tags": ["人物", "有角色"],
                    "character": "空门苍",
                    "similarity": 0.845,
                    "target": False,
                    "faces": 1,
                    "manual": False,
                    "note": "",
                },
            },
            "1-175": {
                "source": 0,
                "start": 6000,
                "end": 6072,
                "motion": 1.15,
                # No vision key at all (e.g. partial / unanalyzed shot)
            },
            "2-1": {
                "source": 1,
                "start": 4,
                "end": 92,
                "motion": 0.0,
                "vision": {
                    "tags": ["夜景", "蝴蝶"],
                    "character": "鸣濑白羽",
                    "similarity": 0.62,
                    "target": False,
                    "faces": 0,
                    "manual": False,
                    "note": "过场 CG",
                },
            },
        }
        return project, library

    def test_thumbnail_spec_and_lazy_loading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, library = self._sample_project_and_library(root)
            vpath = project["media"]["videos"][0]["path"]

            # Coordinate calculation check
            spec_1 = resolve_thumbnail_spec(vpath, "1-1")
            self.assertEqual(spec_1, (root / "ep01_1.jpg", 0, 0, 1))
            spec_80 = resolve_thumbnail_spec(vpath, "1-80")
            self.assertEqual(spec_80, (root / "ep01_1.jpg", 9 * 128, 7 * 88, 1))
            spec_81 = resolve_thumbnail_spec(vpath, "1-81")
            self.assertEqual(spec_81, (root / "ep01_2.jpg", 0, 0, 2))
            spec_152 = resolve_thumbnail_spec(vpath, "1-152")
            self.assertEqual(spec_152, (root / "ep01_2.jpg", 1 * 128, 7 * 88, 2))
            self.assertIsNone(resolve_thumbnail_spec(vpath, "invalid"))
            self.assertIsNone(resolve_thumbnail_spec(vpath, "1-0"))

            # Add page-1 and page-2 filler shots so page 2 and page 3 sit well outside initial viewport
            for k in range(5, 45):
                library[f"1-{k}"] = {"source": 0, "start": k * 50, "end": k * 50 + 48, "motion": 1.0}
            for k in range(140, 161):
                if f"1-{k}" not in library:
                    library[f"1-{k}"] = {"source": 0, "start": k * 50, "end": k * 50 + 48, "motion": 1.0}

            dlg = ShotReviewDialog(project, library)
            dlg.show()
            self._pump()

            # Only page 1 should have been read; pages 2 and 3 must stay untouched (lazy!)
            loaded_names = {p.name for p in dlg._thumbs.loaded_sheet_paths}
            self.assertIn("ep01_1.jpg", loaded_names)
            self.assertNotIn("ep01_2.jpg", loaded_names)
            self.assertNotIn("ep01_3.jpg", loaded_names)

            # Selecting 1-152 lazily loads page 2 while page 3 remains untouched
            self.assertTrue(dlg.select_shot("1-152"))
            self._pump()
            loaded_names = {p.name for p in dlg._thumbs.loaded_sheet_paths}
            self.assertIn("ep01_2.jpg", loaded_names)
            self.assertNotIn("ep01_3.jpg", loaded_names)
            self.assertTrue(dlg.preview_canvas.has_pixmap())

            pm_152 = dlg._thumbs.get_pixmap(vpath, "1-152")
            self.assertIsNotNone(pm_152)
            self.assertEqual((pm_152.width(), pm_152.height()), (THUMB_WIDTH, THUMB_HEIGHT))
            center_c = pm_152.toImage().pixelColor(64, 36)
            self.assertGreater(center_c.red(), 200)
            self.assertLess(center_c.green(), 95)
            self.assertGreater(center_c.blue(), 120)
            # Bottom row of the 128x72 crop must NOT contain the yellow caption bar (255, 255, 0)
            bottom_c = pm_152.toImage().pixelColor(64, 70)
            self.assertLess(bottom_c.green(), 110)

            # Selecting 1-175 lazily loads page 3
            self.assertTrue(dlg.select_shot("1-175"))
            self._pump()
            loaded_names = {p.name for p in dlg._thumbs.loaded_sheet_paths}
            self.assertIn("ep01_3.jpg", loaded_names)
            self.assertTrue(dlg.preview_canvas.has_pixmap())

            # Still single-cell 128x88 sheet works too
            self.assertTrue(dlg.select_shot("2-1"))
            self._pump()
            self.assertTrue(dlg.preview_canvas.has_pixmap())
            dlg.reject()

    def test_search_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, library = self._sample_project_and_library(root)
            library["1-1"]["vision"].update(motion_x=-1, framing="中景")
            dlg = ShotReviewDialog(project, library)

            # Natural numerical ordering: 1-1, 1-2, 1-3, 1-4, 1-152, 1-175, 2-1
            self.assertEqual(dlg.visible_shots(), ["1-1", "1-2", "1-3", "1-4", "1-152", "1-175", "2-1"])

            # Filter: matched (1-1 auto target, 1-4 manual target)
            dlg.set_filter("matched")
            self.assertEqual(dlg.visible_shots(), ["1-1", "1-4"])

            # Filter: review (1-2 faces=1 target=False, 1-152 faces=1 target=False, 1-175 no vision)
            dlg.set_filter("review")
            self.assertEqual(dlg.visible_shots(), ["1-2", "1-152", "1-175"])

            # Filter: no_face (1-3 faces=0, 2-1 faces=0)
            dlg.set_filter("no_face")
            self.assertEqual(dlg.visible_shots(), ["1-3", "2-1"])

            # Search by shot ID
            dlg.set_filter("all")
            dlg.set_search_text("1-152")
            self.assertEqual(dlg.visible_shots(), ["1-152"])

            dlg.set_search_text("中景 向左")
            self.assertEqual(dlg.visible_shots(), ["1-1"])

            # Search by tag
            dlg.set_search_text("蝴蝶")
            self.assertEqual(dlg.visible_shots(), ["2-1"])

            # Search by character
            dlg.set_search_text("鸣濑白羽")
            self.assertEqual(dlg.visible_shots(), ["2-1"])

            # Multi-token search (character + tag)
            dlg.set_search_text("空门苍 微笑")
            self.assertEqual(dlg.visible_shots(), ["1-1"])

            # No matches -> clean empty state, reset restores all
            dlg.set_search_text("不存在的关键词xyz")
            self.assertEqual(dlg.visible_shots(), [])
            self.assertEqual(dlg.selected_shot, "")
            dlg.reset_filters()
            self.assertEqual(len(dlg.visible_shots()), 7)
            dlg.reject()

    def test_detail_fields_and_similarity_not_probability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, library = self._sample_project_and_library(root)
            dlg = ShotReviewDialog(project, library)

            dlg.select_shot("1-1")
            self._pump()
            self.assertEqual(dlg.source_name_lbl.text(), "EP01_1080p.mkv")
            self.assertIn("F24–F96", dlg.time_lbl.text())
            self.assertIn("0.923", dlg.similarity_lbl.text())
            self.assertNotIn("%", dlg.similarity_lbl.text())
            self.assertNotIn("概率", dlg.similarity_lbl.text())
            self.assertEqual(dlg.note_edit.text(), "正脸清晰")
            dlg.reject()

    def test_overrides_contract_restore_auto_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, library = self._sample_project_and_library(root)
            project_snap = deepcopy(project)
            library_snap = deepcopy(library)
            files_before = sorted(p.name for p in root.rglob("*"))

            dlg = ShotReviewDialog(project, library)

            # 1) Mark 1-152 as target + edit tags to ["夜景"] (matches prompt example!)
            self.assertTrue(dlg.select_shot("1-152"))
            dlg.btn_target.click()
            dlg.tags_edit.setText("夜景")
            dlg.tags_edit.editingFinished.emit()

            # 2) Mark 1-2 as non-target (explicit manual confirmation)
            self.assertTrue(dlg.select_shot("1-2"))
            dlg.btn_non_target.click()

            # 3) Mark 1-3 as skip
            self.assertTrue(dlg.select_shot("1-3"))
            dlg.btn_skip.click()

            # 4) Restore previously manual 1-4 back to auto -> must serialize as null (None)
            self.assertTrue(dlg.select_shot("1-4"))
            self.assertTrue(dlg.btn_restore_auto.isEnabled())
            dlg.btn_restore_auto.click()

            # 5) Edit auto shot 2-1, then click restore auto -> reverts to unmodified (omitted!)
            self.assertTrue(dlg.select_shot("2-1"))
            dlg.btn_target.click()
            dlg.btn_restore_auto.click()

            # Leave selection on 1-152 for host locate verification
            self.assertTrue(dlg.select_shot("1-152"))
            dlg.accept()

            self.assertEqual(dlg.selected_shot, "1-152")
            self.assertEqual(
                dlg.overrides,
                {
                    "1-2": {"target": False, "tags": ["有角色", "街道"], "skip": False, "note": "侧脸略暗"},
                    "1-3": {"target": False, "tags": ["星空", "海边"], "skip": True},
                    "1-4": None,
                    "1-152": {"target": True, "tags": ["夜景"], "skip": False},
                },
            )
            # Untouched shots and reverted auto shots must not appear
            self.assertNotIn("1-1", dlg.overrides)
            self.assertNotIn("1-175", dlg.overrides)
            self.assertNotIn("2-1", dlg.overrides)

            # JSON serialization emits exact null for restored-auto item
            encoded = json.dumps(dlg.overrides, ensure_ascii=False)
            decoded = json.loads(encoded)
            self.assertIsNone(decoded["1-4"])
            self.assertEqual(decoded["1-152"], {"target": True, "tags": ["夜景"], "skip": False})

            # Verify read-only contract and zero disk writes
            self.assertEqual(project, project_snap)
            self.assertEqual(library, library_snap)
            self.assertEqual(sorted(p.name for p in root.rglob("*")), files_before)

            # Cancel discards overrides and writes no files
            dlg_cancel = ShotReviewDialog(project, library)
            dlg_cancel.select_shot("1-152")
            dlg_cancel.btn_target.click()
            dlg_cancel.set_current_tags(["夜景"])
            self.assertIn("1-152", dlg_cancel.collect_overrides())
            dlg_cancel.reject()
            self.assertEqual(dlg_cancel.overrides, {})
            self.assertEqual(project, project_snap)
            self.assertEqual(library, library_snap)
            self.assertEqual(sorted(p.name for p in root.rglob("*")), files_before)

    def test_empty_no_model_no_thumbnail_and_legacy_project(self) -> None:
        # 1) Empty project & empty library (and None inputs)
        for proj_in, lib_in in (({}, {}), (None, None)):
            dlg_empty = ShotReviewDialog(proj_in, lib_in)
            dlg_empty.show()
            self._pump()
            self.assertEqual(dlg_empty.visible_shots(), [])
            self.assertEqual(dlg_empty.selected_shot, "")
            self.assertFalse(dlg_empty.btn_target.isEnabled())
            dlg_empty.accept()
            self.assertEqual(dlg_empty.overrides, {})
            self.assertEqual(dlg_empty.selected_shot, "")

        # 2) No vision model + no thumbnails + corrupt sheet
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "corrupt_1.jpg").write_bytes(b"not-a-valid-jpeg")
            project = {
                "media": {
                    "videos": [
                        {"id": "v1", "path": str(root / "missing.mp4")},
                        {"id": "v2", "path": str(root / "corrupt.mp4")},
                    ]
                }
            }
            library = {
                "1-1": {"source": 0, "start": 0, "end": 48, "motion": 1.2},
                "2-1": {"source": 1, "start": 10, "end": 70, "motion": 2.5},
            }
            dlg = ShotReviewDialog(project, library)
            dlg.show()
            self._pump()
            self.assertFalse(dlg.preview_canvas.has_pixmap())
            self.assertIn("未计算", dlg.similarity_lbl.text())

            # Skip a shot without vision must NOT emit "target": None
            dlg.select_shot("1-1")
            dlg.btn_skip.click()
            dlg.select_shot("2-1")
            dlg.tags_edit.setText("夜景、星空")
            dlg.accept()
            self.assertEqual(dlg.overrides["1-1"], {"tags": [], "skip": True})
            self.assertNotIn("target", dlg.overrides["1-1"])
            self.assertEqual(dlg.overrides["2-1"], {"tags": ["夜景", "星空"], "skip": False})
            self.assertNotIn("target", dlg.overrides["2-1"])

        # 3) Legacy timeline.json format ("sources" instead of "media.videos", no "fps"/"metadata")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _create_contact_sheet(root / "old_ep_1.jpg", {0: (50, 120, 230)})
            legacy_project = {
                "audio": str(root / "song.wav"),
                "duration": 120.0,
                "bpm": 128.0,
                "sources": [{"path": str(root / "old_ep.mp4"), "original": str(root / "legacy_anime.mp4")}],
                "cuts": [],
            }
            legacy_library = {
                "1-1": {"source": 0, "start": 0, "end": 72, "motion": 2.0},
            }
            dlg_old = ShotReviewDialog(legacy_project, legacy_library)
            dlg_old.show()
            self._pump()
            self.assertEqual(dlg_old.selected_shot, "1-1")
            self.assertEqual(dlg_old.source_name_lbl.text(), "legacy_anime.mp4")
            self.assertTrue(dlg_old.preview_canvas.has_pixmap())
            dlg_old.btn_target.click()
            dlg_old.accept()
            self.assertEqual(dlg_old.overrides, {"1-1": {"target": True, "tags": [], "skip": False}})

    def test_tag_chips_and_keyboard_shortcuts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, library = self._sample_project_and_library(root)
            dlg = ShotReviewDialog(project, library)
            dlg.show()
            self._pump()

            # Toggle preset tags & remove via chip click
            dlg.select_shot("1-152")
            dlg._toggle_preset_tag("夜景")
            self.assertIn("夜景", dlg.tags_edit.text())
            # Click the chip corresponding to "人物" to remove it
            chip_btns = [w for w in dlg._tag_chip_widgets if isinstance(w, QtWidgets.QPushButton)]
            renwu_btn = next(b for b in chip_btns if b.text().startswith("人物"))
            renwu_btn.click()
            self.assertEqual(dlg.collect_overrides()["1-152"]["tags"], ["有角色", "夜景"])

            # Keyboard shortcut '1' outside text input marks target
            dlg.shot_list.setFocus()
            self._pump()
            ev_1 = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, QtCore.Qt.Key.Key_1, QtCore.Qt.KeyboardModifier.NoModifier, "1")
            dlg.keyPressEvent(ev_1)
            self.assertTrue(dlg.collect_overrides()["1-152"]["target"])

            # Keyboard shortcut '3' outside text input marks skip
            ev_3 = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, QtCore.Qt.Key.Key_3, QtCore.Qt.KeyboardModifier.NoModifier, "3")
            dlg.keyPressEvent(ev_3)
            self.assertTrue(dlg.collect_overrides()["1-152"]["skip"])

            # When focus is inside tags_edit, pressing '1' must NOT trigger target shortcut
            dlg.tags_edit.setFocus()
            self._pump()
            ev_1_in_edit = QtGui.QKeyEvent(
                QtCore.QEvent.Type.KeyPress, QtCore.Qt.Key.Key_1, QtCore.Qt.KeyboardModifier.NoModifier, "1"
            )
            dlg.keyPressEvent(ev_1_in_edit)
            # Still skipped (shortcut was NOT triggered while editing text)
            self.assertTrue(dlg.collect_overrides()["1-152"]["skip"])
            dlg.reject()

    def test_theme_toggle_lifecycle_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, library = self._sample_project_and_library(root)
            dlg = ShotReviewDialog(project, library)
            dlg.show()
            self._pump()
            THEME.set_dark(True)
            self._pump()
            THEME.set_dark(False)
            self._pump()
            dlg.reject()
            dlg.deleteLater()
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
            del dlg
            gc.collect()
            self._pump()

            # Toggling theme after dialog destruction must emit ZERO dangling C++ RuntimeErrors
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                THEME.set_dark(True)
                self._pump()
                THEME.set_dark(False)
                self._pump()
            self.assertEqual(err_buf.getvalue(), "")

    def test_compute_shot_frame_exclusive_end_and_ffmpeg_command(self) -> None:
        # Normal shot [24, 96): valid indices 24..95 (end is exclusive!)
        self.assertEqual(compute_shot_frame(24, 96, "first"), 24)
        self.assertEqual(compute_shot_frame(24, 96, "mid"), 59)
        self.assertEqual(compute_shot_frame(24, 96, "last"), 95)

        # 2-frame shot [10, 12): valid indices 10..11, NEVER 12
        self.assertEqual(compute_shot_frame(10, 12, "first"), 10)
        self.assertEqual(compute_shot_frame(10, 12, "mid"), 10)
        self.assertEqual(compute_shot_frame(10, 12, "last"), 11)

        # 1-frame shot [10, 11): all positions resolve cleanly to 10
        self.assertEqual(compute_shot_frame(10, 11, "first"), 10)
        self.assertEqual(compute_shot_frame(10, 11, "mid"), 10)
        self.assertEqual(compute_shot_frame(10, 11, "last"), 10)

        # Empty / reversed / missing ranges must return None
        for pos in ("first", "mid", "last"):
            self.assertIsNone(compute_shot_frame(10, 10, pos))
            self.assertIsNone(compute_shot_frame(20, 10, pos))
            self.assertIsNone(compute_shot_frame(None, 20, pos))
            self.assertIsNone(compute_shot_frame(10, None, pos))

        # Negative start clamps to 0 while honoring exclusive end
        self.assertEqual(compute_shot_frame(-5, 10, "first"), 0)
        self.assertEqual(compute_shot_frame(-5, 10, "last"), 9)

        # Separate-argument FFmpeg command (no shell string, ~800px aspect-preserving PNG to stdout)
        cmd = build_ffmpeg_frame_command("ffmpeg.exe", r"D:\demo\ep 01.mp4", 240, 24.0, HD_FRAME_TARGET_WIDTH)
        self.assertIsInstance(cmd, list)
        self.assertEqual(cmd[0], "ffmpeg.exe")
        self.assertIn("-nostdin", cmd)
        self.assertIn("-ss", cmd)
        self.assertEqual(cmd[cmd.index("-ss") + 1], "10.000000")
        self.assertEqual(cmd[cmd.index("-i") + 1], r"D:\demo\ep 01.mp4")
        self.assertEqual(cmd[cmd.index("-frames:v") + 1], "1")
        vf = cmd[cmd.index("-vf") + 1]
        self.assertIn("scale=800:800:force_original_aspect_ratio=decrease", vf)
        self.assertEqual(cmd[cmd.index("-f") + 1], "image2pipe")
        self.assertEqual(cmd[cmd.index("-vcodec") + 1], "png")
        self.assertEqual(cmd[-1], "-")

    def test_hd_frame_on_demand_positions_cache_and_preserve_on_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, library = self._sample_project_and_library(root)
            dlg = ShotReviewDialog(project, library)

            calls: list[tuple[str, int, int]] = []

            def fake_decode(video_path: str, frame_index: int, fps: float, width: int, _cancel: threading.Event):
                calls.append((Path(video_path).name, frame_index, width))
                # Encode distinct colors per frame index
                if frame_index == 4800:
                    return self._make_hd_qimage(250, 20, 20, 800, 450), ""
                if frame_index == 4895:
                    return self._make_hd_qimage(20, 40, 250, 800, 450), ""
                return self._make_hd_qimage(20, 220, 80, 800, 450), ""

            dlg._frame_decoder.set_decode_impl(fake_decode)
            dlg.show()
            self._pump()

            # Selecting 1-152 immediately shows 128x72 thumbnail and triggers ZERO HD decodes
            self.assertTrue(dlg.select_shot("1-152"))
            self._pump()
            self.assertEqual(calls, [])
            self.assertEqual(dlg.preview_canvas.pixmap_size(), (THUMB_WIDTH, THUMB_HEIGHT))
            self.assertIn("缩略图", dlg.preview_status_lbl.text())

            # Click "查看清晰帧" -> decodes mid frame (4847) at 800x450
            dlg.btn_hd_frame.click()
            self.assertTrue(self._wait_until(lambda: dlg.preview_canvas.pixmap_size() == (800, 450)))
            self.assertEqual(calls, [("ep01.mp4", 4847, 800)])
            self.assertIn("清晰帧", dlg.preview_status_lbl.text())
            self.assertIn("F4847", dlg.preview_status_lbl.text())
            self.assertIn("800×450", dlg.preview_status_lbl.text())

            # Editing target/tags while viewing HD frame keeps the 800x450 HD frame displayed
            dlg.btn_target.click()
            dlg.set_current_tags(["夜景"])
            self._pump()
            self.assertEqual(dlg.preview_canvas.pixmap_size(), (800, 450))

            # Switch to first frame (4800) and last frame (4895 = end - 1)
            dlg.btn_frame_first.click()
            self.assertTrue(self._wait_until(lambda: "F4800" in dlg.preview_status_lbl.text()))
            self.assertEqual(calls[-1], ("ep01.mp4", 4800, 800))

            dlg.btn_frame_last.click()
            self.assertTrue(self._wait_until(lambda: "F4895" in dlg.preview_status_lbl.text()))
            self.assertEqual(calls[-1], ("ep01.mp4", 4895, 800))

            # Switching back to mid frame hits LRU cache -> zero extra decode calls
            call_count_before = len(calls)
            dlg.btn_frame_mid.click()
            self._pump()
            self.assertEqual(len(calls), call_count_before)
            self.assertIn("F4847", dlg.preview_status_lbl.text())

            # Switching to another shot immediately resets preview to thumbnail without triggering decode
            self.assertTrue(dlg.select_shot("1-1"))
            self._pump()
            self.assertEqual(len(calls), call_count_before)
            self.assertEqual(dlg.preview_canvas.pixmap_size(), (THUMB_WIDTH, THUMB_HEIGHT))
            self.assertLessEqual(dlg._frame_decoder.cache_size, HD_CACHE_MAX_ITEMS)
            dlg.reject()

    def test_hd_frame_stale_async_discard_and_close_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, library = self._sample_project_and_library(root)
            dlg = ShotReviewDialog(project, library)

            entered = threading.Event()
            release = threading.Event()

            def slow_decode(_video_path: str, frame_index: int, _fps: float, _width: int, _cancel: threading.Event):
                entered.set()
                release.wait(timeout=3.0)
                return self._make_hd_qimage(240, 10, 10, 800, 450), ""

            dlg._frame_decoder.set_decode_impl(slow_decode)
            dlg.show()
            self._pump()

            # Start slow HD decode on 1-1
            self.assertTrue(dlg.select_shot("1-1"))
            dlg.btn_hd_frame.click()
            self.assertTrue(entered.wait(timeout=2.0))
            self.assertIn("正在从源视频解码清晰帧", dlg.preview_status_lbl.text())

            # Rapidly switch to 1-2 BEFORE 1-1 finishes
            self.assertTrue(dlg.select_shot("1-2"))
            self._pump()
            self.assertEqual(dlg.preview_canvas.pixmap_size(), (THUMB_WIDTH, THUMB_HEIGHT))

            # Release 1-1's slow worker so its stale frame arrives late
            release.set()
            self.assertTrue(self._wait_until(lambda: dlg._frame_decoder.cache_size >= 1))
            # Pump extra events to confirm stale signal was completely ignored
            for _ in range(5):
                self._pump()
                time.sleep(0.01)

            # 1-2 MUST still display its 128x72 thumbnail, NOT 1-1's stale 800x450 HD frame
            self.assertEqual(dlg.selected_shot, "1-2")
            self.assertEqual(dlg.preview_canvas.pixmap_size(), (THUMB_WIDTH, THUMB_HEIGHT))
            self.assertNotIn("清晰帧 ·", dlg.preview_status_lbl.text())

            # Now test closing dialog while another async decode is blocked in-flight
            entered2 = threading.Event()
            release2 = threading.Event()

            def blocking_decode(_vp: str, _fi: int, _fps: float, _w: int, cancel_ev: threading.Event):
                entered2.set()
                # Wait for either cancel or release
                cancel_ev.wait(timeout=2.0)
                release2.set()
                return None, ""

            dlg._frame_decoder.set_decode_impl(blocking_decode)
            dlg.btn_hd_frame.click()
            self.assertTrue(entered2.wait(timeout=2.0))
            dlg.reject()
            self.assertTrue(release2.is_set())
            self.assertEqual(dlg.overrides, {})

    def test_hd_frame_missing_media_and_decode_failure_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, library = self._sample_project_and_library(root)
            # Add a corrupt video file & an invalid-range shot
            corrupt_mp4 = root / "bad.mp4"
            corrupt_mp4.write_bytes(b"corrupted-not-an-mp4")
            _create_contact_sheet(root / "bad_1.jpg", {0: (80, 140, 210), 1: (180, 90, 120)})
            project["media"]["videos"].append({"id": "v3", "path": str(corrupt_mp4), "original": str(corrupt_mp4), "fps": 24.0})
            library["3-1"] = {"source": 2, "start": 0, "end": 48, "motion": 1.0}
            library["3-2"] = {"source": 2, "start": 50, "end": 50, "motion": 0.0}  # Invalid empty [50, 50)

            files_before = sorted(p.name for p in root.rglob("*"))
            dlg = ShotReviewDialog(project, library)
            dlg.show()
            self._pump()

            # 1) Missing video file (ep01.mp4 does not exist on disk, only ep01_1.jpg does)
            self.assertTrue(dlg.select_shot("1-1"))
            dlg.btn_hd_frame.click()
            self.assertTrue(self._wait_until(lambda: "未找到源视频文件" in dlg.preview_status_lbl.text()))
            # Thumbnail remains visible & review controls stay usable
            self.assertEqual(dlg.preview_canvas.pixmap_size(), (THUMB_WIDTH, THUMB_HEIGHT))
            self.assertTrue(dlg.btn_target.isEnabled())

            # 2) Corrupt video file -> real local FFmpeg fails cleanly with hidden window & zero temp writes
            self.assertTrue(dlg.select_shot("3-1"))
            dlg.btn_hd_frame.click()
            self.assertTrue(
                self._wait_until(
                    lambda: ("高清取帧提示：" in dlg.preview_status_lbl.text())
                    and ("正在" not in dlg.preview_status_lbl.text()),
                    timeout=6.0,
                )
            )
            self.assertEqual(dlg.preview_canvas.pixmap_size(), (THUMB_WIDTH, THUMB_HEIGHT))

            # 3) Empty frame range [50, 50) -> immediate error status, thumbnail preserved
            self.assertTrue(dlg.select_shot("3-2"))
            self.assertFalse(dlg.request_hd_frame("last"))
            self.assertIn("帧范围无效", dlg.preview_status_lbl.text())
            self.assertEqual(dlg.preview_canvas.pixmap_size(), (THUMB_WIDTH, THUMB_HEIGHT))

            # User can still review using thumbnails and accept overrides cleanly
            dlg.btn_target.click()
            dlg.accept()
            self.assertEqual(dlg.overrides, {"3-2": {"target": True, "tags": [], "skip": False}})
            # Zero files written into media directory
            self.assertEqual(sorted(p.name for p in root.rglob("*")), files_before)

    def test_timeline_filter_usage_counts_and_distinct_from_matched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, library = self._sample_project_and_library(root)
            project["fps"] = {"num": 24, "den": 1}
            project["tracks"] = {
                "video": [
                    {
                        "id": "V1",
                        "clips": [
                            {"id": "c001", "shot": "1-2", "start": 120, "length": 48},
                            {"id": "c002", "shot": "1-3", "start": 240, "length": 48},
                            {"id": "c003", "shot": "1-4", "start": 360, "length": 48},
                        ],
                    },
                    {
                        "id": "V2",
                        "clips": [
                            # Earlier reuse of 1-2 -> total count 2, earliest start F48 (2.00s)
                            {"id": "c004", "shot": "1-2", "start": 48, "length": 24},
                        ],
                    },
                ],
                "audio": [],
            }
            project_snap = deepcopy(project)
            library_snap = deepcopy(library)

            dlg = ShotReviewDialog(project, library)

            # "已上时间线" strictly lists clips referenced by tracks.video[].clips (independent of target match!)
            dlg.set_filter("on_timeline")
            self.assertEqual(dlg.visible_shots(), ["1-2", "1-3", "1-4"])

            # "已匹配" strictly lists character-matched shots (1-1 is matched but unused; 1-2/1-3 are used but unmatched!)
            dlg.set_filter("matched")
            self.assertEqual(dlg.visible_shots(), ["1-1", "1-4"])

            # Combined "已上时间线" + keyword search
            dlg.set_filter("on_timeline")
            dlg.set_search_text("星空")
            self.assertEqual(dlg.visible_shots(), ["1-3"])

            # Clear search, inspect first-use time & count on 1-2 (used twice, earliest F48 = 00:02.00)
            dlg.set_search_text("")
            self.assertTrue(dlg.select_shot("1-2"))
            self.assertIn("已使用 2 次", dlg.timeline_usage_lbl.text())
            self.assertIn("00:02.00", dlg.timeline_usage_lbl.text())
            self.assertIn("F48", dlg.timeline_usage_lbl.text())

            # Unused shot must explicitly display "未使用", and select_shot(..., ensure_visible=True) resets filter
            self.assertTrue(dlg.select_shot("1-1", ensure_visible=True))
            self.assertEqual(dlg.selected_shot, "1-1")
            self.assertEqual(dlg.timeline_usage_lbl.text(), "未使用")

            dlg.reject()
            self.assertEqual(project, project_snap)
            self.assertEqual(library, library_snap)


if __name__ == "__main__":
    unittest.main()
