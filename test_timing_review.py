"""Unit tests for qt_ui.timing_review (Task C · Character Timing Issues Navigator)."""
from __future__ import annotations

import copy
import gc
import json
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtWidgets

import auto_timing as at
from qt_ui.theme import THEME
from qt_ui.timing_review import TimingReviewDialog, collect_timing_issues


def _ensure_app() -> QtWidgets.QApplication:
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication(["test_timing_review"])
    return app


class TestTimingReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_manual_exempts_low_confidence_but_still_checks_legality(self) -> None:
        doc = at.TimedDocument(
            duration_sec=10.0,
            lines=[
                at.TimedLine(
                    index=0,
                    raw="あいうえお",
                    tokens=[
                        at.TimedToken("あ", 1.0, 1.5, confidence=0.20, manual=True),   # OK: manual exempts low conf
                        at.TimedToken("い", 1.5, 2.0, confidence=0.20, manual=False),  # review: low_confidence
                        at.TimedToken("う", 2.0, 1.8, confidence=0.95, manual=True),   # error: end_before_start even if manual
                        at.TimedToken("え", 2.5, 2.5, confidence=0.95, manual=True),   # error: zero_duration even if manual
                        at.TimedToken("お", 2.2, 2.8, confidence=0.95, manual=True),   # error: order_reversed even if manual
                    ],
                )
            ],
        )
        orig = copy.deepcopy(doc)
        issues = collect_timing_issues(doc, threshold=0.55)
        self.assertEqual(doc, orig)

        codes_by_tok = {(i["token"], i["code"]): i for i in issues}
        self.assertNotIn((0, "low_confidence"), codes_by_tok)
        self.assertIn((1, "low_confidence"), codes_by_tok)
        self.assertEqual(codes_by_tok[(1, "low_confidence")]["severity"], "review")
        self.assertIn((2, "end_before_start"), codes_by_tok)
        self.assertEqual(codes_by_tok[(2, "end_before_start")]["severity"], "error")
        self.assertIn((3, "zero_duration"), codes_by_tok)
        self.assertEqual(codes_by_tok[(3, "zero_duration")]["severity"], "error")
        self.assertIn((4, "order_reversed"), codes_by_tok)
        self.assertEqual(codes_by_tok[(4, "order_reversed")]["severity"], "error")

    def test_long_notes_whitespace_punctuation_and_countdown_placeholders(self) -> None:
        doc = at.TimedDocument(
            duration_sec=20.0,
            lines=[
                # Countdown placeholder line with zero durations & low confidence -> NOT flagged as singing error
                at.TimedLine(
                    index=0,
                    raw="3 2 1",
                    tokens=[
                        at.TimedToken("3", 0.5, 0.5, confidence=0.1),
                        at.TimedToken(" ", 0.5, 0.5, confidence=0.1),
                        at.TimedToken("2", 1.0, 1.0, confidence=0.1),
                        at.TimedToken(" ", 1.0, 1.0, confidence=0.1),
                        at.TimedToken("1", 1.5, 1.5, confidence=0.1),
                    ],
                ),
                # Normal singing line with long note ('ー' and sustained vowel), whitespace, and punctuation
                at.TimedLine(
                    index=1,
                    raw="あー、夢 !",
                    tokens=[
                        at.TimedToken("あ", 2.0, 5.2, confidence=0.92),   # 3.2s long note -> valid
                        at.TimedToken("ー", 5.2, 8.8, confidence=0.88),   # 3.6s prolonged mark -> valid
                        at.TimedToken("、", 8.8, 8.8, confidence=0.10),   # pure punct zero-dur + low conf -> ignored
                        at.TimedToken("夢", 8.8, 9.6, confidence=0.90),
                        at.TimedToken(" ", 9.6, 9.6, confidence=0.05),    # whitespace -> ignored
                        at.TimedToken("!", 9.6, 9.6, confidence=0.05),    # pure punct -> ignored
                    ],
                ),
                # Prolonged mark 'ー' with zero duration IS still a singing char (not punctuation!)
                at.TimedLine(
                    index=2,
                    raw="ー",
                    tokens=[
                        at.TimedToken("ー", 10.0, 10.0, confidence=0.90),
                    ],
                ),
            ],
        )
        issues = collect_timing_issues(doc, threshold=0.55)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["line"], 2)
        self.assertEqual(issues[0]["token"], 0)
        self.assertEqual(issues[0]["code"], "zero_duration")

    def test_partial_missing_empty_lines_and_duet_cross_line_overlap(self) -> None:
        doc = at.TimedDocument(
            duration_sec=0.0,  # unknown song duration -> MUST NOT report out_of_range
            lines=[
                # Empty line (no tokens) -> skipped
                at.TimedLine(index=0, raw="", tokens=[]),
                # Pure whitespace untimed line -> skipped
                at.TimedLine(index=1, raw="   ", tokens=[at.TimedToken(" "), at.TimedToken("　")]),
                # Whole line untimed -> line-level token=None, seconds=None
                at.TimedLine(index=2, raw="未打軸", tokens=[at.TimedToken("未"), at.TimedToken("打"), at.TimedToken("軸")]),
                # Partial missing timing: missing both, missing start, missing end
                at.TimedLine(
                    index=3,
                    raw="部分欠",
                    tokens=[
                        at.TimedToken("部", 10.0, 11.0, confidence=0.9),
                        at.TimedToken("分", None, None, confidence=0.0),
                        at.TimedToken("欠", None, 13.0, confidence=0.9),
                        at.TimedToken("落", 13.0, None, confidence=0.9),
                    ],
                ),
                # Chorus / duet cross-line overlap with line 3 (ends at 13.0, line 4 starts at 10.5)
                at.TimedLine(
                    index=4,
                    raw="合唱パート",
                    tokens=[
                        at.TimedToken("合", 10.5, 11.5, confidence=0.9),
                        at.TimedToken("唱", 11.5, 999.0, confidence=0.9),  # huge time but duration_sec=0 -> no out_of_range
                    ],
                ),
            ],
        )
        issues = collect_timing_issues(doc, threshold=0.55)
        # No out_of_range because duration_sec == 0.0 (unknown)
        self.assertFalse(any(i["code"] == "out_of_range" for i in issues))
        # Empty lines (0 and 1) produce zero issues
        self.assertFalse(any(i["line"] in (0, 1) for i in issues))

        # Line 2: single line-level missing_time with token=None and seconds=None
        l2 = [i for i in issues if i["line"] == 2]
        self.assertEqual(len(l2), 1)
        self.assertIsNone(l2[0]["token"])
        self.assertIsNone(l2[0]["seconds"])
        self.assertEqual(l2[0]["code"], "missing_time")
        self.assertEqual(l2[0]["severity"], "error")

        # Line 3: partial missing tokens 1, 2, 3
        l3 = {i["token"]: i for i in issues if i["line"] == 3}
        self.assertEqual(set(l3.keys()), {1, 2, 3})
        self.assertIsNone(l3[1]["seconds"])
        self.assertIsNone(l3[2]["seconds"])
        self.assertEqual(l3[3]["seconds"], 13.0)

        # Line 4: cross-line overlap -> review advisory only, token=None
        l4 = [i for i in issues if i["line"] == 4]
        self.assertEqual(len(l4), 1)
        self.assertIsNone(l4[0]["token"])
        self.assertEqual(l4[0]["code"], "cross_line_overlap")
        self.assertEqual(l4[0]["severity"], "review")
        self.assertIn("合唱", l4[0]["message"])

    def test_boundary_times_and_list_index_consistency(self) -> None:
        # TimedLine.index deliberately does NOT match list position (100, 200, 300)
        doc = at.TimedDocument(
            duration_sec=5.0,
            lines=[
                # Exact boundaries: start=0.0, exact adjacency prev.end==curr.start, confidence==threshold, end==duration_sec
                at.TimedLine(
                    index=100,
                    raw="境界",
                    tokens=[
                        at.TimedToken("境", 0.0, 2.5, confidence=0.55),
                        at.TimedToken("界", 2.5, 5.0, confidence=0.55),
                    ],
                ),
                # Exact cross-line adjacency (starts at 5.0 == prev end 5.0) + exceeds duration (5.001)
                at.TimedLine(
                    index=200,
                    raw="超過",
                    tokens=[
                        at.TimedToken("超", 5.0, 5.05, confidence=0.9),
                    ],
                ),
                # Intra-line overlap at list index 2 (TimedLine.index=300)
                at.TimedLine(
                    index=300,
                    raw="重畳",
                    tokens=[
                        at.TimedToken("重", 1.0, 2.0, confidence=0.9),
                        at.TimedToken("畳", 1.8, 2.4, confidence=0.9),
                    ],
                ),
            ],
        )
        issues = collect_timing_issues(doc, threshold=0.55)
        # Line 0 has ZERO issues (all boundaries valid)
        self.assertFalse(any(i["line"] == 0 for i in issues))
        # Ensure indices are strictly list indices (1 and 2), NEVER TimedLine.index (200 or 300)
        self.assertTrue(all(0 <= i["line"] < len(doc.lines) for i in issues))
        self.assertTrue(any(i["line"] == 1 and i["token"] == 0 and i["code"] == "out_of_range" for i in issues))
        ov = next(i for i in issues if i["code"] == "overlap")
        self.assertEqual((ov["line"], ov["token"], ov["severity"], ov["seconds"]), (2, 1, "warn", 1.8))

        # JSON serializable exact keys
        encoded = json.dumps(issues, ensure_ascii=False)
        for item in json.loads(encoded):
            self.assertEqual(set(item.keys()), {"line", "token", "code", "severity", "seconds", "message"})

    def test_dialog_filters_navigation_location_and_cancel(self) -> None:
        doc = at.TimedDocument(
            duration_sec=10.0,
            lines=[
                at.TimedLine(
                    index=10,
                    raw="空の星",
                    tokens=[
                        at.TimedToken("空", 1.0, 1.5, confidence=0.40),  # review (0, 0)
                        at.TimedToken("の", 1.4, 2.0, confidence=0.90),  # warn overlap (0, 1)
                        at.TimedToken("星", 2.0, 1.9, confidence=0.90),  # error end_before_start (0, 2)
                    ],
                ),
                at.TimedLine(
                    index=20,
                    raw="無軸行",
                    tokens=[at.TimedToken("無"), at.TimedToken("軸"), at.TimedToken("行")],  # error (1, None)
                ),
            ],
        )
        orig = copy.deepcopy(doc)

        dlg = TimingReviewDialog(doc, threshold=0.55)
        try:
            self.assertEqual(len(dlg.visible_issues()), 4)

            # Filter by severity
            dlg.set_severity_filter("warn")
            self.assertEqual(len(dlg.visible_issues()), 1)
            self.assertEqual(dlg.visible_issues()[0]["code"], "overlap")

            # Filter by line
            dlg.reset_filters()
            dlg.set_line_filter(1)
            self.assertEqual(len(dlg.visible_issues()), 1)
            self.assertIsNone(dlg.visible_issues()[0]["token"])

            # Filter by time range
            dlg.reset_filters()
            dlg.set_time_range(1.3, 1.6)
            self.assertEqual(len(dlg.visible_issues()), 1)
            self.assertEqual(dlg.visible_issues()[0]["seconds"], 1.4)

            # Next / Previous navigation & accept -> location
            dlg.reset_filters()
            self.assertTrue(dlg.select_row(0))
            self.assertTrue(dlg.select_next())
            self.assertEqual(dlg.issue_list.currentIndex().row(), 1)
            self.assertTrue(dlg.select_previous())
            self.assertEqual(dlg.issue_list.currentIndex().row(), 0)

            # Select line-level issue (row 3) and accept
            self.assertTrue(dlg.select_row(3))
            dlg.accept()
            self.assertEqual(dlg.location, (1, None))
        finally:
            dlg.close()
            dlg.deleteLater()

        # Cancel returns None; empty doc accept returns None; document remains strictly read-only
        dlg_cancel = TimingReviewDialog(doc, threshold=0.55)
        try:
            dlg_cancel.reject()
            self.assertIsNone(dlg_cancel.location)
        finally:
            dlg_cancel.close()
            dlg_cancel.deleteLater()

        dlg_clean = TimingReviewDialog(at.TimedDocument(), threshold=0.55)
        try:
            dlg_clean.accept()
            self.assertIsNone(dlg_clean.location)
        finally:
            dlg_clean.close()
            dlg_clean.deleteLater()

        self.assertEqual(doc, orig)

    def test_large_list_1700_and_theme_lifecycle_safety(self) -> None:
        lines = [
            at.TimedLine(
                index=i,
                raw="あ",
                tokens=[at.TimedToken("あ", i * 0.5, i * 0.5 + 0.3, confidence=0.30, manual=False)],
            )
            for i in range(1700)
        ]
        doc = at.TimedDocument(lines=lines, duration_sec=1000.0)
        dlg = TimingReviewDialog(doc, threshold=0.55)
        dlg.show()
        self.app.processEvents()
        self.assertEqual(dlg._model.rowCount(), 1700)
        THEME.set_dark(True)
        self.app.processEvents()
        THEME.set_dark(False)
        self.app.processEvents()
        dlg.close()
        dlg.deleteLater()
        self.app.processEvents()
        gc.collect()
        THEME.set_dark(True)
        THEME.set_dark(False)

    def test_phrase_timed_credit_line_emits_single_review_not_char_errors(self) -> None:
        doc = at.parse_lrc_document(
            "[00:00:10]夢見鳥の恋[00:03:15]\n"
            "[00:05:00]逆転[00:04:00]\n"
            "[00:10:00]た([00:10:50]見[00:11:00]て)[00:11:50]\n"
        )
        issues = collect_timing_issues(doc, threshold=0.55)
        l0 = [i for i in issues if i["line"] == 0]
        self.assertEqual(len(l0), 1)
        self.assertEqual(l0[0]["code"], "phrase_timed")
        self.assertEqual(l0[0]["severity"], "review")
        self.assertEqual(l0[0]["token"], 0)
        self.assertAlmostEqual(l0[0]["seconds"], 0.1, places=3)

        # Illegal reversed phrase span still caught as error
        l1_codes = {i["code"] for i in issues if i["line"] == 1}
        self.assertIn("end_before_start", l1_codes)

        # Single singing char with attached bracket punctuation ('た(', 'て)') has zero issues
        self.assertEqual([i for i in issues if i["line"] == 2], [])


if __name__ == "__main__":
    unittest.main()
