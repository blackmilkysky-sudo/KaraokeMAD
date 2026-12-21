"""Hangul-to-Hanja conversion, including the actual Step 3 → Step 4 contract."""
import os
from pathlib import Path
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent
for folder in ("", "mad", "vendor", "ui_vendor", "audio_vendor"):
    if str(ROOT / folder) not in sys.path:
        sys.path.insert(0, str(ROOT / folder))

from PySide6 import QtWidgets
import dual_ruby
import korean_lang as ko
import korean_mixed as km
import multilang_align as mla
import readings
import workflow_state as ws
from qt_ui.pages import LyricsPage


class MixedScriptTests(unittest.TestCase):
    def test_sung_syllables_and_particles(self):
        before = "기억들에 음악 속의 마법을 소망과 오후에\n음악을 기억해요! 마음이 하늘로"
        after, count, pending = km.convert_lyrics(before)
        self.assertEqual(after, "記憶들에 音樂 속의 魔法을 所望과 午後에\n音樂을 記憶해요! 마음이 하늘로")
        self.assertEqual((count, pending), (7, []))
        self.assertEqual(km.convert_lyrics(after), (after, 0, []))
        self.assertEqual(ko.hanja_to_hangul_text(after), before)
        self.assertEqual(ko.romanize_korean(after), ko.romanize_korean(before))

    def test_local_context_not_global_replacement(self):
        draft, _, pending = km.convert_lyrics(
            "사과를 먹고 사과해. 사과\n은행 계좌, 은행 잎, 은행\n용기를 내고 빈 용기에 담아\n이상한 하루 더 이상"
        )
        self.assertEqual(draft, "沙果를 먹고 謝過해. 사과\n銀行 계좌, 銀杏 잎, 은행\n勇氣를 내고 빈 容器에 담아\n異常한 하루 더 以上")
        self.assertEqual([i.stem for i in pending], ["사과", "은행"])
        self.assertIn("謝過", pending[0].options)
        self.assertIn("沙果", pending[0].options)

    def test_polite_endings_and_possible_names(self):
        draft, count, pending = km.convert_lyrics(
            "사과드립니다 감사드려요 사과드리겠습니다\n미래야, 은하야! 미래를 향해"
        )
        self.assertEqual(draft, "謝過드립니다 感謝드려요 謝過드리겠습니다\n미래야, 은하야! 未來를 향해")
        self.assertEqual(count, 4)
        self.assertEqual([i.word for i in pending], ["미래야", "은하야"])
        for options in km._CHOICES.values():
            self.assertTrue(set(options) <= km.MEANINGS.keys())

    def test_conflict_and_unknown(self):
        before = "빨간 사과를 요구해\n은행과 용기를 이상\n내 마음과 눈 사랑해요 기억력 음악회\n私の歌 🎵 Hello 세계관"
        draft, n, pending = km.convert_lyrics(before)
        self.assertEqual((draft, n), (before, 0))
        self.assertEqual([i.stem for i in pending], ["사과", "은행", "용기", "이상"])

    def test_tag_preservation_and_per_occurrence_review(self):
        source = "\ufeff[ti:기억]\r\n[00:01.00]사[00:01.50]과를 사<00:03.00>과를 기[00:04.50]억\r\n[55,100](0,40,0)음(40,60,0)악\r\n"
        draft, count, items = km.convert_lyrics(source)
        self.assertEqual(count, 2)
        self.assertEqual([i.key for i in items], [(2, 0, "사과를"), (2, 4, "사과를")])
        draft = km.choose(draft, items[1], "謝過")
        self.assertEqual(draft, "\ufeff[ti:기억]\r\n[00:01.00]사[00:01.50]과를 謝<00:03.00>過를 記[00:04.50]憶\r\n[55,100](0,40,0)音(40,60,0)樂\r\n")
        with self.assertRaises(ValueError):
            km.choose(draft, items[1], "沙果")
        with self.assertRaises(ValueError):
            km.choose(draft, items[0], "銀行")

    def test_protect_authored_lyrics_and_metadata(self):
        source = "@Title=기억\n[ar:음악]\n@Ruby1=기억,기억\n기억을 音樂과 마법 #기억 [마법]\nhttps://example.com/마법\n"
        self.assertEqual(km.convert_lyrics(source)[0], source.replace("과 마법", "과 魔法"))

    def test_dictionary_and_step4_reading_contract(self):
        for reading, han in km._CANONICAL.items():
            for h in km._CHOICES.get(reading, (han,)):
                self.assertEqual(len(h), len(reading))
                self.assertEqual(ko.hanja_run_to_hangul(h), reading)
        converted, _, _ = km.convert_lyrics("기억과 음악\n유성우")
        rows = dual_ruby.build_dual_ruby(converted, lang="ko")
        self.assertEqual([d.full_kana for d in rows], ["기억과 음악", "유성우"])
        for d in rows:
            self.assertEqual(mla.tokenize_plain_line(d.plain, "ko"),
                             [(ch, rd if rd.strip() else "") for ch, rd in zip(d.plain, d.full_kana)])
        annotated, warnings = readings.annotate(converted, lang="ko")
        self.assertIn("記憶,기억", annotated)
        self.assertFalse(warnings)


class MixedWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        ctx = ws.ProjectContext()
        ctx.set_extra("lyrics_lang", "ko")
        self.page = LyricsPage(ctx, Mock())
        self.addCleanup(self.page.cleanup)
        self.view = self.page.dual_preview

    def test_queue_choice_keep_and_undo(self):
        page, view = self.page, self.view
        source = "[00:05.40]사과를 사과를 기억해"
        page.edit.setPlainText(source)
        page.mix_action.trigger()
        self.assertEqual(page.current_lang(), "ko")
        self.assertEqual(page.ctx.get_extra("lyrics_lang"), "ko")
        self.assertEqual(page.edit.toPlainText(), source.replace("기억", "記憶"))
        self.assertEqual(len(view._pending), 2)
        self.assertFalse(view.mixed_combo.isHidden())
        view.mixed_combo.setCurrentIndex(view.mixed_combo.findData("沙果"))
        view.btn_mix_apply.click()
        self.assertEqual(page.edit.toPlainText(), "[00:05.40]沙果를 사과를 記憶해")
        self.assertEqual(len(view._pending), 1)
        self.assertEqual(view._pending[0].offset, 4)
        view.btn_mix_keep.click()
        self.assertFalse(view._pending)
        self.assertTrue(page.undo_edit())
        self.assertEqual(page.edit.toPlainText(), source.replace("기억", "記憶"))
        self.assertTrue(page.undo_edit())
        self.assertEqual(page.edit.toPlainText(), source)
        self.assertTrue(page.redo_edit())
        self.assertIn("記憶", page.edit.toPlainText())

    def test_keep_first_then_choose_second_in_one_line(self):
        page, view = self.page, self.view
        page.edit.setPlainText("은행에 은행에")
        page.mix_action.trigger()
        view.btn_mix_keep.click()
        self.assertEqual(len(view._pending), 1)
        view.mixed_combo.setCurrentIndex(view.mixed_combo.findData("銀杏"))
        view.btn_mix_apply.click()
        self.assertEqual(page.edit.toPlainText(), "은행에 銀杏에")
        self.assertFalse(view._pending)

    def test_context_change_reopens_kept_word(self):
        page, view = self.page, self.view
        page.edit.setPlainText("사과를 봐")
        page.mix_action.trigger()
        self.assertIn("苹果", view.mixed_combo.itemText(view.mixed_combo.findData("沙果")))
        view.btn_mix_keep.click()
        self.assertFalse(view._pending)
        page.edit.setPlainText("사과를 기다려")
        page._recheck_layout()
        self.assertEqual(len(view._pending), 1)

    def test_kept_hangul_survives_reopen_without_crossing_projects(self):
        page, view = self.page, self.view
        with TemporaryDirectory() as folder:
            root = Path(folder)
            song = root / "same.txt"
            song.write_text("사과를 봐\n사과를 봐", encoding="utf8")
            first = page.ctx.create_project(root / "first")
            page.ctx.set_extra("lyrics_lang", "ko")
            page.open_file(song, silent=True)
            page.mix_action.trigger()
            self.assertEqual(len(view._pending), 2)
            view.btn_mix_keep.click()
            self.assertEqual({i.row for i in view._kept_hangul}, {1})
            page.ctx.create_project(root / "second")
            page.ctx.set_extra("lyrics_lang", "ko")
            page.open_file(song, silent=True)
            page.mix_action.trigger()
            self.assertEqual(len(view._pending), 2)
            page.ctx.open_project(first)
            page.refresh()
            self.assertEqual({i.row for i in view._kept_hangul}, {1})
            self.assertEqual(len(view._pending), 1)
            song.write_text("사과를 기다려\n사과를 봐", encoding="utf8")
            page.open_file(song, silent=True)
            self.assertFalse(view._kept_hangul)
            self.assertEqual(len(view._pending), 2)

    def test_stale_click_and_non_korean_text(self):
        page, view = self.page, self.view
        page.edit.setPlainText("사과")
        page.mix_action.trigger()
        self.assertEqual(len(view._pending), 1)
        page.edit.setPlainText("新しい文")
        view.btn_mix_apply.click()
        self.assertEqual(page.edit.toPlainText(), "新しい文")
        self.assertFalse(view._mixed_items)
        page.mix_action.trigger()
        self.assertEqual(page.edit.toPlainText(), "新しい文")


if __name__ == "__main__":
    unittest.main()
