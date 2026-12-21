"""Unit tests for qt_ui.singer_roles (Task B · Multi-Singer & Harmony Color Editor)."""
from __future__ import annotations

import copy
import gc
import json
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtWidgets

import karaoke
from qt_ui.singer_roles import (
    SingerRolesDialog,
    format_centiseconds,
    has_bracket_harmony_hint,
    is_valid_hex_color,
    normalize_hex_color,
)
from qt_ui.theme import THEME


def _ensure_app() -> QtWidgets.QApplication:
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication(["test_singer_roles"])
    return app


class TestSingerRolesDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_duplicate_text_non_contiguous_line_numbers_and_skip_empty(self) -> None:
        lines = [
            karaoke.Line(3, ((100, 350, "夢見鳥の恋"),)),
            karaoke.Line(7, ((400, 500, "   "),)),  # empty/whitespace line -> skipped
            karaoke.Line(12, ((600, 950, "夢見鳥の恋"),)),  # duplicate text, different number!
            karaoke.Line(45, ((1234, 1580, "きらめく Sora (Yeah!)"),)),
        ]
        dlg = SingerRolesDialog(lines)
        try:
            self.assertEqual(dlg.visible_line_numbers(), [3, 12, 45])
            # Assign only line 12 -> must NOT affect line 3 even though text is identical
            self.assertEqual(dlg.assign_lines([12], "second"), 1)
            dlg.accept()
            self.assertIsNotNone(dlg.settings)
            self.assertEqual(dlg.settings["version"], 1)
            self.assertEqual(dlg.settings["assignments"], {"3": "lead", "12": "second", "45": "lead"})
            self.assertNotIn("7", dlg.settings["assignments"])

            # Bracket harmony is hint-only: line 45 remains "lead" and text is untouched
            self.assertTrue(has_bracket_harmony_hint("きらめく Sora (Yeah!)"))
            self.assertEqual(lines[3].text, "きらめく Sora (Yeah!)")
            self.assertEqual(dlg.select_harmony_hint_lines(), 1)
            self.assertEqual(dlg.assignments()["45"], "lead")
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_centisecond_time_formatting_and_japanese_kana_romaji_verbatim(self) -> None:
        self.assertEqual(format_centiseconds(0), "00:00.00")
        self.assertEqual(format_centiseconds(1234), "00:12.34")
        self.assertEqual(format_centiseconds(7505), "01:15.05")

        lrc = (
            "[ti:Test]\n"
            "\n"
            "[00:01.25]青空[00:02.00]（あおぞら） / Aozora[00:04.50]\n"
            "[01:15.05]ふたりで[01:16.50]歌う[01:18.00]\n"
        )
        lines, _notes = karaoke.parse_lrc(lrc)
        self.assertEqual([ln.number for ln in lines], [3, 4])
        self.assertEqual(lines[0].start, 125)
        self.assertEqual(lines[1].start, 7505)

        dlg = SingerRolesDialog(lines)
        try:
            self.assertEqual(dlg._lines[0].text, "青空（あおぞら） / Aozora")
            self.assertEqual(dlg._lines[0].start_cs, 125)
            self.assertEqual(dlg._lines[1].start_cs, 7505)
            # Preview uses verbatim line text and mentions main studio responsibility
            self.assertEqual(dlg.preview_strip._text, "青空（あおぞら） / Aozora")
            self.assertIn("主工作站", dlg.preview_note_lbl.text())
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_settings_roundtrip_and_karaoke_make_ass_compatibility(self) -> None:
        lrc = (
            "[00:02.00]夢[00:02.50]見[00:03.00]鳥[00:04.00]\n"
            "\n"
            "[00:06.00]空[00:07.00]へ[00:08.00]\n"
            "[00:10.00]夢[00:10.50]見[00:11.00]鳥[00:12.00]\n"
        )
        lines, _ = karaoke.parse_lrc(lrc)
        dlg1 = SingerRolesDialog(lines)
        try:
            added = dlg1.add_role(name="副歌合声", before="#fefefe", after="#ff66aa")
            self.assertIsNotNone(added)
            self.assertEqual(added["before"], "#FEFEFE")
            self.assertEqual(added["after"], "#FF66AA")
            rid = added["id"]
            # Rename preserves stable ID
            self.assertTrue(dlg1.rename_role(rid, "副歌合唱"))
            self.assertEqual([r["id"] for r in dlg1.roles() if r["name"] == "副歌合唱"], [rid])

            dlg1.assign_lines([1], "lead")
            dlg1.assign_lines([3], "harmony")
            dlg1.assign_lines([4], rid)
            dlg1.accept()
            saved = dlg1.settings
        finally:
            dlg1.close()
            dlg1.deleteLater()

        # JSON round-trip & pass into karaoke.make_ass
        serialized = json.dumps(saved, ensure_ascii=False)
        reloaded = json.loads(serialized)
        ass_text, ass_notes = karaoke.make_ass(lrc, singer_roles=reloaded)
        self.assertIn("Style: Singer1,", ass_text)
        self.assertIn("Style: Singer2,", ass_text)
        self.assertIn("Style: Singer3,", ass_text)
        self.assertFalse(any("不存在的声部" in n for n in ass_notes))

        # Re-open dialog with reloaded settings and verify exact round-trip preservation
        snap = copy.deepcopy(reloaded)
        dlg2 = SingerRolesDialog(lines, settings=reloaded)
        try:
            dlg2.accept()
            self.assertEqual(dlg2.settings, snap)
        finally:
            dlg2.close()
            dlg2.deleteLater()
        self.assertEqual(reloaded, snap)

    def test_delete_in_use_role_requires_fallback_and_prevents_dangling_ids(self) -> None:
        lines = [
            karaoke.Line(10, ((100, 300, "行一"),)),
            karaoke.Line(20, ((400, 600, "行二"),)),
        ]
        dlg = SingerRolesDialog(lines)
        try:
            dlg.assign_lines([20], "harmony")
            self.assertEqual(dlg.in_use_count("harmony"), 1)

            # Deleting an in-use role without fallback or with invalid fallback must fail
            self.assertFalse(dlg.delete_role("harmony"))
            self.assertFalse(dlg.delete_role("harmony", fallback_role_id="harmony"))
            self.assertFalse(dlg.delete_role("harmony", fallback_role_id="nonexistent"))
            self.assertIn("harmony", [r["id"] for r in dlg.roles()])

            # Deleting with valid fallback remaps line 20 -> "chorus" and leaves zero dangling IDs
            self.assertTrue(dlg.delete_role("harmony", fallback_role_id="chorus"))
            self.assertNotIn("harmony", [r["id"] for r in dlg.roles()])
            self.assertEqual(dlg.assignments()["20"], "chorus")

            # Deleting unused role succeeds without fallback
            self.assertEqual(dlg.in_use_count("second"), 0)
            self.assertTrue(dlg.delete_role("second"))

            # Cannot delete last remaining role
            self.assertTrue(dlg.delete_role("chorus", fallback_role_id="lead"))
            self.assertEqual(len(dlg.roles()), 1)
            self.assertFalse(dlg.delete_role("lead"))

            # Undo restores deleted roles and assignments
            self.assertTrue(dlg.undo())
            self.assertEqual(len(dlg.roles()), 2)
            self.assertEqual(dlg.assignments()["20"], "chorus")
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_illegal_colors_rejected_and_sanitized_on_load(self) -> None:
        self.assertEqual(normalize_hex_color("#a1b2c3"), "#A1B2C3")
        for bad in ("red", "#FFF", "#12345", "#1234567", "#GGGGGG", "FFFFFF", "", None, 123):
            self.assertFalse(is_valid_hex_color(bad), f"Expected invalid: {bad!r}")

        lines = [karaoke.Line(5, ((100, 200, "テスト"),))]
        bad_settings = {
            "version": 1,
            "roles": [
                {"id": "lead", "name": "主唱", "before": "not-a-color", "after": "#123"},
                {"id": "", "name": "空ID", "before": "#FFFFFF", "after": "#000000"},
            ],
            "assignments": {"5": "dangling_role_id"},
        }
        orig_bad = copy.deepcopy(bad_settings)

        dlg = SingerRolesDialog(lines, settings=bad_settings)
        try:
            # Incoming invalid colors and dangling assignment were sanitized safely without mutating caller input
            self.assertEqual(bad_settings, orig_bad)
            s = dlg.build_settings()
            self.assertTrue(is_valid_hex_color(s["roles"][0]["before"]))
            self.assertTrue(is_valid_hex_color(s["roles"][0]["after"]))
            self.assertEqual(s["assignments"]["5"], "lead")

            # Programmatic invalid color edits rejected
            self.assertFalse(dlg.update_role_colors("lead", before="blue"))
            self.assertFalse(dlg.update_role_colors("lead", after="#12345Z"))
            self.assertIsNone(dlg.add_role("坏色", before="#123", after="#FFFFFF"))

            # UI text input with illegal color blocks accept()
            dlg.before_edit.setText("#ZZZ")
            dlg.accept()
            self.assertIsNone(dlg.settings)
            self.assertFalse(dlg.color_error_lbl.isHidden())

            # Fixing to valid hex allows accept()
            dlg.before_edit.setText("#abcdef")
            dlg.accept()
            self.assertIsNotNone(dlg.settings)
            self.assertEqual(dlg.settings["roles"][0]["before"], "#ABCDEF")
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_cancel_revert_reset_and_large_list_lifecycle(self) -> None:
        lines = [
            karaoke.Line(i * 2 + 1, ((i * 200, i * 200 + 180, f"歌詞ライン {i}"),))
            for i in range(1700)
        ]
        initial = {
            "version": 1,
            "roles": [
                {"id": "lead", "name": "主唱", "before": "#FFFFFF", "after": "#52CDFF"},
                {"id": "duet", "name": "对唱", "before": "#FFE4E6", "after": "#FB7185"},
            ],
            "assignments": {"1": "duet"},
        }
        snap = copy.deepcopy(initial)

        dlg = SingerRolesDialog(lines, settings=initial)
        dlg.show()
        self.app.processEvents()
        self.assertEqual(dlg._line_model.rowCount(), 1700)

        dlg.assign_lines([3, 5], "duet")
        self.assertEqual(dlg.assignments()["3"], "duet")
        dlg.revert_session()
        self.assertEqual(dlg.assignments()["3"], "lead")
        self.assertEqual(dlg.assignments()["1"], "duet")

        dlg.reset_to_defaults()
        self.assertEqual(len(dlg.roles()), 4)
        self.assertEqual(dlg.assignments()["1"], "lead")

        # Cancel returns None and preserves caller settings untouched
        dlg.reject()
        self.assertIsNone(dlg.settings)
        self.assertEqual(initial, snap)

        # Theme toggle during and after destroy
        THEME.set_dark(True)
        self.app.processEvents()
        dlg.close()
        dlg.deleteLater()
        self.app.processEvents()
        gc.collect()
        THEME.set_dark(False)

    def test_credit_parenthetical_not_flagged_as_harmony_hint(self) -> None:
        from qt_ui.singer_roles import has_bracket_harmony_hint

        self.assertFalse(has_bracket_harmony_hint("空門蒼(CV.高森奈津美)"))
        self.assertFalse(has_bracket_harmony_hint("空門蒼（CV：高森奈津美）"))
        self.assertFalse(has_bracket_harmony_hint("夢見鳥の恋 (feat. 蒼)"))
        self.assertTrue(has_bracket_harmony_hint("秘め続けた(見つけて)"))
        self.assertTrue(has_bracket_harmony_hint("隠しきれず (舞い散る)"))
        self.assertTrue(has_bracket_harmony_hint("空へ (Yeah)"))

    def test_inline_harmony_role_roundtrip_undo_delete_and_karaoke_integration(self) -> None:
        lrc = (
            "[00:01.00]空門蒼(CV.高森奈津美)[00:03.00]\n"
            "[00:04.00]秘[00:04.40]め[00:04.80]た([00:05.20]見[00:05.60]て)[00:06.00]\n"
        )
        lines, _ = karaoke.parse_lrc(lrc)
        dlg = SingerRolesDialog(lines)
        try:
            self.assertEqual(dlg.inline_harmony_role(), "")
            self.assertNotIn("inline_harmony_role", dlg.build_settings())

            # Enable inline bracket harmony with 'harmony'
            self.assertTrue(dlg.set_inline_harmony_role("harmony"))
            self.assertEqual(dlg.inline_harmony_role(), "harmony")
            s = dlg.build_settings()
            self.assertEqual(s["inline_harmony_role"], "harmony")

            # Directly compatible with karaoke.make_ass inline split coloring
            ass, _ = karaoke.make_ass(lrc, singer_roles=s)
            self.assertIn(r"\1c&HFC84C0&\2c&HFFE8F3&", ass)

            # Undo restores disabled state
            self.assertTrue(dlg.undo())
            self.assertEqual(dlg.inline_harmony_role(), "")

            # Re-enable and delete the 'harmony' role -> clears inline_harmony_role (no dangling ID)
            self.assertTrue(dlg.set_inline_harmony_role("harmony"))
            self.assertTrue(dlg.delete_role("harmony", fallback_role_id="lead"))
            self.assertEqual(dlg.inline_harmony_role(), "")
            self.assertNotIn("inline_harmony_role", dlg.build_settings())
        finally:
            dlg.close()
            dlg.deleteLater()


if __name__ == "__main__":
    unittest.main()
