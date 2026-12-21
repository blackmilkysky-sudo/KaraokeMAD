"""Regression coverage for opt-in loanword glosses and Step 3 language tools."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent
for folder in ("", "mad", "vendor", "ui_vendor", "audio_vendor"):
    if str(ROOT / folder) not in sys.path:
        sys.path.insert(0, str(ROOT / folder))

from PySide6 import QtWidgets
import ae_lyrics
import ass_ruby
import auto_timing
import dual_ruby
import karaoke
import loanword_ruby as lw
import lyrics
import n3_model
import nico_renderer
import readings
import ruby_positions as rp
import workflow_state as ws
from qt_ui.pages import LyricsPage


PICTURED = "代わりにクリア寸前のゲームを\nレベル1にして上書いてやろう"
PICTURED_GLOSSES = [("クリア", "clear"), ("ゲーム", "game"), ("レベル", "level")]

SAMPLE = "[00:01.00]コー[00:01.50]ヒーを[00:02.00]飲む[00:03.00]\n[00:04.00]멜로[00:04.50]디를 따라[00:06.00]\n"


def glosses(text):
    return [(s.surface, s.top_kana) for dl in dual_ruby.build_dual_ruby(text)
            for s in dl.spans if s.is_gloss]


class LoanwordTests(unittest.TestCase):
    def test_opt_in_and_language_scope(self):
        self.assertEqual(glosses(SAMPLE), [])
        self.assertEqual(glosses(lw.annotate(SAMPLE, "ja")[0]), [("コーヒー", "coffee")])
        self.assertEqual(glosses(lw.annotate(SAMPLE, "ko")[0]), [("멜로디", "melody")])
        for code in ("zh", "en"):
            self.assertEqual(lw.annotate(SAMPLE, code), (SAMPLE, 0))
        out, n = lw.annotate(SAMPLE)
        self.assertEqual(n, 2)
        self.assertTrue(out.startswith(SAMPLE))
        self.assertEqual(glosses(out), [("コーヒー", "coffee"), ("멜로디", "melody")])
        self.assertEqual(lw.annotate(out), (out, 0))
        self.assertEqual(lyrics.pure_text(SAMPLE), lyrics.pure_text(out))

    def test_pictured_lyrics_in_auto_and_japanese(self):
        for mode in ("auto", "ja"):
            for text in (PICTURED, "[00:01.00]代わりに[00:01.75]クリ[00:01.87]ア寸前の[00:02.60]ゲー[00:02.85]ムを[00:03.05]\n[00:03.10]レベル1にして上書いてやろう[00:04.72]"):
                out, n = lw.annotate(text, mode)
                self.assertEqual((glosses(out), n), (PICTURED_GLOSSES, 3))
                self.assertEqual(lyrics.pure_text(out), lyrics.pure_text(text))
                self.assertEqual(glosses(lw.annotate(out, mode)[0]), PICTURED_GLOSSES)
                if text.startswith("["):
                    ass = karaoke.make_ass(out, karaoke.Style(reading="both"))[0]
                    for _base, label in PICTURED_GLOSSES:
                        self.assertTrue(any(",Kana," in row and row.endswith("}" + label) for row in ass.splitlines()))

    def test_scoped_manual_annotation_only_blocks_its_own_occurrence(self):
        authored = "@Ruby22=ゲーム,げえむ,[00:01:00],[00:03:00]"
        src = "[00:01.50]ゲームのこと\n[00:03.50]" + PICTURED.splitlines()[0] + "\n" + PICTURED.splitlines()[1] + "\n" + authored
        out, n = lw.annotate(src, "ja")
        self.assertEqual(n, 3)
        self.assertIn(authored, out)
        self.assertIn(("ゲーム", "げえむ"), [(s.surface,s.top_kana) for s in dual_ruby.build_dual_ruby(out)[0].spans])
        self.assertEqual(glosses(out), PICTURED_GLOSSES)
        self.assertEqual([(x["base"],x["ordinal"],x["reading"]) for x in rp.local_entries(out)], [("ゲーム",2,"game")])
        with TemporaryDirectory() as tmp:
            dest = lyrics.save_copy(Path(tmp) / "編集稿.lrc", out, src)
            restored = rp.with_reference(dest, lyrics.read_text(dest)[0])
            self.assertEqual(glosses(restored), PICTURED_GLOSSES)
            self.assertIn(authored, restored)
        local = "ゲーム ゲーム"
        local = rp.attach(local,[dict(base="ゲーム",ordinal=1,total=2,reading="げむ")])
        result, count = lw.annotate(local,"ja")
        self.assertEqual(count,1)
        self.assertEqual([s.top_kana for s in dual_ruby.build_dual_ruby(result)[0].spans if s.surface=="ゲーム"],["げむ","game"])

    def test_boundaries_hiragana_tags_and_unknown(self):
        text = ("[ti:コーヒー]\r\n@Title=멜로디\r\n作曲：ピアノ\r\n"
                "こーひー めろでぃ ひらがな コーヒャー コーヒーヌ [コーヒー]\r\n"
                "ｺｰﾋｰとアイスクリーム メロディー\r\n"
                "커피와 멜로디를 보이는 금요일 멜로디언즈\r\n"
                "https://example.com/ギター #カメラ\r\n")
        out, n = lw.annotate(text)
        self.assertEqual(n, 5)
        self.assertTrue(out.startswith(text))
        self.assertNotIn("\n", out.replace("\r\n", ""))
        self.assertEqual(glosses(out), [("ｺｰﾋｰ", "coffee"), ("アイスクリーム", "ice cream"),
                                       ("メロディー", "melody"), ("커피", "coffee"), ("멜로디", "melody")])

    def test_author_rules_and_automatic_annotation(self):
        src = "コーヒーと空 メロディー\n@Ruby17=コーヒー,custom\n@Ruby20=空,そら\n"
        out, count = lw.annotate(src)
        self.assertTrue(out.startswith(src))
        self.assertEqual(count, 1)
        self.assertIn("@Ruby21=メロディー,melody", out)
        self.assertIn(("コーヒー", "custom"), glosses(out))
        for mode in ("kana", "romaji"):
            self.assertEqual(glosses(readings.annotate(out, mode)[0]), glosses(out))
        protected = "コーヒー\n@Ruby1=コー,こう"
        self.assertEqual(lw.annotate(protected), (protected, 0))

    def test_no_partial_rule_leaks_when_spelling_repeats(self):
        for text in ("멜로디와 멜로디언", "[00:00.10]멜로디와 [00:01.50]멜로디언"):
            out, n = lw.annotate(text)
            self.assertEqual(n, 1)
            self.assertEqual(glosses(out), [("멜로디", "melody")])
            with TemporaryDirectory() as tmp:
                dest = lyrics.save_copy(Path(tmp) / "编辑稿.lrc", out, text)
                restored = rp.with_reference(dest, lyrics.read_text(dest)[0])
                self.assertEqual(glosses(restored), glosses(out))

    def test_runner_ass_and_ae_follow_position_sidecar_only_edits(self):
        import json
        import song_runner as sr

        src = "[00:01.00]ゲームをゲームニングに[00:02.00]\n"
        marked, n = lw.annotate(src)
        self.assertEqual(n,1)
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            draft=lyrics.save_copy(root / "歌詞.lrc",marked,src)
            original=draft.read_bytes()
            manifest={"timed_lrc":str(draft)}
            work=root / "runner"
            state=sr.run_song(manifest,work,ass_style={"reading":"both"},export_ae_jsx=True)
            def outputs(state):
                return [Path(state["steps"][step]["outputs"][0]) for step in ("ass","ae_lyrics")]
            first=outputs(state)
            body=[p.read_text(encoding="utf-8-sig") for p in first]
            self.assertTrue(all("game" in data for data in body))
            sidecar=lyrics.reference_path(draft)
            meta=json.loads(sidecar.read_text(encoding="utf-8"))
            meta["local_readings"][0]["reading"]="Game"
            sidecar.write_text(json.dumps(meta,ensure_ascii=False),encoding="utf-8")
            resumed=sr.resume_song(work)
            second=outputs(resumed)
            self.assertNotEqual(first,second)
            self.assertEqual(draft.read_bytes(),original)
            self.assertEqual([p.read_text(encoding="utf-8-sig") for p in first],body)
            self.assertTrue(all("Game" in p.read_text(encoding="utf-8-sig") for p in second))

    def test_only_top_tier_changes_not_sung_text_or_alignment(self):
        out, _ = lw.annotate(SAMPLE)
        raw_rows = dual_ruby.build_dual_ruby(SAMPLE)
        rows = dual_ruby.build_dual_ruby(out)
        for old, new in zip(raw_rows, rows, strict=True):
            self.assertEqual((new.plain, new.full_kana, new.full_romaji),
                             (old.plain, old.full_kana, old.full_romaji))
        compound = "アイスコーヒーとミルクティー"
        self.assertEqual(dual_ruby.build_dual_ruby(compound)[0].full_romaji,
                         dual_ruby.build_dual_ruby(lw.annotate(compound)[0])[0].full_romaji)
        self.assertIn((0, 4, "coffee"), list(ass_ruby._anchors(rows[0], rows[0].plain, [])))
        self.assertEqual(list(ass_ruby._anchors(rows[1], rows[1].plain, [])), [(0, 3, "melody")])
        before = auto_timing.parse_lrc_document(SAMPLE)
        after = auto_timing.parse_lrc_document(out)
        self.assertEqual(before.lines, after.lines)
        self.assertEqual(glosses(auto_timing.render_lrc_document(after)), glosses(out))
        self.assertIn("コーヒー(coffee)", dual_ruby.export_dual_text(out))
        self.assertIn("멜로디(melody)를", dual_ruby.export_dual_text(out))

    def test_ass_and_ae_top_tier(self):
        out, _ = lw.annotate(SAMPLE)
        ass, notes = karaoke.make_ass(out, karaoke.Style(reading="both"))
        plan = ae_lyrics.build_ae_timeline(out, reading="both")
        for i, label in enumerate(("coffee", "melody")):
            self.assertTrue(any(",Kana," in line and line.endswith("}" + label) for line in ass.splitlines()))
            self.assertFalse(any(",Romaji," in line and label in line for line in ass.splitlines()))
            self.assertEqual(plan["lines"][i]["kana"][0]["text"], label)
            self.assertNotIn(label, plan["lines"][i]["romaji"]["text"])
            self.assertNotIn(label, karaoke.make_ass(out, karaoke.Style(reading="none"))[0])


class LoanwordWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def make_page(self, code):
        ctx = ws.ProjectContext()
        ctx.set_extra("lyrics_lang", code)
        page = LyricsPage(ctx, Mock())
        self.addCleanup(page.cleanup)
        return page

    def check_tools(self, page, code):
        self.assertEqual(page.dual_preview._lang, code)
        self.assertEqual(page.btn_experiments.isHidden(), code in ("zh", "en"))
        self.assertEqual(page.mix_action.isVisible(), code == "ko")
        self.assertEqual(page.loanword_action.isVisible(), code in ("ja", "ko", "auto"))
        self.assertEqual(page.dual_preview.sw_all_kana.isHidden(), code != "ja")
        self.assertEqual(page.btn_audio_proof.isHidden(), code != "ja")
        self.assertEqual(page.btn_name_proof.isHidden(), code != "ja")
        for action in page.script_actions.values():
            self.assertEqual(action.isVisible(), code == "ja")

    def test_all_modes_initial_switch_and_restored(self):
        for code in ("auto", "ja", "ko", "zh", "en"):
            self.check_tools(self.make_page(code), code)
        page = self.make_page("ja")
        page.edit.setPlainText("あいうえお")
        page._recheck_layout()
        page.dual_preview.sw_all_kana.setChecked(True, animate=False)
        for code in ("zh", "en", "ko", "auto", "ja"):
            page.lang_combo.setCurrentIndex(page.lang_combo.findData(code))
            self.check_tools(page, code)
            self.assertEqual(any(s.top_kana for s in page.dual_preview._rows[0].spans), code == "ja")
        page.ctx.set_extra("lyrics_lang", "ko")
        page.refresh()
        self.check_tools(page, "ko")

    def test_click_undo_redo_edit_and_save(self):
        page = self.make_page("auto")
        page.edit.setPlainText(SAMPLE)
        page.loanword_action.trigger()
        view = page.dual_preview
        self.assertEqual(view._rows[0].spans[0].top_kana, "coffee")
        self.assertEqual(view._rows[1].spans[0].top_kana, "melody")
        self.assertTrue(page.undo_edit())
        self.assertEqual(page.edit.toPlainText(), SAMPLE)
        self.assertTrue(page.redo_edit())
        dl = view._rows[0]
        view._on_span_clicked(dl, dl.spans[0])
        view.reading_edit.setText("Coffee")
        view.apply_single_edit()
        self.assertEqual(view._rows[0].spans[0].top_kana, "Coffee")
        page.loanword_action.trigger()
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "日韓 test.lrc"
            with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(target), "")):
                self.assertEqual(page.save_file(), target)
            self.assertEqual(glosses(lyrics.read_text(target)[0]), [("コーヒー", "Coffee"), ("멜로디", "melody")])

    def test_korean_review_queue_follows_mode(self):
        page = self.make_page("ko")
        page.edit.setPlainText("은행 멜로디")
        page.mix_action.trigger()
        page.loanword_action.trigger()
        view = page.dual_preview
        self.assertEqual(len(view._pending), 1)
        page.lang_combo.setCurrentIndex(page.lang_combo.findData("ja"))
        self.assertFalse(view._pending)
        page.lang_combo.setCurrentIndex(page.lang_combo.findData("ko"))
        self.assertEqual(len(view._pending), 1)

    def test_timing_workbench_loads_position_gloss_and_preserves_it_after_shift(self):
        from qt_ui.timing_editor import SyllableRibbonWorkbench
        text = "[00:01.00]ゲームをゲームニングに[00:02.00]"
        annotated,_=lw.annotate(text,"ja")
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            draft=lyrics.save_copy(root / "歌詞.lrc",annotated,text)
            workbench=SyllableRibbonWorkbench(context=ws.ProjectContext(),shell=Mock())
            self.addCleanup(workbench.cleanup)
            workbench.load_lyrics(draft,silent=True)
            line=workbench.doc.lines[0]
            for tok in line.tokens:
                if tok.start is not None:
                    tok.start+=3
                if tok.end is not None:
                    tok.end+=3
            timed=root / "逐字.lrc"
            with patch.object(QtWidgets.QFileDialog,"getSaveFileName",return_value=(str(timed),"")):
                self.assertEqual(workbench.save_timed_lrc(),timed)
            rt=lyrics.read_draft(timed)[0]
            self.assertEqual(glosses(rt),[("ゲーム","game")])
            self.assertAlmostEqual(dual_ruby.build_dual_ruby(rt)[0].start_sec,4)
            ass=root / "字幕.ass"
            karaoke.write_ass(timed,ass,karaoke.Style(reading="both"))
            self.assertTrue(any(",Kana," in row and row.endswith("}game")
                                for row in ass.read_text(encoding="utf-8-sig").splitlines()))

    def test_rapid_lyrics_actions_do_not_wait_for_toast_fade(self):
        from qt_ui.widgets import ToastManager
        host = QtWidgets.QWidget()
        self.addCleanup(host.deleteLater)
        stack = ToastManager(host)
        for label in ("标注", "保存", "重开", "导出 ASS"):
            stack.show_toast(label)
        first = stack._cards[0]
        with patch.object(first, "dismiss", side_effect=AssertionError("asynchronous eviction")):
            stack.show_toast("导出对照")
        self.assertEqual(len(stack._cards), 4)
        self.assertNotIn(first, stack._cards)
        self.assertTrue(first.isHidden())

    def test_nico_pixels_with_and_without_source(self):
        cfg = n3_model.default_config()
        cfg.reading = "kana"
        for word in ("コーヒー", "멜로디"):
            raw = "[00:01.00]" + word + "[00:03.00]"
            out, _ = lw.annotate(raw)
            def pixels(text):
                compositor = nico_renderer.NicoFrameCompositor(text, cfg, width=960, height=540)
                return compositor.render_overlay_rgba_bytes(1.5)
            self.assertTrue(pixels(raw) != pixels(out))


if __name__ == "__main__":
    unittest.main()
