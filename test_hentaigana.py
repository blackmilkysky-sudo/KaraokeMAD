"""True Unicode hentaigana, font embedding, and preserved karaoke timings."""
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
import hentaigana_font as hf
from fontTools.ttLib import TTFont
import hashlib
import n3_model
import nico_renderer
import readings
import ruby_positions as rp
import workflow_state as ws
from qt_ui.pages import LyricsPage


SAMPLE = ("[ti:あの夜]\n[00:01.00]あの夜[00:02.00][00:02.50]きみと星を見た[00:04.00]\n"
          "[00:05.00]コーヒーだった[00:06.00]\n@Ruby1=夜,よる\n@Ruby2=星,ほし\n")
DISPLAY = "𛀂𛂙夜𛀣𛃉𛁷星𛄖見𛁞"


class HentaiganaTests(unittest.TestCase):
    def test_variant_candidates_and_timed_coordinates(self):
        import kana_variants as variants
        with TTFont(hf.PATH) as font:
            cmap = font.getBestCmap()
            for kana in mk._HENTAI:
                options = variants.candidates(kana)
                # Unicode aliases E-1 to archaic YE. Keep the old projection
                # compatible, but never offer YE as a new unambiguous variant.
                if kana == "え":
                    self.assertNotIn("𛀁", options)
                    self.assertEqual(options[0], "𛀏")
                else:
                    self.assertEqual(options[0], mk._HENTAI[kana])
                self.assertTrue(all(ord(glyph) in cmap for glyph in options))
        one, two = variants.candidates("か")[:2]
        raw = "[00:01.00]か[00:02.00]か[00:03.00]"
        result = variants.project_variants(raw, mk.HENTAI, {1: ("か", two)})
        self.assertEqual(result.raw, f"[00:01.00]{one}[00:02.00]{two}[00:03.00]")
        self.assertEqual(result.edges, mk.project(raw, mk.HENTAI).edges)
        self.assertEqual(variants.project_variants(raw, mk.HENTAI, {1: ("あ", two)}),
                         mk.project(raw, mk.HENTAI))

    def test_unicode_mapping_fallback_and_guards(self):
        for mode, expected in mk.HENTAI_A.items():
            draft = mk.set_mode(SAMPLE, mode)
            self.assertEqual(mk.mode_of(draft), mode)
            self.assertEqual(mk.set_mode(draft, ""), SAMPLE)
            self.assertEqual(karaoke.parse_lrc(draft)[0][0].text, expected + DISPLAY[1:])
            self.assertIn("[ti:あの夜]", mk.export_main(draft))
            self.assertEqual(mk.project("っんがだばぱきゃゔは\u309aゟ", mode).main,
                             "っんがだばぱきゃゔは\u309aゟ")
            self.assertFalse(hf.contains(mk.project("っんがだばぱきゃゔ", mode).main))
            self.assertEqual(mk.project("𛀄", mode).main, "𛀄")
        self.assertEqual(len(set(mk.HENTAI_A.values())), 4)
        self.assertEqual(len(mk._HENTAI), 47)
        self.assertEqual(mk.project("お[00:01.00]や", mk.HENTAI).raw, "𛀔[00:01.00]𛃝")

    def test_font_coverage_license_and_embedded_bytes(self):
        expected = "e1301406c49dffed801bc12f0bb6a148f90215d4cf7d3a7bb0831cd798f6345e"
        self.assertEqual(hashlib.sha256(hf.PATH.read_bytes()).hexdigest(), expected)
        with TTFont(hf.PATH) as font:
            cmap = font.getBestCmap()
            self.assertTrue(all(ord(c) in cmap for c in (*mk._HENTAI.values(), *mk.HENTAI_A.values())))
            self.assertNotIn(ord("星"), cmap)
        draft = mk.set_mode(SAMPLE, mk.HENTAI)
        ass, notes = karaoke.make_ass(draft, karaoke.Style(reading="both"))
        self.assertFalse(notes)
        font_lines = ass.split("[Fonts]\nfontname: ninjal_hentaigana.ttf\n", 1)[1].split("\n\n[Events]", 1)[0]
        data = "".join(font_lines.splitlines())
        actual = bytearray()
        for j in range(0, len(data), 4):
            cells = data[j:j+4]
            bits = sum((ord(c)-33) << (18-i*6) for i, c in enumerate(cells))
            actual.extend(bits.to_bytes(3, "big")[:len(cells)-1])
        self.assertEqual(hashlib.sha256(actual).hexdigest(), expected)
        self.assertTrue(any(line.lstrip("; ") == "TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION" for line in ass[:14000].splitlines()))
        self.assertNotIn("[Fonts]", karaoke.make_ass(SAMPLE)[0])
        self.assertIn(r"{\kf100}{\fnNINJAL Hentaigana}𛀂𛂙{\fn}夜{\k50}", ass.split("[Events]",1)[1])

    def test_ruby_romaji_timed_roundtrip_and_external_guard(self):
        source, count = lw.annotate(SAMPLE, "ja")
        self.assertEqual(count, 1)
        draft = mk.set_mode(source, mk.HENTAI)
        base = dual_ruby.build_dual_ruby(source)
        guide = dual_ruby.build_dual_ruby(draft)
        self.assertEqual(guide[0].main, DISPLAY)
        self.assertEqual([i.full_romaji for i in guide], [i.full_romaji for i in base])
        self.assertEqual([i.full_kana for i in guide], [i.full_kana for i in base])
        self.assertEqual(list(ass_ruby._anchors(guide[0], DISPLAY, [])), [(2, 3, "よる"), (6, 7, "ほし"), (8, 9, "み")])
        self.assertEqual([i.top_kana for i in guide[1].spans if i.is_gloss], ["coffee"])
        doc = auto_timing.parse_lrc_document(draft)
        without = auto_timing.parse_lrc_document(source)
        self.assertEqual(doc.lines, without.lines)
        self.assertEqual(mk.mode_of(auto_timing.render_lrc_document(doc)), mk.HENTAI)
        with self.assertRaisesRegex(ValueError, "AE 原生文字层尚不支持"):
            ae_lyrics.build_ae_timeline(draft)
        with self.assertRaisesRegex(ValueError, "外部 NicoKara"):
            n3_model._build_line_infos(draft, n3_model.default_config(), 0, 0)

    def test_ass_real_frames_pause_and_sweep(self):
        ass, _ = karaoke.make_ass(mk.set_mode(SAMPLE, mk.HENTAI), karaoke.Style(reading="both"))
        raw = karaoke.preview(ass, seconds=1.25, count=24)
        size = 960*540*3
        self.assertEqual(len(raw), 24*size)
        frames = [raw[i*size:(i+1)*size] for i in range(24)]
        self.assertEqual(frames[10], frames[13])
        self.assertNotEqual(frames[0], frames[5])
        self.assertNotEqual(frames[16], frames[22])


class HentaiganaWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_nico_explicit_font_and_real_pixels(self):
        cfg = n3_model.default_config()
        cfg.reading = "both"
        draft = mk.set_mode(SAMPLE, mk.HENTAI)
        comp = nico_renderer.NicoFrameCompositor(draft, cfg, width=960, height=540)
        frame = comp.render_overlay_rgba_bytes
        self.assertEqual(comp.lines[0].text, DISPLAY)
        self.assertEqual(frame(2.1), frame(2.4))
        self.assertNotEqual(frame(1.2), frame(1.8))
        self.assertNotEqual(frame(2.4), frame(3.7))
        from PySide6 import QtGui
        selected = QtGui.QFont("Meiryo UI")
        selected.setPixelSize(54)
        items, _ = comp._layout_chars("𛀂星𛀃", selected, None, 0)
        self.assertEqual([f.family() for _, _, f, _ in items], [hf.FAMILY, selected.family(), hf.FAMILY])
        for _, _, f, glyph in (items[0], items[-1]):
            self.assertTrue(QtGui.QFontMetricsF(f).inFontUcs4(ord(glyph)))
            outline = QtGui.QPainterPath()
            outline.addText(0, 0, f, glyph)
            self.assertGreater(outline.elementCount(), 200)

    def test_step_five_live_cached_preview_reopen_and_restore(self):
        from qt_ui.pages import NicoKaraPage
        with TemporaryDirectory() as tmp, patch("lyric_files.save_preferences"):
            src = Path(tmp) / "original.lrc"
            src.write_text(SAMPLE, encoding="utf-8")
            ctx = ws.ProjectContext()
            ctx.set_extra("lyrics_lang", "ja")
            p = LyricsPage(ctx, Mock())
            self.addCleanup(p.cleanup)
            p.open_file(src, silent=True)
            q = NicoKaraPage(ctx, Mock())
            self.addCleanup(q.cleanup)
            studio = q.karaoke

            def preview(expected):
                p.on_leave()
                q.on_enter()
                self.assertTrue(studio.lines.currentText().endswith(expected))
                self.assertEqual(studio.stage._compositor.lines[0].text, expected)
                return studio.stage._compositor.render_overlay_rgba_bytes(1.6)

            original = "あの夜きみと星を見た"
            before = preview(original)
            p.script_actions[mk.HENTAI].trigger()
            self.assertTrue(p.letters_menu.menuAction().isVisible())
            after = preview(DISPLAY)
            self.assertNotEqual(before, after)
            expected = nico_renderer.NicoFrameCompositor(mk.set_mode(SAMPLE, mk.HENTAI),
                        studio.nico_config(persist=False), width=1920, height=1080)
            self.assertEqual(after, expected.render_overlay_rgba_bytes(1.6))
            studio._rebuild_compositor()
            self.assertEqual(studio.stage._compositor.lines[0].text, DISPLAY)
            ass = Path(tmp) / "preview.ass"
            with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(ass), "")):
                studio.save(False)
            self.assertIn("𛀂𛂙", ass.read_text("utf-8-sig"))
            self.assertEqual(src.read_text("utf-8"), SAMPLE)
            p.undo_edit()
            self.assertEqual(preview(original), before)
            p.redo_edit()
            p.letter_actions["hentaigana-a"].trigger()
            preview("𛀄" + DISPLAY[1:])
            p.letter_actions[mk.HENTAI].trigger()
            for lang in ("auto", "ko", "en", "zh", "ja"):
                p.lang_combo.setCurrentIndex(p.lang_combo.findData(lang))
                self.assertEqual(p.letters_menu.menuAction().isVisible(), lang == "ja")
                self.assertEqual(p.script_export.isVisible(), lang == "ja")
                self.assertTrue(all(a.isVisible() == (lang == "ja") for a in p.script_actions.values()))
            saved = Path(tmp) / "saved.lrc"
            with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(saved), "")):
                p.save_file()
            self.assertIsNone(ctx.preview_script(saved))
            p.open_file(src, silent=True)
            preview(original)
            p.open_file(saved, silent=True)
            self.assertEqual(preview(DISPLAY), after)
            p.script_actions[""].trigger()
            preview(original)
            self.assertEqual(mk.mode_of(saved.read_text("utf-8-sig")), mk.HENTAI)
            ctx.bind_lyrics(src)
            self.assertIsNone(ctx.preview_script(saved))
            ctx.bind_lyrics(saved)
            self.assertIsNone(ctx.preview_script(saved))

    def test_existing_timing_workbench_saves_live_script_without_changing_tokens(self):
        from qt_ui.pages import TimingPage, NicoKaraPage
        with TemporaryDirectory() as tmp, patch("lyric_files.save_preferences"):
            src = Path(tmp) / "original.lrc"
            src.write_text(SAMPLE, encoding="utf-8")
            ctx = ws.ProjectContext()
            ctx.set_extra("lyrics_lang", "ja")
            p = LyricsPage(ctx, Mock())
            self.addCleanup(p.cleanup)
            p.open_file(src, silent=True)
            timing = TimingPage(ctx, Mock())
            self.addCleanup(timing.cleanup)
            timing.on_enter()
            t = timing.workbench
            original = auto_timing.render_lrc_document(t.doc)
            p.script_actions[mk.HENTAI].trigger()
            p.on_leave()
            timing.on_enter()
            saved = Path(tmp) / "timed.lrc"
            with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(saved), "")):
                self.assertEqual(t.save_timed_lrc(), saved)
            self.assertEqual(saved.read_text("utf-8"), mk.set_mode(original, mk.HENTAI))
            self.assertEqual(auto_timing.render_lrc_document(t.doc), saved.read_text("utf-8"))
            q = NicoKaraPage(ctx, Mock())
            self.addCleanup(q.cleanup)
            q.on_enter()
            self.assertEqual(q.karaoke.stage._compositor.lines[0].text, DISPLAY)
            p.on_enter()
            self.assertEqual(p.path, saved)
            p.script_actions[""].trigger()
            q.on_enter()
            self.assertEqual(q.karaoke.stage._compositor.lines[0].text, "あの夜きみと星を見た")
            # A later save from ④ must not destroy manual edits still pending in ③.
            p.edit.appendPlainText("@Ruby3=見,み")
            p.on_leave()
            again = Path(tmp) / "second.lrc"
            with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(again), "")):
                self.assertEqual(t.save_timed_lrc(), again)
            p.on_enter()
            self.assertIn("@Ruby3=見,み", p.edit.toPlainText())
            self.assertEqual(p.path, saved)

    def test_click_switch_letter_reopen_export(self):
        context = ws.ProjectContext()
        context.set_extra("lyrics_lang", "ja")
        page = LyricsPage(context, Mock())
        self.addCleanup(page.cleanup)
        page.edit.setPlainText(SAMPLE)
        page.script_actions[mk.HENTAI].trigger()
        self.assertEqual(page.dual_preview._rows[0].main, DISPLAY)
        page.letter_actions["hentaigana-a"].trigger()
        self.assertEqual(page.dual_preview._rows[0].main, "𛀄" + DISPLAY[1:])
        page.undo_edit()
        self.assertEqual(page.dual_preview._rows[0].main, DISPLAY)
        page.redo_edit()
        with TemporaryDirectory() as tmp:
            saved = Path(tmp) / "日本語.lrc"
            flat = Path(tmp) / "字形.lrc"
            with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(saved), "")):
                self.assertEqual(page.save_file(), saved)
            with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(flat), "")):
                page._export_main_script()
            with patch("lyric_files.save_preferences"):
                page.open_file(saved, silent=True)
            self.assertEqual(page.dual_preview._rows[0].main, "𛀄" + DISPLAY[1:])
            self.assertFalse(hf.contains(lyrics.read_text(saved)[0]))
            self.assertTrue(hf.contains(lyrics.read_text(flat)[0]))
            page.script_actions[""].trigger()
            self.assertEqual(page.edit.toPlainText(), SAMPLE)


if __name__ == "__main__":
    unittest.main()
