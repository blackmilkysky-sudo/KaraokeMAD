"""Unit tests for qt_ui.cue_review (Task A · Lyric Cue & Shot Comparison Dialog)."""
from __future__ import annotations

import copy
import gc
import json
import os
from pathlib import Path
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtGui, QtWidgets

from qt_ui.cue_review import CueReviewDialog, DEFAULT_FPS
from qt_ui.theme import THEME


def _ensure_app() -> QtWidgets.QApplication:
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication(["test_cue_review"])
    return app


def _make_storyboard(sheet_path: Path, tiles: int = 8) -> None:
    img = QtGui.QImage(1280, 704, QtGui.QImage.Format.Format_RGB32)
    img.fill(QtGui.QColor("#DDEEFF"))
    p = QtGui.QPainter(img)
    for i in range(tiles):
        x = (i % 10) * 128
        y = (i // 10) * 88
        p.fillRect(x, y, 128, 72, QtGui.QColor(30 + i * 25, 110, 220))
    p.end()
    assert img.save(str(sheet_path), "JPG")


def _sample_bundle(video_dir: Path) -> tuple[dict, dict, dict]:
    v1 = video_dir / "ep01.mp4"
    v2 = video_dir / "ep02_intro.mp4"
    v3 = video_dir / "ep03_outro.mp4"
    v4 = video_dir / "ep04_at.mp4"
    for p in (v1, v2, v3, v4):
        p.write_bytes(b"")
    _make_storyboard(video_dir / "ep01_1.jpg", tiles=12)

    project = {
        "schema": "utatsumugi.timeline.v1",
        "fps": {"num": 24000, "den": 1001},
        "media": {
            "videos": [
                {"id": "v1", "path": str(v1), "original": str(v1), "fps": DEFAULT_FPS},
                {"id": "v2", "path": str(v2), "original": str(v2), "fps": DEFAULT_FPS},
                {"id": "v3", "path": str(v3), "original": str(v3), "fps": DEFAULT_FPS},
                {"id": "v4", "path": str(v4), "original": str(v4), "fps": DEFAULT_FPS},
            ]
        },
        "tracks": {
            "video": [
                {
                    "id": "V1",
                    "name": "主视频轨",
                    "locked": False,
                    "muted": False,
                    "clips": [
                        {"id": "c001", "shot": "2-1", "source": 1, "start": 0, "length": 48, "frame": 0, "speed": 1.0, "locked": False},
                        {"id": "c002", "shot": "1-1", "source": 0, "start": 48, "length": 48, "frame": 100, "speed": 1.0, "locked": False, "lyric": "木陰で微睡む"},
                        {"id": "c003", "shot": "1-2", "source": 0, "start": 96, "length": 60, "frame": 200, "speed": 1.0, "locked": False, "lyric": "蝶が舞う"},
                        {"id": "c004", "shot": "1-11", "source": 0, "start": 156, "length": 48, "frame": 1100, "speed": 1.0, "locked": False},
                        {"id": "c005", "shot": "1-3", "source": 0, "start": 204, "length": 48, "frame": 300, "speed": 1.0, "locked": True},
                        {"id": "c006", "shot": "1-4", "source": 0, "start": 252, "length": 48, "frame": 400, "speed": 1.25, "locked": False},
                        {"id": "c007", "shot": "3-1", "source": 2, "start": 300, "length": 48, "frame": 0, "speed": 1.0, "locked": False},
                    ],
                },
                {
                    "id": "V2",
                    "name": "锁定轨",
                    "locked": True,
                    "muted": False,
                    "clips": [
                        {"id": "c008", "shot": "1-5", "source": 0, "start": 0, "length": 48, "frame": 500, "speed": 1.0, "locked": False},
                    ],
                },
            ]
        },
        "metadata": {
            "assets": [
                {"path": str(v1), "role": "auto", "kind": "video"},
                {"path": str(v2), "role": "intro", "kind": "video"},
                {"path": str(v3), "role": "outro", "kind": "video"},
                {"path": str(v4), "role": "at", "kind": "video", "time": "00:10.0"},
            ],
            "vision": {"character": "空门苍", "threshold": 0.88},
        },
    }

    library = {
        "1-1": {"source": 0, "start": 100, "end": 180, "vision": {"tags": ["树荫"], "target": False, "similarity": 0.70, "hash": "0000000000000001"}},
        "1-2": {"source": 0, "start": 200, "end": 280, "vision": {"tags": ["人物"], "target": False, "similarity": 0.74, "hash": "00000000000000ff"}},
        "1-3": {"source": 0, "start": 300, "end": 390, "vision": {"tags": ["星空"], "target": True, "similarity": 0.90}},
        "1-4": {"source": 0, "start": 400, "end": 490, "vision": {"tags": ["背影"], "target": False, "similarity": 0.65}},
        "1-5": {"source": 0, "start": 500, "end": 590, "vision": {"tags": ["蝴蝶"], "target": False, "similarity": 0.72, "hash": "1111111111111111"}},
        # Same-tag ("蝴蝶") candidates for c003 (length=60):
        # 1-6: character marked (manual) + unused -> MUST rank #1
        "1-6": {"source": 0, "start": 600, "end": 700, "vision": {"tags": ["蝴蝶"], "target": True, "manual": True, "similarity": 0.93, "hash": "2222222222222222"}},
        # 1-7: character marked (auto) + unused -> MUST rank #2
        "1-7": {"source": 0, "start": 700, "end": 800, "vision": {"tags": ["蝴蝶"], "target": True, "similarity": 0.89, "hash": "3333333333333333"}},
        # 1-8: non-character + unused -> MUST rank #3
        "1-8": {"source": 0, "start": 800, "end": 900, "vision": {"tags": ["蝴蝶"], "target": False, "similarity": 0.60, "hash": "4444444444444444"}},
        # 1-9: too short (only 30 frames < 60) -> MUST be skipped
        "1-9": {"source": 0, "start": 900, "end": 930, "vision": {"tags": ["蝴蝶"], "target": True, "similarity": 0.96, "hash": "5555555555555555"}},
        # 1-10: vision.skip=True -> MUST be skipped
        "1-10": {"source": 0, "start": 950, "end": 1050, "vision": {"tags": ["蝴蝶"], "target": True, "skip": True, "similarity": 0.97, "hash": "6666666666666666"}},
        # 1-11: used on adjacent c004 (nearby repeat!) even with target=True -> MUST rank after non-nearby
        "1-11": {"source": 0, "start": 1100, "end": 1200, "vision": {"tags": ["蝴蝶"], "target": True, "similarity": 0.95, "hash": "7777777777777777"}},
        # 1-12: visually similar hash to c004 (1-11, 1 bit difference) -> nearby similar -> ranked after non-nearby
        "1-12": {"source": 0, "start": 1200, "end": 1300, "vision": {"tags": ["蝴蝶"], "target": True, "similarity": 0.94, "hash": "7777777777777776"}},
        # Same-tag ("树荫", "睡眠") for c002
        "1-13": {"source": 0, "start": 1300, "end": 1400, "vision": {"tags": ["树荫"], "target": True, "similarity": 0.91}},
        "1-14": {"source": 0, "start": 1400, "end": 1500, "vision": {"tags": ["睡眠"], "target": True, "similarity": 0.92}},
        # Dedicated asset roles -> conflict for c003 (source 0, auto)
        "2-1": {"source": 1, "start": 0, "end": 120, "vision": {"tags": ["蝴蝶"], "target": True, "similarity": 0.98}},
        "3-1": {"source": 2, "start": 0, "end": 120, "vision": {"tags": ["蝴蝶"], "target": True, "similarity": 0.98}},
        "4-1": {"source": 3, "start": 0, "end": 120, "vision": {"tags": ["蝴蝶"], "target": True, "similarity": 0.98}},
    }

    report = {
        "lyric_cues": [
            # Unsorted order on purpose to test chronological sorting
            {"tag": "蝴蝶", "seconds": 4.4, "frame": 105, "word": "蝶", "precision": "word", "clip": "c003", "shot": "1-2", "matched": False},
            {"tag": "树荫", "seconds": 2.1, "frame": 50, "word": "木陰", "precision": "word", "clip": "c002", "shot": "1-1", "matched": True},
            {"tag": "睡眠", "seconds": 2.8, "frame": 67, "word": "微睡む", "precision": "line", "clip": "c002", "shot": "1-1", "matched": False},
            {"tag": "星空", "seconds": 6.6, "frame": 158, "word": "星", "precision": "word", "clip": "c005", "shot": "1-3", "matched": True},
            {"tag": "背影", "seconds": 10.6, "frame": 254, "word": "", "precision": "manual", "clip": "c006", "shot": "1-4", "matched": False},
            {"tag": "蝴蝶", "seconds": 0.4, "frame": 10, "word": "夢見鳥", "precision": "line", "clip": "c008", "shot": "1-5", "matched": True},
        ]
    }
    return project, library, report


class TestCueReviewDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_chronological_order_filters_search_and_veto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, library, report = _sample_bundle(Path(tmp))
            dlg = CueReviewDialog(project, library, report)
            try:
                events = dlg.visible_events()
                self.assertEqual([e["seconds"] for e in events], sorted(e["seconds"] for e in events))
                self.assertEqual(len(events), 6)
                self.assertEqual({e["precision"] for e in events}, {"word", "line", "manual"})

                # Select matched event c002 (树荫) and verify explicit "标签命中" label + veto
                self.assertTrue(dlg.select_event(1))
                self.assertIn("标签命中", dlg.detail_status_badge.text())
                self.assertIn("标签命中", dlg.detail_basis_lbl.text())
                self.assertTrue(dlg.veto_current(True))
                self.assertIn("已否决", dlg.detail_status_badge.text())

                # Unmatched filter must include originally unmatched (3) + vetoed (1) = 4
                dlg.set_only_unmatched(True)
                self.assertEqual(len(dlg.visible_events()), 4)

                # Filter by tag and keyword search (Japanese + Chinese)
                dlg.reset_filters()
                dlg.set_tag_filter("蝴蝶")
                self.assertEqual(len(dlg.visible_events()), 2)
                dlg.set_search_text("夢見鳥")
                self.assertEqual(len(dlg.visible_events()), 1)
                self.assertEqual(dlg.visible_events()[0]["clip"], "c008")
            finally:
                dlg.close()
                dlg.deleteLater()

    def test_candidate_ranking_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, library, report = _sample_bundle(Path(tmp))
            dlg = CueReviewDialog(project, library, report)
            try:
                # Row 3 in sorted order is c003 (seconds=4.4, tag="蝴蝶", length=60)
                self.assertTrue(dlg.select_event(3))
                self.assertEqual(dlg._current_event.clip_id, "c003")
                cands = dlg.visible_candidates()

                # Skipped: 1-9 (short), 1-10 (vision.skip), 2-1 (intro), 3-1 (outro), 4-1 (at)
                for excluded_id in ("1-9", "1-10", "2-1", "3-1", "4-1"):
                    self.assertNotIn(excluded_id, cands)

                # Included: 1-6, 1-7, 1-8, 1-11 (nearby exact), 1-12 (nearby similar), 1-5 (used on V2 at frame 0 -> nearby time)
                self.assertIn("1-6", cands)
                self.assertIn("1-7", cands)
                self.assertIn("1-8", cands)
                self.assertIn("1-11", cands)
                self.assertIn("1-12", cands)

                # Ranking: manual target (1-6) -> auto target (1-7) -> non-target (1-8) -> nearby similar (1-12) -> nearby exact (1-11)
                self.assertEqual(cands[:3], ["1-6", "1-7", "1-8"])
                self.assertLess(cands.index("1-8"), cands.index("1-12"))
                self.assertLess(cands.index("1-12"), cands.index("1-11"))

                # Thumbnail cache hit via shot_review.resolve_thumbnail_spec & fallback when missing
                pm = dlg._thumbs.get_pixmap(project["media"]["videos"][0]["path"], "1-6")
                self.assertIsNotNone(pm)
                self.assertFalse(pm.isNull())
                pm_missing = dlg._thumbs.get_pixmap(str(Path(tmp) / "no_sheet.mp4"), "1-6")
                self.assertIsNone(pm_missing)
            finally:
                dlg.close()
                dlg.deleteLater()

    def test_multi_event_same_clip_single_replacement_and_revert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, library, report = _sample_bundle(Path(tmp))
            orig_project = copy.deepcopy(project)
            orig_library = copy.deepcopy(library)
            orig_report = copy.deepcopy(report)

            dlg = CueReviewDialog(project, library, report)
            try:
                # Rows 1 and 2 both belong to clip c002
                self.assertTrue(dlg.select_event(1))
                self.assertEqual(dlg._current_event.clip_id, "c002")
                self.assertFalse(dlg.notice_lbl.isHidden())
                self.assertIn("共享 2 个歌词事件", dlg.notice_lbl.text())

                # Stage replacement from event 1 -> 1-13
                self.assertTrue(dlg.stage_replacement("c002", "1-13"))
                self.assertEqual(dlg.collect_replacements(), {"c002": "1-13"})

                # Switch to event 2 (also c002) and replace with 1-14 -> overwrites single clip entry
                self.assertTrue(dlg.select_event(2))
                self.assertEqual(dlg._current_event.clip_id, "c002")
                self.assertTrue(dlg.stage_replacement("c002", "1-14"))
                self.assertEqual(dlg.collect_replacements(), {"c002": "1-14"})

                # Undo returns to 1-13; revert clears c002
                self.assertTrue(dlg.undo_replacement())
                self.assertEqual(dlg.collect_replacements(), {"c002": "1-13"})
                self.assertTrue(dlg.revert_current_clip())
                self.assertEqual(dlg.collect_replacements(), {})

                # Stage again and accept
                self.assertTrue(dlg.stage_replacement("c002", "1-14"))
                dlg.accept()
                self.assertEqual(dlg.replacements, {"c002": "1-14"})
                self.assertEqual(dlg.selected_frame, 67)
                self.assertIsInstance(dlg.selected_frame, int)
                # Ensure JSON serializable
                encoded = json.dumps({"replacements": dlg.replacements, "selected_frame": dlg.selected_frame})
                self.assertEqual(json.loads(encoded)["replacements"], {"c002": "1-14"})
            finally:
                dlg.close()
                dlg.deleteLater()

            # Strict read-only inputs check
            self.assertEqual(project, orig_project)
            self.assertEqual(library, orig_library)
            self.assertEqual(report, orig_report)

    def test_locked_clip_locked_track_and_speed_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, library, report = _sample_bundle(Path(tmp))
            # Add valid same-tag candidates so buttons would otherwise be enabled
            library["1-20"] = {"source": 0, "start": 0, "end": 120, "vision": {"tags": ["星空", "背影", "蝴蝶"], "target": True}}
            dlg = CueReviewDialog(project, library, report)
            try:
                # Locked track V2 -> c008 (row 0)
                self.assertTrue(dlg.select_event(0))
                self.assertEqual(dlg._current_event.clip_id, "c008")
                self.assertFalse(dlg.btn_stage_cand.isEnabled())
                self.assertFalse(dlg.stage_replacement("c008", "1-20"))
                self.assertIn("轨道 V2 已锁定", dlg.notice_lbl.text())

                # Locked clip -> c005 (row 4)
                self.assertTrue(dlg.select_event(4))
                self.assertEqual(dlg._current_event.clip_id, "c005")
                self.assertFalse(dlg.btn_stage_cand.isEnabled())
                self.assertFalse(dlg.stage_replacement("c005", "1-20"))
                self.assertIn("片段已锁定", dlg.notice_lbl.text())

                # Non-default speed (1.25x) -> c006 (row 5)
                self.assertTrue(dlg.select_event(5))
                self.assertEqual(dlg._current_event.clip_id, "c006")
                self.assertFalse(dlg.btn_stage_cand.isEnabled())
                self.assertFalse(dlg.stage_replacement("c006", "1-20"))
                self.assertIn("非默认速度", dlg.notice_lbl.text())

                # Jump-only still works on read-only clip
                self.assertTrue(dlg.btn_jump_only.isEnabled())
                dlg.jump_to_current()
                self.assertEqual(dlg.result(), int(QtWidgets.QDialog.DialogCode.Accepted))
                self.assertEqual(dlg.replacements, {})
                self.assertEqual(dlg.selected_frame, 254)
            finally:
                dlg.close()
                dlg.deleteLater()

    def test_jump_only_discards_staged_replacements_and_cancel_clears_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project, library, report = _sample_bundle(Path(tmp))
            dlg = CueReviewDialog(project, library, report)
            try:
                self.assertTrue(dlg.select_event(3))
                self.assertTrue(dlg.stage_replacement("c003", "1-6"))
                dlg.jump_to_current()
                self.assertEqual(dlg.replacements, {})
                self.assertEqual(dlg.selected_frame, 105)
            finally:
                dlg.close()
                dlg.deleteLater()

            dlg2 = CueReviewDialog(project, library, report)
            try:
                self.assertTrue(dlg2.select_event(3))
                self.assertTrue(dlg2.stage_replacement("c003", "1-6"))
                dlg2.reject()
                self.assertEqual(dlg2.replacements, {})
                self.assertIsNone(dlg2.selected_frame)
            finally:
                dlg2.close()
                dlg2.deleteLater()

    def test_empty_library_missing_tag_and_legacy_without_lyric_cues(self) -> None:
        # Legacy report without lyric_cues
        dlg_empty = CueReviewDialog({}, {}, {})
        try:
            self.assertEqual(dlg_empty.visible_events(), [])
            self.assertEqual(dlg_empty.visible_candidates(), [])
            dlg_empty.accept()
            self.assertEqual(dlg_empty.replacements, {})
            self.assertIsNone(dlg_empty.selected_frame)
        finally:
            dlg_empty.close()
            dlg_empty.deleteLater()

        # Empty library & cue with empty tag
        proj = {
            "fps": {"num": 24, "den": 1},
            "media": {"videos": []},
            "tracks": {"video": [{"id": "V1", "locked": False, "clips": [{"id": "c001", "shot": "1-1", "source": 0, "start": 0, "length": 48, "speed": 1.0}]}]},
        }
        rep = {
            "lyric_cues": [
                {"tag": "", "seconds": 1.0, "frame": 24, "word": "空", "precision": "word", "clip": "c001", "shot": "1-1", "matched": False},
                {"tag": "蝴蝶", "seconds": 1.5, "frame": 36, "word": "蝶", "precision": "word", "clip": "c001", "shot": "1-1", "matched": False},
            ]
        }
        dlg = CueReviewDialog(proj, {}, rep)
        try:
            self.assertEqual(len(dlg.visible_events()), 2)
            self.assertTrue(dlg.select_event(0))
            self.assertEqual(dlg.visible_candidates(), [])
            self.assertTrue(dlg.select_event(1))
            self.assertEqual(dlg.visible_candidates(), [])
            self.assertIn("镜头库为空", dlg.cand_empty_title.text())
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_large_list_1700_and_theme_lifecycle_safety(self) -> None:
        clips = [
            {"id": f"c{i:04d}", "shot": f"1-{i + 1}", "source": 0, "start": i * 24, "length": 24, "speed": 1.0}
            for i in range(1700)
        ]
        library = {
            f"1-{i + 1}": {
                "source": 0,
                "start": i * 30,
                "end": i * 30 + 30,
                "vision": {"tags": ["蝴蝶"] if i % 2 == 0 else ["星空"], "target": (i % 5 == 0), "similarity": 0.85},
            }
            for i in range(1700)
        }
        cues = [
            {
                "tag": "蝴蝶" if i % 2 == 0 else "星空",
                "seconds": i * 1.0,
                "frame": i * 24,
                "word": "蝶" if i % 2 == 0 else "星",
                "precision": "word",
                "clip": f"c{i:04d}",
                "shot": f"1-{i + 1}",
                "matched": True,
            }
            for i in range(1700)
        ]
        proj = {"fps": {"num": 24, "den": 1}, "media": {"videos": [{"id": "v1", "path": "", "fps": 24.0}]}, "tracks": {"video": [{"id": "V1", "locked": False, "clips": clips}]}}
        dlg = CueReviewDialog(proj, library, {"lyric_cues": cues})
        dlg.show()
        self.app.processEvents()
        self.assertEqual(dlg._cue_model.rowCount(), 1700)
        THEME.set_dark(True)
        self.app.processEvents()
        THEME.set_dark(False)
        self.app.processEvents()
        dlg.close()
        dlg.deleteLater()
        self.app.processEvents()
        gc.collect()
        # Theme toggle after dialog destruction must never raise RuntimeError
        THEME.set_dark(True)
        THEME.set_dark(False)

    def test_readonly_sample_project_smoke(self) -> None:
        sample_dir = Path("mad/check/20261214_103134_200339")
        p_file = sample_dir / "mad_project.json"
        l_file = sample_dir / "library.json"
        q_file = sample_dir / "quality.json"
        if not (p_file.is_file() and l_file.is_file() and q_file.is_file()):
            self.skipTest("Sample check directory not present")
        proj = json.loads(p_file.read_text(encoding="utf-8-sig"))
        lib = json.loads(l_file.read_text(encoding="utf-8-sig"))["shots"]
        rep = json.loads(q_file.read_text(encoding="utf-8-sig"))
        dlg = CueReviewDialog(proj, lib, rep)
        try:
            self.assertEqual(len(dlg.visible_events()), len(rep["lyric_cues"]))
            self.assertTrue(dlg.select_event(3))  # 45.43s 蝶 -> 蝴蝶, c020
            self.assertEqual(dlg._current_event.clip_id, "c020")
            self.assertGreater(len(dlg.visible_candidates()), 0)
            dlg.reject()
            self.assertEqual(dlg.replacements, {})
            self.assertIsNone(dlg.selected_frame)
        finally:
            dlg.close()
            dlg.deleteLater()


if __name__ == "__main__":
    unittest.main()
