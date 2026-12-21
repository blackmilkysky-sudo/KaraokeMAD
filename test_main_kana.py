"""Main-lyric styling: canonical readings, displayed glyphs, and real sweep pixels."""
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
import main_kana as mk
import n3_model
import nico_renderer
import readings
import ruby_positions as rp
import workflow_state as ws
from qt_ui.pages import LyricsPage


SAMPLE = ("[00:01.00]きみ[00:02.00][00:02.50]と歌う[00:04.00]\n"
          "[00:05.00]こーひー コーヒー[00:08.00]\n@Ruby1=歌う,うたう\n")
MODES = ((mk.KATA, "キミト歌ウ"), (mk.MANYO, "伎美止歌宇"))


class MainScriptTests(unittest.TestCase):
    def test_opt_in_and_no_loss_after_an_edit(self):
        for raw in (SAMPLE, "かな", "かな\n", "かな\n\n"):
            self.assertEqual(mk.mode_of(raw), "")
            a = mk.set_mode(raw, mk.KATA)
            self.assertEqual(mk.set_mode(a, mk.KATA), a)
            b = mk.set_mode(a, mk.MANYO)
            self.assertEqual(b.count(mk.PREFIX), 1)
            self.assertEqual(mk.set_mode(b, ""), raw)
            self.assertEqual(mk.set_mode(b.replace("な", "に"), ""), raw.replace("な", "に"))
        self.assertEqual(mk.mode_of("@KMMainKana=unknown"), "")
        self.assertEqual(karaoke.parse_lrc(SAMPLE)[0][0].text, "きみと歌う")

    def test_lyrics_only_with_inline_format_and_clocks(self):
        protected = ("[ar:うた]", "[kana:ご]", "@Ruby1=歌う,うたう",
                     '@KMReading={"base":"歌う","reading":"うたう"}', "作詞：あい", "https://歌.jp/あ",
                     "[00:01.00]作曲：さとう", "@Title=こえ")
        for line in protected:
            self.assertEqual(mk.project(line, mk.MANYO).raw, line)
        raw = '[12,100](22,33,0)歌[00:02.000]う <00:02.50>ABC・コリ 한국어 <b title="ほ">い</b> {あ}'
        out = mk.project(raw, mk.KATA)
        self.assertEqual(out.raw, raw.replace("う", "ウ").replace("い", "イ"))
        self.assertEqual(out.count, 2)
        self.assertEqual(lyrics.plain(out.raw), out.main)
        self.assertEqual(out.edges, tuple(range(len(out.main) + 1)))

    def test_modern_fallback_and_context_across_clocks(self):
        self.assertEqual(len(mk._GLYPHS), 67)
        self.assertEqual(mk.project("あき つき うそつき", mk.MANYO).main, "安伎 都紀 宇蘇都伎")
        self.assertEqual(mk.project("ゐゑをがぢづゝゞ", mk.KATA).main, "ヰヱヲガヂヅヽヾ")
        self.assertEqual(mk.project("はへを", mk.MANYO).main, "波倍乎")
        r = mk.project("[00:01.00]き[00:02.00]ゃっんぱゔ", mk.MANYO)
        self.assertEqual(r.raw, "[00:01.00]キ[00:02.00]ャッンパヴ")
        self.assertEqual(r.fallback, 6)
        self.assertEqual(mk.project("は\u309aか\u3099", mk.KATA).main, "パガ")
        self.assertEqual(mk.project("は\u309aか\u3099", mk.MANYO).main, "パ我")
        self.assertEqual(mk.project("つ[00:01.00]き", mk.MANYO).raw, "都[00:01.00]紀")

    def test_combining_marks_keep_ruby_and_time_boundaries(self):
        raw = "[00:01.00]か\u3099[00:02.00]君[00:03.00]\n@Ruby1=君,きみ"
        for mode, first in ((mk.KATA, "ガ"), (mk.MANYO, "我")):
            draft = mk.set_mode(raw, mode)
            row = dual_ruby.build_dual_ruby(draft)[0]
            line = karaoke.parse_lrc(draft)[0][0]
            self.assertEqual(line.runs, ((100, 200, first), (200, 300, "君")))
            self.assertEqual(row.main, first + "君")
            self.assertEqual(list(ass_ruby._anchors(row, line.text, [])), [(1, 2, "きみ")])

    def test_loanwords_and_timing_still_use_source(self):
        for mode, expected in MODES:
            draft, count = lw.annotate(mk.set_mode(SAMPLE, mode), "ja")
            self.assertEqual(count, 1)  # こーひー is still hiragana, even if drawn as コーヒー
            original = mk.set_mode(draft, "")
            for styled, source in zip(dual_ruby.build_dual_ruby(draft, True),
                                      dual_ruby.build_dual_ruby(original, True), strict=True):
                self.assertEqual((styled.plain, styled.full_kana, styled.full_romaji),
                                 (source.plain, source.full_kana, source.full_romaji))
                self.assertEqual("".join(s.main for s in styled.spans), styled.main)
                self.assertEqual([s.top_kana for s in styled.spans], [s.top_kana for s in source.spans])
            doc = auto_timing.parse_lrc_document(draft)
            self.assertEqual(doc.lines, auto_timing.parse_lrc_document(original).lines)
            rerendered = auto_timing.render_lrc_document(doc)
            self.assertEqual(mk.mode_of(rerendered), mode)
            self.assertEqual(mk.mode_of(readings.annotate(draft, lang="ja")[0]), mode)
            self.assertEqual(karaoke.parse_lrc(rerendered)[0][0].text, expected)
            self.assertTrue(dual_ruby.export_dual_text(draft).startswith("[00:01.00] " + expected))

    def test_saved_plain_reference_recovers_mode_without_preexisting_ruby(self):
        draft = mk.set_mode("きみと歌う", mk.MANYO)
        with TemporaryDirectory() as tmp:
            plain = lyrics.save_copy(Path(tmp) / "正文.txt", lyrics.pure_text(draft), draft, draft=draft)
            self.assertEqual(lyrics.read_text(plain)[0], "きみと歌う\n")
            linked = rp.relink("[00:01.00]きみと歌う[00:02.00]", lyrics.reference_path(plain))
            self.assertEqual(karaoke.parse_lrc(linked)[0][0].text, "伎美止歌宇")

    def test_n3_flattening_does_not_leak_ruby_to_newly_visible_words(self):
        draft, _ = lw.annotate(mk.set_mode(SAMPLE, mk.KATA), "ja")
        rows, tags, notes = n3_model._build_line_infos(draft, n3_model.default_config(), 0, 0)
        self.assertNotIn(mk.PREFIX, tags)
        self.assertNotIn("coffee", tags)
        self.assertIn("歌ウ,うたう", tags)
        self.assertTrue(any("歧义" in note for note in notes))
        self.assertEqual("".join(c["Char"] for c in rows[0]["LyricsCharInfos"]), "キミト歌ウ")
        self.assertIn("coffee", draft)
        # The non-colliding mode can still use the normal global gloss.
        _, tags, _ = n3_model._build_line_infos(mk.set_mode(draft, mk.MANYO), n3_model.default_config(), 0, 0)
        self.assertIn("コーヒー,coffee", tags)

    def test_wrap_measures_new_glyphs_but_preserves_source(self):
        class FakeLayout:
            limit = 2

            def width(self, text, readings, projection=None):
                return sum(2 if c == "伎" else 1 for c in (projection.main if projection else text))

        text = mk.set_mode("きみ", mk.MANYO)
        wrapped, _ = lyrics.wrap(text, FakeLayout())
        self.assertEqual(mk.set_mode(wrapped, ""), "き\nみ")

    def test_ass_and_ae_hold_pauses_and_keep_glosses(self):
        for mode, expected in MODES:
            draft, _ = lw.annotate(mk.set_mode(SAMPLE, mode), "ja")
            ass, notes = karaoke.make_ass(draft, karaoke.Style(reading="both"))
            self.assertFalse(notes)
            self.assertIn(r"{\kf100}" + expected[:2] + r"{\k50}{\kf150}" + expected[2:], ass)
            plan = ae_lyrics.build_ae_timeline(draft, reading="both")
            line, coffee = plan["lines"]
            self.assertEqual(line["text"], expected)
            self.assertEqual(line["kana"][0]["text"], "うた")
            self.assertEqual(coffee["kana"][0]["text"], "coffee")
            keys = {key["time"]: key["ratio"] for key in line["keyframes"]}
            self.assertEqual(keys[2], keys[2.5])
            self.assertTrue(keys[1] < keys[2] < keys[4])


class MainScriptWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        ctx = ws.ProjectContext()
        ctx.set_extra("lyrics_lang", "ja")
        self.page = LyricsPage(ctx, Mock())
        self.addCleanup(self.page.cleanup)

    def test_language_scope_and_empty_input(self):
        p = self.page
        for code in ("ko", "en", "zh", "auto", "ja"):
            p.lang_combo.setCurrentIndex(p.lang_combo.findData(code))
            self.assertEqual(p.script_actions[mk.KATA].isVisible(), code == "ja")
        p.edit.setPlainText("歌\n@Ruby1=歌,うた")
        p.script_actions[mk.KATA].trigger()
        self.assertEqual(p.edit.toPlainText(), "歌\n@Ruby1=歌,うた")

    def test_undo_edit_reading_export_and_reopen(self):
        p = self.page
        p.edit.setPlainText(SAMPLE)
        for mode, expected in MODES:
            p.script_actions[mode].trigger()
            self.assertEqual(p.dual_preview._rows[0].main, expected)
            self.assertEqual(p.table.topLevelItem(0).text(2), expected)
        p.undo_edit()
        self.assertEqual(p.dual_preview._rows[0].main, MODES[0][1])
        p.redo_edit()
        p.loanword_action.trigger()
        view = p.dual_preview
        row = view._rows[1]
        view._on_span_clicked(row, next(s for s in row.spans if s.is_gloss))
        view.reading_edit.setText("Coffee")
        view.apply_single_edit()
        with TemporaryDirectory() as tmp:
            saved = Path(tmp) / "原稿.lrc"
            flat = Path(tmp) / "改写.lrc"
            with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(saved), "")):
                self.assertEqual(p.save_file(), saved)
            with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(flat), "")):
                p._export_main_script()
            self.assertEqual(p.path, saved)
            flat_text = lyrics.read_text(flat)[0]
            self.assertIn("[00:01.00]伎美[00:02.00][00:02.50]止歌宇[00:04.00]", flat_text)
            self.assertNotIn("@", flat_text)
            with patch("lyric_files.save_preferences"):
                p.open_file(saved, silent=True)
            self.assertEqual(view._rows[0].main, MODES[1][1])
            p.script_actions[""].trigger()
            self.assertEqual(view._rows[0].main, "きみと歌う")
            self.assertEqual([s.top_kana for s in view._rows[1].spans if s.is_gloss], ["Coffee"])

    def test_nico_frames_progress_hold_and_resume(self):
        cfg = n3_model.default_config()
        cfg.reading = "both"
        starts = []
        for mode, expected in MODES:
            draft = mk.set_mode(SAMPLE, mode)
            comp = nico_renderer.NicoFrameCompositor(draft, cfg, width=960, height=540)
            self.assertEqual(comp.lines[0].text, expected)
            frame = comp.render_overlay_rgba_bytes
            plate = comp.plates[0]
            self.assertTrue(plate.wipe_x(1.2) < plate.wipe_x(1.8) < plate.wipe_x(2.2) < plate.wipe_x(3.7))
            self.assertEqual(plate.wipe_x(2.1), plate.wipe_x(2.4))
            self.assertEqual(frame(2.1), frame(2.4))
            self.assertNotEqual(frame(1.2), frame(1.8))
            self.assertNotEqual(frame(2.4), frame(3.7))
            starts.append(frame(1.2))
        self.assertNotEqual(*starts)


if __name__ == "__main__":
    unittest.main()
