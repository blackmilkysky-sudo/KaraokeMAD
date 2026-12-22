"""Comprehensive automated tests for the 2026-12-15 Utatsumugi workflow & UX fixes:
1. Agent & song_runner mandatory human-review gate + shell CLI review preloading.
1-1. Unified single-page Qt ruby proofreading workbench (manual single/all editing, audio strip, listening/name findings).
1-2. Tab renamed to '注音' + opt-in '双注音同屏' toggle defaulting to Hiragana-only.
2 & 2-1. Timing workbench mutually exclusive '播放不暂停' / '自动播放下一句' + Premiere Pro Alt+Wheel zoom / Wheel pan.
3. Custom Cue (●) TTF font builder: fixed Tk dialog visibility + native Qt CueFontDialog end-to-end build.
4. Bottom-left icon-only ThemeModeButton (Follow System / Light / Dark, zero text) + ThemeManager mode support.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor"), str(ROOT / "audio_vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PIL import Image, ImageDraw
from PySide6 import QtCore, QtGui, QtWidgets

import auto_timing as at
import cue
import dual_ruby as dr
import proofing
import song_runner as sr
import workflow_state as ws
from qt_ui.cue_font_dialog import CueFontDialog
from qt_ui.lyrics_extras import RubyProofreadingWidget
from qt_ui.pages import LyricsPage
from qt_ui.shell import UtatsumugiWindow
from qt_ui.theme import THEME
from qt_ui.timing_editor import SyllableRibbonWorkbench, _SyllableRibbonCanvas
from qt_ui.widgets import ThemeModeButton

APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _make_wheel_event(
    pos: QtCore.QPointF,
    angle_delta: QtCore.QPoint,
    modifiers: QtCore.Qt.KeyboardModifier = QtCore.Qt.KeyboardModifier.NoModifier,
) -> QtGui.QWheelEvent:
    return QtGui.QWheelEvent(
        pos,
        pos,
        QtCore.QPoint(0, 0),
        angle_delta,
        QtCore.Qt.MouseButton.NoButton,
        modifiers,
        QtCore.Qt.ScrollPhase.NoScrollPhase,
        False,
    )


class TestWorkflowFixes(unittest.TestCase):
    def test_fallback_playback_alternates_files_and_retries_sharing_violation(self):
        from qt_ui import audio_player as audio
        sound = Mock(SND_FILENAME=1, SND_ASYNC=2, SND_PURGE=4)
        player = audio.SliceAuditionPlayer(backend="winsound")
        self.addCleanup(player.cleanup)
        pcm = bytes(4410 * 4)
        with patch.object(audio, "winsound", sound):
            self.assertTrue(player._play_pcm_bytes(pcm))
            self.assertTrue(player._play_pcm_bytes(pcm))
            self.assertTrue(player._play_pcm_bytes(pcm))
            paths = [c.args[0] for c in sound.PlaySound.call_args_list]
            self.assertNotEqual(paths[0], paths[1])
            self.assertEqual(paths[0], paths[2])
            real_open = Path.open
            attempts = []

            def busy_once(path, *args, **kwargs):
                attempts.append(path)
                if len(attempts) == 1:
                    busy = PermissionError()
                    busy.winerror = 32
                    raise busy
                return real_open(path, *args, **kwargs)

            with patch.object(Path, "open", busy_once):
                self.assertTrue(player._play_pcm_bytes(pcm))
            self.assertEqual(attempts, [Path(paths[1])] * 2)
            self.assertEqual(sound.PlaySound.call_count, 4)
            player.cleanup()
            self.assertTrue(all(not Path(p).exists() for p in paths))

    def test_timing_temp_failure_stops_and_explains_fallback(self):
        from qt_ui import audio_player as audio
        wb = SyllableRibbonWorkbench(context=ws.ProjectContext(), shell=Mock())
        self.addCleanup(wb.cleanup)
        wb.audio_path = __file__
        with patch.object(audio, "winsound", Mock(SND_PURGE=4)), \
                patch.object(wb._player, "_get_cached_pcm", return_value=audio.np.zeros((44100, 2), dtype="<i2")), \
                patch.object(audio.tempfile, "mkstemp", side_effect=PermissionError("blocked")):
            wb.toggle_play_line()
            self.assertFalse(wb._play_timer.isActive())
            self.assertIn("临时", wb.shell.toast.call_args.args[1])

    def test_continuous_slow_track_switch_ignores_previous_duration(self):
        from qt_ui import audio_player as audio
        silent = Mock(SND_FILENAME=1, SND_ASYNC=2, SND_PURGE=4)
        with tempfile.TemporaryDirectory() as tmp, patch.object(audio, "winsound", silent):
            player = audio.SliceAuditionPlayer()
            try:
                for length in (1, 4):
                    path = Path(tmp)/f"{length}.wav"
                    subprocess.run([audio.audio_tools.FFMPEG, "-loglevel", "error", "-f", "lavfi",
                                    "-i", f"sine=duration={length}", str(path)], check=True)
                player.preload(Path(tmp)/"1.wav")
                self.assertTrue(player.play_window(path, 0.5, None, speed=0.75))
                self.assertAlmostEqual(player._end_sec, 4.0, delta=.04)
                self.assertTrue(player.play_window(path, 0.5, 2.5, speed=0.75))
                self.assertAlmostEqual(player._end_sec, 2.5, delta=.04)
            finally:
                player.cleanup()

    def test_preload_cleanup_discards_superseded_requests(self):
        import threading
        from qt_ui.audio_player import SliceAuditionPlayer
        player = SliceAuditionPlayer()
        started, release = threading.Event(), threading.Event()
        pending = Mock()
        player.load_async(lambda: (started.set(), release.wait(3)))
        self.assertTrue(started.wait(2))
        player.load_async(pending)
        player.load_async(lambda: None)
        release.set()
        player.cleanup()
        player.load_async(pending)
        pending.assert_not_called()
        self.assertEqual(player.duration_sec, 0)

    def test_joint_release_and_review(self):
        import numpy as np
        from qt_ui.timing_review import collect_timing_issues
        samples = np.full(16000 * 5, .2, dtype=np.float32)
        samples[48000:51200] = 0
        for second, manual in [(3.5, False), (2.0, False), (3.5, True)]:
            last = at.TimedToken("あ", 0, .8)
            first = at.TimedToken("い", 1, second, manual=manual, confidence=.4)
            doc = at.TimedDocument([at.TimedLine(0, "あ", [last]),
                                    at.TimedLine(1, "いう", [first, at.TimedToken("う", second, 4)])])
            at._refine_vocal_tails(doc, samples)
            if second == 3.5 and not manual:
                self.assertEqual((last.end, first.start), (3, 3.2))
            else:
                self.assertEqual((last.end, first.start), (.8, 1))
            self.assertEqual(any(i["code"] == "boundary_hint" for i in collect_timing_issues(doc)),
                             second == 2.0)

    def test_crossed_nasal_onset_requires_pause_and_editable_pair(self):
        import numpy as np
        for skip in ("", "manual", "anchor", "continuous", "other", "short"):
            samples = np.full(16000 * 4, .2, dtype=np.float32)
            if skip != "continuous":
                samples[32000:34560] = 0
            last = at.TimedToken("ぐ", 1., 1.15, confidence=.4)
            first = at.TimedToken("そ", .95, 2.16)
            second = at.TimedToken("ん" if skip != "other" else "ら", 2.16,
                                   2.36 if skip == "short" else 2.8, manual=skip == "manual")
            line = at.TimedLine(1, "", [first, second, at.TimedToken("な", second.end, 3.)],
                                anchor_start=.95 if skip == "anchor" else None)
            at._refine_vocal_tails(at.TimedDocument([at.TimedLine(0, "", [last]), line]), samples)
            self.assertEqual((last.end, first.start, first.end, second.start),
                             (1.15, .95, 2.16, 2.16) if skip else (2., 2.16, 2.48, 2.48))
            self.assertEqual(bool(second.boundary_hint), not skip)

    def test_unaligned_next_line_cannot_be_absorbed_as_vocal_tail(self):
        import numpy as np
        samples = np.full(16000 * 4, .2, dtype=np.float32)
        samples[32000:] = 0
        last = at.TimedToken("よ", 0, 1.)
        doc = at.TimedDocument([at.TimedLine(0, "", [last]),
                                at.TimedLine(1, "", [at.TimedToken("Wow", None, None)])])
        at._refine_vocal_tails(doc, samples)
        self.assertEqual(last.end, 1.)
        self.assertIn("起点未知", last.boundary_hint)

    def test_joint_release_keeps_room_for_two_kana(self):
        import numpy as np
        samples = np.full(16000 * 5, .2, dtype=np.float32)
        samples[48000:51200] = 0
        for second, expected in [(3.65, 3.2), (3.35, 1)]:
            first = at.TimedToken("震", 1, second, kana="ふる", confidence=.39)
            doc = at.TimedDocument([at.TimedLine(0, "あ", [at.TimedToken("あ", 0, .85)]),
                                    at.TimedLine(1, "震え", [first, at.TimedToken("え", second, 4)])])
            at._refine_vocal_tails(doc, samples)
            self.assertEqual(first.start, expected)
            self.assertEqual(first.end, second)

    def test_inner_dip_no_shift_of_manual_or_uncertain_edges(self):
        import numpy as np
        for strength, manual in ((.01, False), (.1, False), (.01, True)):
            rms = np.full(50, .2)
            rms[11:13] = strength
            left = at.TimedToken("き", 0., .46, manual=manual)
            right = at.TimedToken("抜", .46, .64, kana="ぬ", confidence=.4)
            at._review_inner_boundaries(at.TimedLine(0, "", [left, right]), rms, .01)
            self.assertEqual(right.start, .23 if strength == .01 and not manual else .46)
            self.assertEqual(left.end, right.start)
            self.assertEqual(bool(right.boundary_hint), strength == .1)

    def test_ctc_refines_both_separated_lead_names_only(self):
        import numpy as np
        samples = np.zeros(64000, dtype=np.float32)
        samples[:32000] = .2
        with patch.object(at.singing, 'decode', return_value=samples), \
             patch.object(at.singing, 'recognise', return_value=[[(0., 'あ', .9)]]):
            for name, expected in [('vocals.wav', 2.), ('Lead_Vocals.wav', 2.),
                                   ('backing_vocals.wav', .24), ('mix.wav', .24)]:
                with self.subTest(name=name):
                    result = at.auto_align_ctc('あ', name)
                    self.assertEqual(result.lines[0].end_sec, expected)

    def test_vocal_tail_release_and_overlap_limits(self):
        import numpy as np
        audio = np.zeros(64000, dtype=np.float32)
        audio[:32000] = .2
        audio[16000:16640] = 0  # short dip within the note
        audio[32000:] = .003  # residual room noise
        for end, following, manual, expected in (
            (.45, 3, False, 2), (.45, 1.5, False, .45),
            (.45, 3, True, .45), (1.6, 1.5, False, 1.5),
            (1.6, 1.5, True, 1.6), (2.4, 3, False, 2.4),
        ):
            tok = at.TimedToken("あ", 0, end, manual=manual)
            doc = at.TimedDocument([at.TimedLine(0, "あ", [tok]),
                                    at.TimedLine(1, "い", [at.TimedToken("い", following, 3.5)])])
            at._refine_vocal_tails(doc, audio)
            self.assertEqual(tok.end, expected)

    # ------------------------------------------------------------------ Item 4: Theme mode & icon-only button
    def test_theme_mode_and_icon_only_button(self) -> None:
        orig_mode = THEME.mode
        try:
            with patch("qt_ui.theme._save_theme_mode"):
                win = UtatsumugiWindow(initial_step="project")
                self.assertTrue(hasattr(win, "theme_btn"))
                self.assertIsInstance(win.theme_btn, ThemeModeButton)
                self.assertFalse(hasattr(win, "dark_switch"))
                # Zero visible text on any theme button
                for mode, btn in win.theme_btn._buttons.items():
                    self.assertEqual(btn.text(), "")
                    self.assertTrue(bool(btn.toolTip()))
                # Click light -> dark -> system
                win.theme_btn._buttons["light"].click()
                self.assertEqual(THEME.mode, "light")
                self.assertFalse(THEME.tokens.is_dark)
                win.theme_btn._buttons["dark"].click()
                self.assertEqual(THEME.mode, "dark")
                self.assertTrue(THEME.tokens.is_dark)
                win.theme_btn._buttons["system"].click()
                self.assertEqual(THEME.mode, "system")
                win.close()
        finally:
            with patch("qt_ui.theme._save_theme_mode"):
                THEME.set_mode(orig_mode, persist=False)

    # ------------------------------------------------------------------ Item 3: Custom Cue Font (Qt + Tk)
    def test_cue_font_dialog_builds_ttf_and_preview(self) -> None:
        win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        base_font = next(
            (win_fonts / name for name in ("arial.ttf", "tahoma.ttf", "segoeui.ttf", "calibri.ttf") if (win_fonts / name).is_file()),
            None,
        )
        if base_font is None:
            ttf_list = sorted(win_fonts.glob("*.ttf")) if win_fonts.is_dir() else []
            base_font = ttf_list[0] if ttf_list else None
        self.assertIsNotNone(base_font, "Expected at least one static TTF in Windows Fonts for test")

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            img_path = td / "star.png"
            im = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            draw = ImageDraw.Draw(im)
            draw.ellipse((10, 10, 54, 54), fill=(20, 40, 80, 255))
            im.save(img_path)

            ctx = ws.ProjectContext()
            ctx.project_dir = td
            shell = Mock()
            dlg = CueFontDialog(ctx=ctx, shell=shell)
            dlg.f_font.set_path(str(base_font))
            dlg.f_img.set_path(str(img_path))
            self.assertFalse(dlg.preview_lbl.pixmap().isNull())

            out_ttf = td / "custom_cue.ttf"
            with patch.object(QtWidgets.QFileDialog, "getSaveFileName", return_value=(str(out_ttf), "TrueType 字体 (*.ttf)")):
                dlg._build_font()

            self.assertTrue(out_ttf.is_file())
            self.assertTrue(dlg.generated_family.startswith("Utatsumugi Cue "))
            self.assertEqual(ctx.cue_font_file, str(out_ttf.resolve()))
            dlg.close()

    # ------------------------------------------------------------------ Item 2 & 2-1: Timing PR Wheel & Playback Modes
    def test_timing_pr_wheel_pan_and_alt_zoom(self) -> None:
        canvas = _SyllableRibbonCanvas()
        canvas.resize(800, 240)
        doc = at.parse_lrc_document("[00:10.00]夢[00:10.50]見[00:11.00]鳥[00:12.00]\n")
        canvas.set_line(doc.lines[0], 0)
        canvas.waveform = {"duration_sec": 60.0, "bins_per_sec": 50, "peaks": [0.1] * 3000}

        s0, e0 = canvas.view_start, canvas.view_end
        span0 = e0 - s0

        # Plain wheel DOWN -> pan later/right, span unchanged
        canvas.wheelEvent(_make_wheel_event(QtCore.QPointF(400, 120), QtCore.QPoint(0, -120)))
        self.assertGreater(canvas.view_start, s0)
        self.assertAlmostEqual(canvas.view_end - canvas.view_start, span0, places=4)

        # Plain wheel UP -> pan earlier/left, span unchanged
        s1 = canvas.view_start
        canvas.wheelEvent(_make_wheel_event(QtCore.QPointF(400, 120), QtCore.QPoint(0, 120)))
        self.assertLess(canvas.view_start, s1)
        self.assertAlmostEqual(canvas.view_end - canvas.view_start, span0, places=4)

        # Alt + wheel UP (including Windows x-axis swap!) -> zoom IN (span shrinks)
        span_before = canvas.view_end - canvas.view_start
        canvas.wheelEvent(
            _make_wheel_event(
                QtCore.QPointF(400, 120),
                QtCore.QPoint(120, 0),
                QtCore.Qt.KeyboardModifier.AltModifier,
            )
        )
        span_after_in = canvas.view_end - canvas.view_start
        self.assertLess(span_after_in, span_before)

        # Alt + wheel DOWN -> zoom OUT (span grows)
        canvas.wheelEvent(
            _make_wheel_event(
                QtCore.QPointF(400, 120),
                QtCore.QPoint(0, -120),
                QtCore.Qt.KeyboardModifier.AltModifier,
            )
        )
        self.assertGreater(canvas.view_end - canvas.view_start, span_after_in)

    def test_monitor_dissolve_composites_both_cached_layers(self):
        from qt_ui.mad_editor import QtMadEditorWidget
        editor = QtMadEditorWidget()
        self.addCleanup(editor.close)
        editor._decoder.stop()
        editor.monitor_lbl.resize(640, 360)
        editor.session.project["fps"] = {"num": 24, "den": 1}
        editor.session.project["media"]["videos"] = [dict(path="left"), dict(path="right")]
        for i in range(2):
            editor.session.video_clips.append(dict(id=str(i), shot=str(i), source=i, start=i*48,
                                                   frame=0, length=48, effect="cut", speed=1.,
                                                   transition_in=8 if i else 0))
        editor.playhead_frame = 51
        frames = [QtGui.QPixmap(160, 90) for _ in range(2)]
        for pm, color in zip(frames, ("red", "blue")):
            pm.fill(QtGui.QColor(color))
        with patch.object(editor._decoder, "get_cached", side_effect=frames):
            editor._render_monitor()
        pixel = editor.monitor_lbl.pixmap().toImage().pixelColor(300, 180)
        self.assertAlmostEqual(pixel.blue(), 255 * 4 / 9, delta=2)
        self.assertAlmostEqual(pixel.red(), 255 * 5 / 9, delta=2)
        self.assertEqual(frames[0].toImage().pixelColor(10, 10), QtGui.QColor("red"))

    def test_monitor_late_decode_keeps_layers_together_only_during_play(self):
        from qt_ui.mad_editor import QtMadEditorWidget
        editor = QtMadEditorWidget()
        self.addCleanup(editor.close)
        editor._decoder.stop()
        editor.monitor_lbl.resize(640, 360)
        editor.session.project["fps"] = {"num": 24, "den": 1}
        editor.session.project["media"]["videos"] = [dict(path="left"), dict(path="right")]
        for i in range(2):
            editor.session.video_clips.append(dict(id=str(i), shot=str(i), source=i, start=i*48,
                                                   frame=0, length=48, effect="cut", speed=1.,
                                                   transition_in=8 if i else 0))
        editor.playhead_frame = 50
        editor._play_timer.start()
        with patch.object(editor._decoder, "request") as request:
            editor._render_monitor()
            batch, missing = request.call_args.args
            self.assertEqual(len(missing), 2)
            editor.playhead_frame = 51
            editor._render_monitor()
            images = {key: Image.new("RGB", (160, 90), col)
                      for key, col in zip(batch[2], ["red", "blue"])}
            editor._on_frames_ready(batch, images)
            pixel = editor.monitor_lbl.pixmap().toImage().pixelColor(300, 180)
            self.assertAlmostEqual(pixel.blue(), 255 * 4 / 9, delta=2)
            editor.stop_play()
            editor._render_monitor()
            editor._on_frames_ready(batch, images)
            self.assertTrue(editor.monitor_lbl.pixmap().isNull())
            editor.playhead_frame = 110
            editor._render_monitor()
            self.assertIsNone(editor._monitor_batch)

    def test_monitor_effects_keep_source_pixmap(self):
        from qt_ui.mad_editor import _preview_effects
        pm = QtGui.QPixmap(80, 40)
        pm.fill(QtGui.QColor("red"))
        clip = dict(length=24, scale=50, opacity=.5)
        image = _preview_effects(pm, clip, 0, 24).toImage()
        self.assertEqual(image.pixelColor(1, 1).red(), 0)
        self.assertAlmostEqual(image.pixelColor(40, 20).red(), 128, delta=2)
        self.assertEqual(pm.toImage().pixelColor(1, 1).red(), 255)
        flash = _preview_effects(pm, dict(clip, effect="flash"), 5, 24).toImage()
        self.assertEqual(flash.pixelColor(1, 1).red(), 0)
        self.assertAlmostEqual(flash.pixelColor(40, 20).red(), 128, delta=2)
        for effect, frame, color in (("fade_in", 0, "black"), ("flash", 0, "white"), ("fade_out", 23, "black")):
            image = _preview_effects(pm, dict(length=24, effect=effect), frame, 24).toImage()
            self.assertEqual(image.pixelColor(40, 20), QtGui.QColor(color))

    def test_japanese_drafts_group_latin_words_before_alignment(self):
        for source, word in [('準備ＯＫ！', 'ＯＫ'), ('Ah 空高く', 'Ah'),
                             ('君のGameへ', 'Game'), ('[00:12.00]あのDayから[00:15.00]', 'Day')]:
            with self.subTest(source=source):
                line = at.parse_lrc_document(source, lang='ja').lines[0]
                self.assertIn((word, ''), [(t.text, t.kana) for t in line.tokens])
                self.assertTrue(any(t.kana for t in line.tokens))
                self.assertEqual(line.plain, source.replace('[00:12.00]', '').replace('[00:15.00]', ''))
        line = at.parse_lrc_document('Ah 空高く', lang='ja').lines[0]
        self.assertEqual(line.tokens[2].kana, 'そら')

    def test_mixed_japanese_latin_timed_word_roundtrip(self):
        src = "[01:09.96]準[01:10.42]備[01:10.60]ＯＫ！[01:10.68]\n[01:15.31]Ah [01:16.63]彼[01:17.24]方[01:17.63]\n"
        doc = at.parse_lrc_document(src, lang="ja")
        self.assertEqual(at.render_lrc_document(doc), src)
        words = [(t.text, t.start, t.end) for l in doc.lines for t in l.tokens if t.start is not None]
        self.assertIn(("ＯＫ", 70.6, 70.68), words)
        self.assertIn(("Ah", 75.31, 76.63), words)
        separate = at.parse_lrc_document("[00:01.00]O[00:01.20]K[00:01.50]", lang="ja")
        self.assertEqual([t.start for t in separate.lines[0].tokens], [1., 1.2])

    def test_neighbor_click_preserves_token_and_playback(self):
        wb = SyllableRibbonWorkbench(context=ws.ProjectContext(), shell=Mock())
        self.addCleanup(wb.cleanup)
        wb.doc = at.parse_lrc_document(
            "[00:02.00]あ[00:02.50]い[00:03.00]う[00:03.50]\n"
            "[00:04.00]え[00:04.50]お[00:05.00]\n"
        )
        wb._refresh_line_list()
        wb.select_line(1)
        wb.ribbon.view_start, wb.ribbon.view_end = 2.4, 5.7
        wb._step_line(-1)
        self.assertEqual(wb.current_line_idx, 0)
        self.assertEqual((wb.ribbon.view_start, wb.ribbon.view_end), (2.4, 5.7))
        self.assertEqual(wb.ribbon.playhead_sec, 4.0)
        wb.audio_path = "dummy.wav"
        wb.ribbon.resize(900, 220)
        for mode in ("paused", "single", "auto_next", "continuous"):
            with (self.subTest(mode=mode),
                  patch("workflow_state.load_app_settings", return_value={"timing_neighbor_seek": True}),
                  patch.object(wb._player, "play_window", return_value=True) as play):
                wb.select_line(1)
                wb.sw_auto_next.setChecked(mode == "auto_next", animate=False)
                wb.sw_continuous.setChecked(mode == "continuous", animate=False)
                if mode != "paused":
                    wb.toggle_play_line()
                play.reset_mock()
                wb.ribbon.view_start = 1.0
                old_view = wb.ribbon.view_start, wb.ribbon.view_end
                pos = QtCore.QPointF(wb.ribbon._sec_to_x(2.75), wb.ribbon.RIBBON_Y + 40)
                left = QtCore.Qt.MouseButton.LeftButton
                wb.ribbon.mousePressEvent(QtGui.QMouseEvent(
                    QtCore.QEvent.Type.MouseButtonPress, pos, pos, left, left,
                    QtCore.Qt.KeyboardModifier.NoModifier))
                self.assertEqual((wb.current_line_idx, wb.ribbon.selected_idx), (0, 1))
                self.assertEqual(wb.ribbon.playhead_sec, 2.5)
                self.assertEqual((wb.ribbon.view_start, wb.ribbon.view_end), old_view)
                self.assertEqual(wb._play_timer.isActive(), mode != "paused")
                if mode == "paused":
                    play.assert_not_called()
                else:
                    self.assertEqual(wb._play_mode, mode)
                    self.assertEqual(play.call_args.args[1], 2.5)
                    self.assertEqual(play.call_args.args[2] is None, mode == "continuous")

    def test_auto_next_stops_before_untimed_tail(self):
        wb = SyllableRibbonWorkbench(context=ws.ProjectContext(), shell=Mock())
        self.addCleanup(wb.cleanup)
        wb.doc = at.parse_lrc_document("[00:05.00]空[00:06.00]\n[00:09.00]光[00:10.00]")
        blank = at.TimedLine(1, "", [at.TimedToken("未", None, None)])
        wb.doc.lines.insert(1, blank)
        wb.doc.lines.append(at.TimedLine(3, "", [at.TimedToken("尾", None, None)]))
        wb._refresh_line_list()
        wb.select_line(0)
        wb.audio_path = "dummy.wav"
        wb.sw_auto_next.setChecked(True, animate=False)
        with patch.object(wb._player, "play_window", return_value=True) as play:
            wb.toggle_play_line()
            wb._on_play_tick()
            self.assertEqual(wb.current_line_idx, 2)
            wb._on_play_tick()
            self.assertEqual(wb.current_line_idx, 2)
            self.assertFalse(wb._play_timer.isActive())
            self.assertEqual(play.call_count, 2)

    def test_continuous_pause_between_ticks_and_final_position(self):
        wb = SyllableRibbonWorkbench(context=ws.ProjectContext(), shell=Mock())
        self.addCleanup(wb.cleanup)
        wb.doc = at.parse_lrc_document("[00:05.00]空[00:06.00]")
        wb._refresh_line_list()
        wb.select_line(0)
        wb.audio_path = "dummy.wav"
        wb.sw_continuous.setChecked(True, animate=False)
        with patch.object(wb._player, "play_window", return_value=True) as play, \
                patch.object(wb._player, "current_time", return_value=5.024) as position:
            wb.toggle_play_line()
            wb.toggle_play_line()
            self.assertAlmostEqual(wb.ribbon.playhead_sec, 5.024)
            wb.toggle_play_line()
            self.assertEqual(play.call_args.args, ("dummy.wav", 5.024, None))
            position.return_value = 8.333
            wb._player._audio_duration = 8.333
            wb._on_play_tick()
            self.assertFalse(wb._play_timer.isActive())
            self.assertAlmostEqual(wb.ribbon.playhead_sec, 8.333)
            wb.toggle_play_line()
            self.assertEqual(play.call_args.args, ("dummy.wav", 0.0, None))

    def test_enable_continuous_during_playback(self):
        wb = SyllableRibbonWorkbench(context=ws.ProjectContext(), shell=Mock())
        self.addCleanup(wb.cleanup)
        wb.doc = at.parse_lrc_document("[00:05.00]空[00:06.00]")
        wb._refresh_line_list()
        wb.select_line(0)
        wb.audio_path = "dummy.wav"
        with patch.object(wb._player, "play_window", return_value=True) as play, patch.object(
            wb._player, "current_time", return_value=5.3
        ):
            wb.toggle_play_line()
            self.assertIsNotNone(play.call_args.args[2])
            wb.sw_continuous.setChecked(True, animate=False)
            self.assertEqual(play.call_args.args, ("dummy.wav", 5.3, None))
            wb.speed_combo.setCurrentIndex(wb.speed_combo.findData(0.75))
            play.assert_called_with("dummy.wav", 5.3, None, speed=0.75)
            self.assertEqual(wb._play_mode, "continuous")
            self.assertIsNone(wb._play_stop_sec)
            self.assertTrue(wb._play_timer.isActive())

    def test_timing_mutually_exclusive_playback_modes(self) -> None:
        ctx = ws.ProjectContext()
        wb = SyllableRibbonWorkbench(context=ctx, shell=Mock())
        wb.doc = at.parse_lrc_document(
            "[00:05.00]空[00:05.50]へ[00:06.00]\n"
            "[00:20.00]星[00:20.50]が[00:21.00]\n"
        )
        wb._refresh_line_list()
        wb.select_line(0)
        wb.audio_path = "dummy.wav"

        # Default: both off
        self.assertFalse(wb.sw_continuous.isChecked())
        self.assertFalse(wb.sw_auto_next.isChecked())

        # Mutual exclusion
        wb.sw_continuous.setChecked(True, animate=False)
        self.assertTrue(wb.sw_continuous.isChecked())
        self.assertFalse(wb.sw_auto_next.isChecked())

        wb.sw_auto_next.setChecked(True, animate=False)
        self.assertTrue(wb.sw_auto_next.isChecked())
        self.assertFalse(wb.sw_continuous.isChecked())

        wb.sw_continuous.setChecked(True, animate=False)
        self.assertTrue(wb.sw_continuous.isChecked())
        self.assertFalse(wb.sw_auto_next.isChecked())

        # Verify auto_next jumps straight over the 14s accompaniment gap (06.00 -> 20.00)
        wb.sw_auto_next.setChecked(True, animate=False)
        played_calls: list[tuple[float, float | None]] = []

        def _fake_play(_path, s, e=None, speed=1.0):
            played_calls.append((s, e))
            wb._player._playing = True
            wb._player._start_sec = s
            wb._player._end_sec = e if e is not None else 60.0
            return True

        with patch.object(wb._player, "play_window", side_effect=_fake_play):
            wb._start_playback_for_current_mode(from_line_start=True)
            self.assertEqual(wb.current_line_idx, 0)
            self.assertAlmostEqual(played_calls[-1][0], 4.92, places=2)
            # Simulate reaching end of line 0
            wb._player._playing = False
            wb._on_play_tick()
            self.assertEqual(wb.current_line_idx, 1)
            self.assertAlmostEqual(played_calls[-1][0], 19.92, places=2)

        # Verify continuous mode advances active line without stopping playback
        wb.stop_play()
        wb.select_line(0)
        wb.sw_continuous.setChecked(True, animate=False)
        with patch.object(wb._player, "play_window", side_effect=_fake_play), patch.object(
            wb._player, "current_time", return_value=20.25
        ):
            wb._start_playback_for_current_mode(from_line_start=True)
            self.assertIsNone(played_calls[-1][1])  # Plays continuously without line cut-off
            wb._player._playing = True
            wb._on_play_tick()
            self.assertEqual(wb.current_line_idx, 1)
            self.assertTrue(wb._play_timer.isActive())
        wb.cleanup()

    # ------------------------------------------------------------------ Item 1, 1-1, 1-2: Unified Qt Ruby Proofreading
    def test_lyrics_page_scheme_a_hiragana_default_inline_edit_and_findings(self) -> None:
        ctx = ws.ProjectContext()
        shell = Mock()
        page = LyricsPage(ctx, shell)

        # 1-2: Tab renamed to '注音', dual ruby defaults to OFF (Hiragana-only)
        self.assertEqual(page.right_tabs.tabText(0), "注音")
        self.assertFalse(page.dual_preview.sw_dual_ruby.isChecked())

        # 1-1: High-frequency proofing buttons directly exposed in front window
        btn_texts = {b.text() for b in page.findChildren(QtWidgets.QPushButton)}
        self.assertIn("自动注音", btn_texts)
        self.assertIn("听音校对", btn_texts)
        self.assertIn("联网查人名", btn_texts)

        sample = "[00:05.00]恋[00:05.80]の[00:06.20]空[00:07.00]\n[00:15.00]恋[00:15.80]する[00:16.80]\n"
        page.edit.setPlainText(sample)
        page._recheck_layout()
        self.assertEqual(len(page.dual_preview._rows), 2)

        # Default Hiragana-only card height is 54px; toggling Dual-Ruby expands to 74px and stays on tab 0
        self.assertEqual(page.dual_preview._cards[1].height(), 54)
        page.dual_preview.sw_dual_ruby.setChecked(True, animate=False)
        self.assertEqual(page.right_tabs.currentIndex(), 0)
        self.assertEqual(page.dual_preview._cards[1].height(), 74)
        page.dual_preview.sw_dual_ruby.setChecked(False, animate=False)
        self.assertEqual(page.dual_preview._cards[1].height(), 54)

        # Test auto-annotate button works (regression test for broken lyrics_mod.annotate!)
        page._annotate("kana")
        self.assertIn("@Ruby", page.edit.toPlainText())

        # Manual single-occurrence edit on row 2 '恋' -> leaves row 1 '恋' intact!
        dl2 = page.dual_preview._rows[1]
        sp2 = next(s for s in dl2.spans if s.surface == "恋")
        page.dual_preview._on_span_clicked(dl2, sp2)
        page.dual_preview.reading_edit.setText("れん")
        page.dual_preview.apply_single_edit()
        rebuilt = dr.build_dual_ruby(page.edit.toPlainText())
        row1_koi = next(s for s in rebuilt[0].spans if s.surface == "恋")
        row2_koi = next(s for s in rebuilt[1].spans if s.surface == "恋")
        self.assertEqual(row1_koi.top_kana, "こい")
        self.assertEqual(row2_koi.top_kana, "れん")

        # Merge listening finding -> queue bar becomes visible, candidate & adopt work
        finding = proofing.Finding(key=(1, 2, "空"), note="00:06.2 听音待核对 · から", kana="から")
        pending_n = page.dual_preview.merge_findings([finding], "听音", audio_times={(1, 2, "空"): 6.2})
        self.assertGreaterEqual(pending_n, 1)
        self.assertTrue(page.dual_preview.queue_frame.isVisibleTo(page.dual_preview) or not page.dual_preview.queue_frame.isHidden())
        self.assertTrue(page.dual_preview.btn_adopt.isVisibleTo(page.dual_preview) or not page.dual_preview.btn_adopt.isHidden())
        page.dual_preview._adopt_candidate()
        rebuilt2 = dr.build_dual_ruby(page.edit.toPlainText())
        row1_sora = next(s for s in rebuilt2[0].spans if s.surface == "空")
        self.assertEqual(row1_sora.top_kana, "から")
        page.cleanup()

    def test_lyrics_editor_drop_whole_line_audition_progress_and_light_tooltip(self) -> None:
        import engine
        from qt_ui.widgets import InfoHint

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lrc = root / "drop_demo.lrc"
            lrc.write_text("[00:00.40]夢[00:00.80]見[00:01.20]鳥[00:01.80]\n[00:02.00]空[00:02.50]へ[00:02.90]\n", encoding="utf-8")
            wav = root / "demo.wav"
            engine.media(["-f", "lavfi", "-i", "sine=frequency=440:duration=3.2", wav])

            ctx = ws.ProjectContext()
            shell = Mock()
            page = LyricsPage(ctx, shell)

            # 1. Drag & drop lyric file AND audio file directly onto 编辑稿
            page._on_editor_files_dropped([str(lrc), str(wav)])
            self.assertEqual(page.path, lrc.resolve())
            self.assertIn("夢", page.edit.toPlainText())
            self.assertEqual(page.dual_preview.audio_path, str(wav.resolve()))

            # 2. Wait briefly for background _audio_meta_ready signal -> duration & slider enabled!
            import time
            deadline = time.monotonic() + 8.0
            while page.dual_preview._audio_dur <= 0.1 and time.monotonic() < deadline:
                APP.processEvents()
                time.sleep(0.02)
            self.assertGreater(page.dual_preview._audio_dur, 2.5)
            self.assertTrue(page.dual_preview.audio_slider.isEnabled())
            self.assertIn("/ 00:03", page.dual_preview.audio_time_lbl.text())

            # 3. Clicking blank area of row 2 selects the whole line & enables '试听本句'
            dl2 = page.dual_preview._rows[1]
            page.dual_preview._on_row_selected(dl2)
            self.assertIs(page.dual_preview._selected_line, dl2)
            self.assertIsNone(page.dual_preview._selected_span)
            self.assertTrue(page.dual_preview.btn_word_play.isEnabled())
            self.assertIn("试听本句", page.dual_preview.btn_word_play.text())

            # Playing whole selected line updates progress slider during playback tick
            played = []

            def _fake_play(_path, s, e=None, speed=1.0):
                played.append((s, e))
                page.dual_preview._player._playing = True
                page.dual_preview._player._start_sec = s
                page.dual_preview._player._end_sec = e if e is not None else 3.2
                return True

            with patch.object(page.dual_preview._player, "play_window", side_effect=_fake_play), patch.object(
                page.dual_preview._player, "current_time", return_value=2.4
            ):
                page.dual_preview.play_selected_word()
                self.assertEqual(len(played), 1)
                self.assertAlmostEqual(played[0][0], 1.85, places=2)
                page.dual_preview._on_play_tick()
                self.assertEqual(page.dual_preview.audio_slider.value(), 24)
            page.dual_preview.stop_play()

            # 4. Light-mode InfoHint stylesheet is strictly scoped (#InfoHint) and QToolTip is light
            orig_mode = THEME.mode
            try:
                with patch("qt_ui.theme._save_theme_mode"):
                    THEME.set_mode("light", persist=False)
                    THEME.apply_to_app()
                    hint = InfoHint("测试提示")
                    self.assertIn("#InfoHint", hint.styleSheet())
                    tip_bg = QtWidgets.QToolTip.palette().color(QtGui.QPalette.ColorRole.ToolTipBase)
                    self.assertGreater(tip_bg.lightness(), 230)
                    self.assertIn("#FBFDFF", APP.styleSheet())
            finally:
                with patch("qt_ui.theme._save_theme_mode"):
                    THEME.set_mode(orig_mode, persist=False)
            page.cleanup()

    # ------------------------------------------------------------------ Item 1: Mandatory Human Review Gate & Shell CLI
    def test_song_runner_human_review_gate_and_proof_cli_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "song_gate"
            root.mkdir()
            orig = root / "song.wav"
            orig.write_bytes(b"WAV")
            lyr = root / "lyrics.txt"
            lyr.write_text("空門蒼の恋\n", encoding="utf-8")

            # 1. proof_cli emits manual_review_required + gui_command
            p = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "proof_cli.py"), str(lyr)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            pdata = json.loads(p.stdout)
            self.assertTrue(pdata["manual_review_required"])
            self.assertEqual(pdata["next_action"], "STOP_AND_ASK_USER")
            self.assertIn("--step lyrics", pdata["gui_command"])

            # 2. song_runner with require_review=True pauses after auto_timing before ASS
            def _mock_timing(l_path, a_path, out_lrc, out_iss, prog):
                out_lrc.parent.mkdir(parents=True, exist_ok=True)
                out_lrc.write_text("[00:01.00]空[00:01.50]門[00:02.00]蒼[00:03.00]\n", encoding="utf-8")
                out_iss.parent.mkdir(parents=True, exist_ok=True)
                out_iss.write_text("{}", encoding="utf-8")
                return {"outputs": [str(out_lrc), str(out_iss)], "timed_lrc": str(out_lrc), "issue_count": 1, "error_count": 0}

            work = Path(td) / "work_gate"
            st1 = sr.run_song(
                root,
                work,
                auto_timing=True,
                require_review=True,
                executors={"auto_timing": _mock_timing},
            )
            self.assertEqual(st1["overall_status"], "partial_awaiting_confirmation")
            self.assertEqual(st1["steps"]["auto_timing"]["status"], "done")
            self.assertEqual(st1["steps"]["human_review"]["status"], "awaiting_confirmation")
            self.assertEqual(st1["steps"]["human_review"]["next_action"], "STOP_AND_ASK_USER")
            self.assertIn("timing_review_gui", st1["steps"]["human_review"]["gui_commands"])
            self.assertEqual(st1["steps"]["ass"]["status"], "awaiting_confirmation")

            # 3. Resuming with review_confirmed=True completes ASS cleanly
            st2 = sr.resume_song(work, params_override={"review_confirmed": True}, executors={"auto_timing": _mock_timing})
            self.assertEqual(st2["steps"]["human_review"]["status"], "done")
            self.assertEqual(st2["steps"]["ass"]["status"], "done")
            executors = {"auto_timing": _mock_timing}
            approved = sr.resume_song(work, executors=executors)
            self.assertEqual(approved["steps"]["human_review"]["status"], "done")
            draft = Path(approved["steps"]["auto_timing"]["timed_lrc"])
            draft.write_text("[00:01.00]新[00:02.00]\n", encoding="utf8")
            edited = sr.resume_song(work, executors=executors)
            self.assertFalse(edited["params"]["review_confirmed"])
            self.assertEqual(edited["steps"]["ass"]["status"], "awaiting_confirmation")
            accepted = sr.resume_song(work, params_override={"review_confirmed":True}, executors=executors)
            self.assertEqual(accepted["steps"]["human_review"]["status"], "done")
            lyr.write_text("変更した歌詞\n", encoding="utf8")
            fresh = sr.resume_song(work, params_override={"review_confirmed":True}, executors=executors)
            self.assertEqual(fresh["steps"]["human_review"]["status"], "awaiting_confirmation")
            self.assertEqual(fresh["steps"]["ass"]["status"], "awaiting_confirmation")
            self.assertFalse(fresh["params"]["review_confirmed"])

            # 4. Shell preload_review_files lands on requested step with both files bound
            lrc_timed = root / "timed.lrc"
            lrc_timed.write_text("[00:01.00]空[00:01.50]へ[00:02.00]\n", encoding="utf-8")
            win = UtatsumugiWindow(initial_step="timing")
            loaded_auds: list[str] = []

            def _fake_load_audio(self_wb, path, silent=False):
                self_wb.audio_path = str(Path(path).resolve())
                loaded_auds.append(self_wb.audio_path)

            with patch.object(SyllableRibbonWorkbench, "load_audio", autospec=True, side_effect=_fake_load_audio):
                win.preload_review_files(step="timing", timed_lrc=str(lrc_timed), vocals_path=str(orig))
                self.assertEqual(win.current_step_id, "timing")
                self.assertEqual(loaded_auds, [str(orig.resolve())])
                tp = win.get_page("timing")
                self.assertEqual(len(tp.workbench.doc.lines), 1)
            win.close()

    # ------------------------------------------------------------------ Regression: Undo/Redo, け/て Hit-Test, Space Focus, Tab 3 Theme
    def test_step3_lyrics_and_ruby_undo_redo_shortcuts(self) -> None:
        ctx = ws.ProjectContext()
        shell = Mock()
        page = LyricsPage(ctx, shell)
        page.show()
        QtWidgets.QApplication.processEvents()

        # Start from a loaded baseline (fresh undo stack)
        page.edit.setPlainText("[00:10.00]夢見鳥の恋\n")
        page._recheck_layout()
        base_text = page.edit.toPlainText()
        self.assertFalse(page.edit.document().isUndoAvailable())

        # 1. Ruby edit via proofreading panel must be undoable & redoable
        edited_text = "[00:10.00]夢見鳥の恋\n@Ruby1=夢見鳥,ゆめみどり\n"
        page._on_ruby_edited(edited_text, "已修改")
        self.assertEqual(page.edit.toPlainText(), edited_text)
        self.assertTrue(page.edit.document().isUndoAvailable())

        self.assertTrue(page.undo_edit())
        self.assertEqual(page.edit.toPlainText(), base_text)
        self.assertTrue(page.edit.document().isRedoAvailable())

        self.assertTrue(page.redo_edit())
        self.assertEqual(page.edit.toPlainText(), edited_text)

        # 2. Ctrl+Z / Ctrl+Shift+Z key events inside reading_edit delegate to page undo/redo when local stack is empty
        re_box = page.dual_preview.reading_edit
        re_box.setEnabled(True)
        re_box.setText("ゆめみどり")
        re_box.setFocus()
        QtWidgets.QApplication.processEvents()
        self.assertFalse(re_box.isUndoAvailable())

        ev_undo = QtGui.QKeyEvent(
            QtCore.QEvent.Type.KeyPress,
            QtCore.Qt.Key.Key_Z,
            QtCore.Qt.KeyboardModifier.ControlModifier,
        )
        QtWidgets.QApplication.sendEvent(re_box, ev_undo)
        self.assertEqual(page.edit.toPlainText(), base_text)

        ev_redo = QtGui.QKeyEvent(
            QtCore.QEvent.Type.KeyPress,
            QtCore.Qt.Key.Key_Z,
            QtCore.Qt.KeyboardModifier.ControlModifier | QtCore.Qt.KeyboardModifier.ShiftModifier,
        )
        QtWidgets.QApplication.sendEvent(re_box, ev_redo)
        self.assertEqual(page.edit.toPlainText(), edited_text)

        # 3. Tool operations (filter_ruby) also remain undoable
        page._filter_ruby()
        after_filter = page.edit.toPlainText()
        if after_filter != edited_text:
            self.assertTrue(page.undo_edit())
            self.assertEqual(page.edit.toPlainText(), edited_text)
            self.assertTrue(page.redo_edit())
            self.assertEqual(page.edit.toPlainText(), after_filter)

        page.cleanup()
        page.close()

    def test_step4_bracketed_and_narrow_syllables_select_drag_resize(self) -> None:
        raw = (
            "[00:56:63]秘[00:56:90]め[00:57:08]続[00:57:49]け[00:57:84]た("
            "[01:01:00]見[01:01:20]つ[01:01:80]け[01:01:95]て)[01:02:43]\n"
        )
        doc = at.parse_lrc_document(raw)
        ln = doc.lines[0]
        self.assertEqual(ln.status, "ready")

        # Locate 'た', second 'け' (61.80..61.95), and 'て' (61.95..62.43)
        idx_ta = next(i for i, t in enumerate(ln.tokens) if t.text == "た")
        idx_ke2 = [i for i, t in enumerate(ln.tokens) if t.text == "け"][-1]
        idx_te = next(i for i, t in enumerate(ln.tokens) if t.text == "て")

        self.assertAlmostEqual(ln.tokens[idx_ta].start, 57.84, places=2)
        self.assertAlmostEqual(ln.tokens[idx_ta].end, 61.00, places=2)
        self.assertAlmostEqual(ln.tokens[idx_ke2].start, 61.80, places=2)
        self.assertAlmostEqual(ln.tokens[idx_ke2].end, 61.95, places=2)
        self.assertAlmostEqual(ln.tokens[idx_te].start, 61.95, places=2)
        self.assertAlmostEqual(ln.tokens[idx_te].end, 62.43, places=2)

        # Unmodified round-trip keeps exact tags & punctuation intact
        rendered0 = at.render_lrc_document(doc)
        self.assertIn("[00:57.84]た([01:01.00]見", rendered0)
        self.assertIn("[01:01.80]け[01:01.95]て)[01:02.43]", rendered0)

        ctx = ws.ProjectContext()
        wb = SyllableRibbonWorkbench(context=ctx, shell=Mock())
        wb.resize(1120, 540)
        wb.doc = doc
        wb._refresh_line_list()
        wb.select_line(0)
        wb.ribbon.resize(780, 240)
        mid_y = wb.ribbon.RIBBON_Y + wb.ribbon.RIBBON_H / 2.0

        # Narrow 'け' (0.15s) center must hit 'capsule' for idx_ke2 (NOT swallowed by neighbor divider)
        kx0, kx1, _, _ = wb.ribbon._token_visual_bounds(idx_ke2)
        kind_ke, hit_ke = wb.ribbon._hit_test((kx0 + kx1) / 2.0, mid_y)
        self.assertEqual((kind_ke, hit_ke), ("capsule", idx_ke2))

        # 'て' (followed by ')') center must hit 'capsule' for idx_te
        tx0, tx1, _, _ = wb.ribbon._token_visual_bounds(idx_te)
        kind_te, hit_te = wb.ribbon._hit_test((tx0 + tx1) / 2.0, mid_y)
        self.assertEqual((kind_te, hit_te), ("capsule", idx_te))

        # Right edge of 'て' must hit 'edge_end' for idx_te and resize duration cleanly
        kind_te_end, hit_te_end = wb.ribbon._hit_test(tx1 + 2.0, mid_y)
        self.assertEqual((kind_te_end, hit_te_end), ("edge_end", idx_te))

        wb._snapshot()
        wb._on_token_edge_moved(idx_te, "end", 62.80)
        self.assertAlmostEqual(wb.doc.lines[0].tokens[idx_te].end, 62.80, places=2)
        self.assertIn("[01:01.95]て)[01:02.80]", at.render_lrc_document(wb.doc))

        # Shortening 'た' before '(' emits explicit stop tag on save
        wb._snapshot()
        wb._on_token_edge_moved(idx_ta, "end", 58.50)
        self.assertAlmostEqual(wb.doc.lines[0].tokens[idx_ta].end, 58.50, places=2)
        self.assertIn("[00:57.84]た[00:58.50]([01:01.00]見", at.render_lrc_document(wb.doc))

        # Shifting narrow 'け' updates its span cleanly without overlapping neighbors
        wb._snapshot()
        wb._on_capsule_shifted(idx_ke2, -0.05, False)
        self.assertAlmostEqual(wb.doc.lines[0].tokens[idx_ke2].start, 61.75, places=2)
        self.assertAlmostEqual(wb.doc.lines[0].tokens[idx_ke2].end, 61.90, places=2)
        wb.cleanup()
        wb.close()

    def test_step4_undo_redo_ctrl_z_and_ctrl_shift_z(self) -> None:
        ctx = ws.ProjectContext()
        wb = SyllableRibbonWorkbench(context=ctx, shell=Mock())
        wb.doc = at.parse_lrc_document("[00:10.00]夢[00:10.50]見[00:11.00]鳥[00:11.60]\n")
        wb._refresh_line_list()
        wb.select_line(0)
        wb.ribbon.resize(780, 240)

        # Verify Ctrl+Z, Ctrl+Shift+Z, and Ctrl+Y shortcuts are registered
        seqs = {sc.key().toString() for sc in wb._shortcuts}
        self.assertIn("Ctrl+Z", seqs)
        self.assertIn("Ctrl+Shift+Z", seqs)
        self.assertIn("Ctrl+Y", seqs)

        # 1. Simulated mouse drag of right edge creates exactly ONE undo snapshot across multiple moves
        mid_y = wb.ribbon.RIBBON_Y + wb.ribbon.RIBBON_H / 2.0
        _, x1, _, _ = wb.ribbon._token_visual_bounds(2)
        p0 = QtCore.QPointF(x1 + 1.5, mid_y)
        press = QtGui.QMouseEvent(
            QtCore.QEvent.Type.MouseButtonPress,
            p0,
            p0,
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.KeyboardModifier.NoModifier,
        )
        wb.ribbon.mousePressEvent(press)
        for dx in (12.0, 24.0, 36.0):
            pm = QtCore.QPointF(x1 + 1.5 + dx, mid_y)
            mv = QtGui.QMouseEvent(
                QtCore.QEvent.Type.MouseMove,
                pm,
                pm,
                QtCore.Qt.MouseButton.NoButton,
                QtCore.Qt.MouseButton.LeftButton,
                QtCore.Qt.KeyboardModifier.NoModifier,
            )
            wb.ribbon.mouseMoveEvent(mv)
        pr = QtCore.QPointF(x1 + 37.5, mid_y)
        rel = QtGui.QMouseEvent(
            QtCore.QEvent.Type.MouseButtonRelease,
            pr,
            pr,
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.MouseButton.NoButton,
            QtCore.Qt.KeyboardModifier.NoModifier,
        )
        wb.ribbon.mouseReleaseEvent(rel)

        moved_end = wb.doc.lines[0].tokens[2].end
        self.assertGreater(moved_end, 11.65)
        self.assertEqual(len(wb._undo), 1)

        # Single Ctrl+Z reverts entire drag; Ctrl+Shift+Z restores it
        wb.undo()
        self.assertAlmostEqual(wb.doc.lines[0].tokens[2].end, 11.60, places=2)
        wb.redo()
        self.assertAlmostEqual(wb.doc.lines[0].tokens[2].end, moved_end, places=2)

        # 2. stamp_current_token is also undoable & redoable
        wb.ribbon.selected_idx = 0
        wb.ribbon.playhead_sec = 9.75
        wb.stamp_current_token()
        self.assertAlmostEqual(wb.doc.lines[0].tokens[0].start, 9.75, places=2)
        wb.undo()
        self.assertAlmostEqual(wb.doc.lines[0].tokens[0].start, 10.00, places=2)
        wb.redo()
        self.assertAlmostEqual(wb.doc.lines[0].tokens[0].start, 9.75, places=2)

        wb.cleanup()
        wb.close()

    def test_space_never_triggers_maximize_or_window_chrome(self) -> None:
        win = UtatsumugiWindow(initial_step="timing")
        win.show()
        QtWidgets.QApplication.processEvents()

        # Window chrome, theme toggle, sidebar nav, and transport buttons must all be NoFocus
        no_focus = QtCore.Qt.FocusPolicy.NoFocus
        for btn in (
            win.title_bar.btn_min,
            win.title_bar.btn_max,
            win.title_bar.btn_close,
            win.proj_btn,
            win.btn_prev,
            win.btn_next,
            *win.theme_btn._buttons.values(),
            *win._nav_buttons.values(),
        ):
            self.assertEqual(btn.focusPolicy(), no_focus)

        tp = win.get_page("timing")
        self.assertEqual(tp.workbench.play_btn.focusPolicy(), no_focus)
        self.assertEqual(tp.workbench.btn_stamp.focusPolicy(), no_focus)
        self.assertEqual(tp.workbench.ribbon.focusPolicy(), QtCore.Qt.FocusPolicy.ClickFocus)

        # Clicking btn_max must NOT give it keyboard focus so Space can never trigger maximize
        win.title_bar.btn_max.click()
        QtWidgets.QApplication.processEvents()
        self.assertFalse(win.title_bar.btn_max.hasFocus())
        win.showNormal()
        win.close()

    def test_step5_reading_tab_adapts_light_and_dark_theme(self) -> None:
        THEME.set_dark(True)
        THEME.apply_to_app()
        win = UtatsumugiWindow(initial_step="nicokara")
        win.resize(1320, 820)
        win.show()
        QtWidgets.QApplication.processEvents()

        st = win.get_page("nicokara").karaoke
        st.inspector_tabs.setCurrentIndex(2)
        QtWidgets.QApplication.processEvents()

        scroll = st.inspector_tabs.widget(2)
        self.assertIsInstance(scroll, QtWidgets.QScrollArea)
        self.assertFalse(scroll.viewport().autoFillBackground())
        self.assertFalse(scroll.widget().autoFillBackground())

        # Sample a background pixel inside Tab 3 in dark vs light mode via full window composite
        def _sample_tab3_bg() -> tuple[int, int, int]:
            img = win.grab().toImage()
            pt = scroll.mapTo(win, QtCore.QPoint(scroll.width() - 30, 80))
            c = img.pixelColor(pt)
            return c.red(), c.green(), c.blue()

        dr, dg, db = _sample_tab3_bg()
        self.assertLess((dr + dg + db) / 3.0, 75.0, f"Expected dark background in Tab 3, got {(dr, dg, db)}")

        THEME.set_dark(False)
        QtWidgets.QApplication.processEvents()
        lr, lg, lb = _sample_tab3_bg()
        self.assertGreater((lr + lg + lb) / 3.0, 210.0, f"Expected bright background in Tab 3, got {(lr, lg, lb)}")
        win.close()

    def test_n3_load_detects_no_ruby_vs_has_ruby(self) -> None:
        import n3_model

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            plain_lrc = d / "plain.lrc"
            plain_lrc.write_text("[00:01.00]空[00:01.50]へ[00:02.00]\n", encoding="utf-8")
            plain_n3 = d / "plain.n3proj"
            n3_model.save_n3proj(n3_model.default_config(), plain_lrc, plain_n3)
            reloaded_plain = n3_model.load_n3proj(plain_n3)
            self.assertEqual(reloaded_plain.reading, "none")

            ruby_lrc = d / "ruby.lrc"
            ruby_lrc.write_text("[00:01.00]空[00:01.50]へ[00:02.00]\n@Ruby1=空,そら\n", encoding="utf-8")
            ruby_n3 = d / "ruby.n3proj"
            n3_model.save_n3proj(n3_model.default_config(), ruby_lrc, ruby_n3)
            reloaded_ruby = n3_model.load_n3proj(ruby_n3)
            self.assertEqual(reloaded_ruby.reading, "kana")

    def test_runner_uses_toggle_switches_and_confirms_human_review_resume(self) -> None:
        from unittest.mock import patch
        from qt_ui import workflow_tools as wt
        from qt_ui.widgets import ToggleSwitch

        ctx = ws.ProjectContext()
        page = QtWidgets.QWidget()
        page.ctx = ctx  # type: ignore[attr-defined]
        runner = wt.Runner(page)

        # Must use ToggleSwitch everywhere and contain zero native square QCheckBox widgets
        self.assertEqual(len(runner.findChildren(QtWidgets.QCheckBox)), 0)
        self.assertTrue(all(isinstance(w, ToggleSwitch) for w in runner.flags.values()))
        self.assertTrue(runner.flags["require_review"].isChecked())

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            state_path = d / "runner_state.json"
            state_obj = {
                "work_dir": str(d),
                "state_file": str(state_path),
                "params": {"require_review": True, "review_confirmed": False},
                "steps": {
                    "human_review": {
                        "status": "awaiting_confirmation",
                        "reason": "自动打轴初稿待核对",
                    }
                },
            }
            state_path.write_text(json.dumps(state_obj, ensure_ascii=False), encoding="utf-8")

            need, reason = wt.needs_review_confirmation(state_path)
            self.assertTrue(need)
            self.assertIn("待核对", reason)

            captured: dict = {}

            def _fake_resume(path, params_override=None, progress=None):
                captured["path"] = path
                captured["params_override"] = params_override
                return {"mode": "resume", "overall_status": "ok", "steps": {}}

            def _fake_exec(dlg):
                limit = time.monotonic() + 10
                while dlg.busy and time.monotonic() < limit:
                    QtWidgets.QApplication.processEvents()
                    time.sleep(0.01)
                return 1

            # Clicking No cancels resume without invoking song_runner.resume_song
            with patch.object(wt, "choose", return_value=str(state_path)), \
                 patch.object(QtWidgets.QMessageBox, "question", return_value=QtWidgets.QMessageBox.StandardButton.No), \
                 patch("song_runner.resume_song", side_effect=_fake_resume):
                runner.launch("resume")
            self.assertEqual(captured, {})

            # Clicking Yes passes review_confirmed=True to resume_song
            with patch.object(wt, "choose", return_value=str(state_path)), \
                 patch.object(QtWidgets.QMessageBox, "question", return_value=QtWidgets.QMessageBox.StandardButton.Yes), \
                 patch.object(wt.Report, "exec", _fake_exec), \
                 patch("song_runner.resume_song", side_effect=_fake_resume):
                runner.launch("resume")
            self.assertEqual(captured.get("params_override"), {"review_confirmed": True})

        runner.close()
        page.close()

    def test_step3_lexicon_apply_undo_and_personal_dict_bridge(self) -> None:
        import lyric_files
        from unittest.mock import patch
        from qt_ui import workflow_tools as wt
        from qt_ui.lyrics_extras import PersonalDictDialog
        from qt_ui.widgets import ToggleSwitch

        # 1. Pure apply_lexicon_suggestions respects okurigana alignment + context disambiguation
        from reading_lexicon import analyze_lyrics

        text = "[00:01.00]空門と食べる風\n"
        entries = [
            {"surface": "空門", "kana": "そらかど"},
            {"surface": "食べる", "kana": "たべる"},
            {"surface": "風", "kana": "かぜ"},
            {"surface": "風", "kana": "ふう"},
        ]
        report = analyze_lyrics(text, entries)
        suggests = [s for s in report["suggestions"] if s["status"] == "suggest"]
        updated, count = wt.apply_lexicon_suggestions(text, suggests)
        self.assertEqual(count, 2)
        self.assertIn("@Ruby", updated)
        self.assertIn("空門,そらかど", updated)
        self.assertIn("食,た", updated)
        self.assertNotIn("食べる,たべる", updated)

        # 2. LexiconReport interactive apply-back uses ToggleSwitch & integrates with Step 3 Ctrl+Z undo
        ctx = ws.ProjectContext()
        shell = Mock()
        page = LyricsPage(ctx, shell)
        page.edit.setPlainText(text)
        QtWidgets.QApplication.processEvents()

        dlg = wt.LexiconReport(page, "测试词典校对", lambda _p: report)
        limit = time.monotonic() + 10
        while dlg.busy and time.monotonic() < limit:
            QtWidgets.QApplication.processEvents()
            time.sleep(0.01)
        self.assertEqual(len(dlg.findChildren(QtWidgets.QCheckBox)), 0)
        self.assertGreaterEqual(len(dlg._row_controls), 3)
        # Toggle on ambiguous '風' and select 'ふう'
        for item, sw, combo in dlg._row_controls:
            self.assertIsInstance(sw, ToggleSwitch)
            if item["surface"] == "風":
                self.assertFalse(sw.isChecked())
                self.assertIsNotNone(combo)
                idx = combo.findData("ふう")
                self.assertGreaterEqual(idx, 0)
                combo.setCurrentIndex(idx)
                sw.setChecked(True, animate=False)
        applied = dlg.apply_selected()
        self.assertEqual(applied, 3)
        self.assertIn("風,ふう", page.edit.toPlainText())
        # Ctrl+Z reverts the entire lexicon batch cleanly
        self.assertTrue(page.undo_edit())
        self.assertEqual(page.edit.toPlainText(), text)
        dlg.close()

        # 3. Step 3 inline '存入词典' + PersonalDictDialog JSON merge bridge
        saved_pref: dict = {}

        def _fake_load():
            return {"dictionary": dict(saved_pref)}

        def _fake_save(**kwargs):
            if "dictionary" in kwargs:
                saved_pref.clear()
                saved_pref.update(kwargs["dictionary"])

        with patch.object(lyric_files, "load_preferences", side_effect=_fake_load), \
             patch.object(lyric_files, "save_preferences", side_effect=_fake_save):
            page.dual_preview.set_text("[00:01.00]空門\n@Ruby1=空門,そらもん\n", force=True)
            dl = page.dual_preview._rows[0]
            sp = next(s for s in dl.spans if s.surface == "空門")
            page.dual_preview._on_span_clicked(dl, sp)
            page.dual_preview.reading_edit.setText("ソラカド")
            self.assertTrue(page.dual_preview.save_selected_to_dict())
            self.assertEqual(saved_pref.get("空門"), "そらかど")

            target_dict = dict(saved_pref)
            added, skipped = PersonalDictDialog.merge_json_data(
                [
                    {"surface": "蒼", "kana": "あお"},
                    {"surface": "風", "kana": "かぜ", "left_context": "春"},
                    {"surface": "abc", "kana": "えー"},
                ],
                target_dict,
            )
            self.assertEqual(added, 1)
            self.assertEqual(skipped, 2)
            self.assertEqual(target_dict["蒼"], "あお")
            lex_entries = wt.personal_dict_to_lexicon_entries(target_dict)
            self.assertEqual({e["surface"]: e["kana"] for e in lex_entries}, {"空門": "そらかど", "蒼": "あお"})

        page.cleanup()
        page.close()

    def test_dialog_theme_stylesheet_and_chrome_filter(self) -> None:
        from qt_ui.theme import DARK_THEME, LIGHT_THEME, apply_dialog_chrome, build_stylesheet

        self.assertIn("QDialog {", build_stylesheet(DARK_THEME))
        self.assertIn("QDialog {", build_stylesheet(LIGHT_THEME))
        THEME.apply_to_app()
        self.assertIsNotNone(THEME._dialog_filter)
        dlg = QtWidgets.QDialog()
        # Safe no-op on offscreen platform
        self.assertFalse(apply_dialog_chrome(dlg, dark=True))
        dlg.close()

    def test_nico_renderer_canonical_fps_static_cache_and_step7_stale_roles_prompt(self) -> None:
        import n3_model
        import nico_renderer
        from qt_ui.karaoke_studio import Delivery, Studio

        # 1. Canonical NTSC rational fps snapping
        exact, rat = nico_renderer._canonical_fps(23.98)
        self.assertEqual(rat, "24000/1001")
        self.assertAlmostEqual(exact, 24000 / 1001, places=6)
        self.assertEqual(nico_renderer._canonical_fps(59.94)[1], "60000/1001")
        self.assertEqual(nico_renderer._canonical_fps(60.0)[1], "60")

        # 2. Static-frame byte cache reuses identical buffer during pre-roll hold
        lrc = "[00:02.00]空[00:03.00]へ[00:04.00]\n"
        cfg = n3_model.default_config()
        cfg.auto_cue_dots = False
        cfg.layout.preroll_sec = 1.5
        cfg.layout.fade_in_ms = 200
        comp = nico_renderer.NicoFrameCompositor(lrc, cfg, width=320, height=180)
        b1 = comp.render_overlay_rgba_bytes(1.20)
        b2 = comp.render_overlay_rgba_bytes(1.30)
        self.assertIs(b1, b2)

        # 3. Step 5 merged single-write persistence skips duplicate writes when unchanged
        ctx = ws.ProjectContext()
        events: list = []
        ctx.subscribe("context.changed", lambda p: events.append(p))
        studio = Studio(ctx, Mock())
        events.clear()
        studio.nico_config(persist=True)
        self.assertEqual(len(events), 1)  # single merged update (nicokara_studio + ass_style), not 2
        studio.nico_config(persist=True)
        self.assertEqual(len(events), 1)  # fingerprint unchanged -> no redundant write
        studio._nico_cfg.active_preset.main_font.size += 1
        studio.nico_config(persist=True)
        self.assertEqual(len(events), 2)  # exactly 1 merged write on actual change
        studio.cleanup()
        studio.close()

        # 4. Step 7 NicoKara mode prompts instead of silently dropping stale singer_roles
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            v = d / "bg.mp4"
            a = d / "on.wav"
            l = d / "song.lrc"
            v.write_bytes(b"x")
            a.write_bytes(b"x")
            l.write_text(lrc, encoding="utf-8")
            ctx2 = ws.ProjectContext()
            ctx2.update(source_audio=str(a), timed_lrc=str(l))
            ctx2.set_extra("singer_roles", {"version": 1, "roles": [{"id": "a", "name": "A", "before": "#FFFFFF", "after": "#FF0000"}], "assignments": {"1": "a"}, "signature": "stale"})
            deliv = Delivery(ctx2, Mock())
            deliv.video.set_path(str(v), emit=False)
            deliv.folder.set_path(str(d / "out"), emit=False)
            with patch.object(QtWidgets.QMessageBox, "question", return_value=QtWidgets.QMessageBox.StandardButton.No) as qmock:
                deliv.start()
            self.assertTrue(qmock.called)
            self.assertFalse(deliv.running)
            deliv.close()

    def test_step4_neighbor_preview_step5_lazy_presets_and_roi_exact_match(self) -> None:
        import n3_model
        import nico_renderer
        from qt_ui.karaoke_studio import Studio

        # 1. Step 4 neighbor line preview inside visible viewport + click-to-jump
        ctx = ws.ProjectContext()
        wb = SyllableRibbonWorkbench(ctx, Mock())
        wb.resize(980, 560)
        wb.doc = at.parse_lrc_document(
            "[00:34.30]あ[00:36.00]な[00:38.20]た[00:40.96]\n"
            "[00:43.78]小[00:44.50]さ[00:45.20]な[00:46.50]\n"
        )
        wb._refresh_line_list()
        wb.select_line(0)
        # Expand viewport to include line 2 (43.78s..46.50s), just like user screenshot
        wb.ribbon.view_start = 38.0
        wb.ribbon.view_end = 47.0
        wb.show()
        QtWidgets.QApplication.processEvents()
        neighbors = wb.ribbon._visible_neighbor_lines()
        self.assertEqual([i for i, _ in neighbors], [1])
        # Paint must succeed and clicking line 2's capsule jumps directly to line 2
        self.assertFalse(wb.ribbon.grab().isNull())
        nx = wb.ribbon._sec_to_x(44.1)
        ny = wb.ribbon.RIBBON_Y + 40.0
        self.assertEqual(wb.ribbon._hit_test(nx, ny), ("neighbor_line", (1, 0)))
        ev = QtGui.QMouseEvent(
            QtCore.QEvent.Type.MouseButtonPress,
            QtCore.QPointF(nx, ny),
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.KeyboardModifier.NoModifier,
        )
        wb.ribbon.mousePressEvent(ev)
        self.assertEqual(wb.current_line_idx, 1)
        wb.cleanup()
        wb.close()

        # 2. Lazy plate rasterization + byte-for-byte identical ROI strip rendering
        lrc_multi = (
            "[00:02.00]一[00:03.00]行[00:04.00]\n"
            "[00:06.00]二[00:07.00]行[00:08.00]\n"
            "[00:12.00]三[00:13.00]行[00:14.00]\n"
            "[00:18.00]四[00:19.00]行[00:20.00]\n"
            "[00:24.00]五[00:25.00]行[00:26.00]\n"
        )
        cfg = n3_model.default_config()
        comp = nico_renderer.NicoFrameCompositor(lrc_multi, cfg, width=640, height=360)
        self.assertEqual(len(comp._plate_cache), 0)  # zero plates built in __init__
        comp.render_preview_image(2.5)
        self.assertLessEqual(len(comp._plate_cache), 2)  # only visible line(s) built
        self.assertEqual(len(comp.plates), 5)  # backwards-compatible full materialization

        roi_y, roi_h = comp.compute_roi_band()
        self.assertEqual(roi_y % 2, 0)
        self.assertEqual(roi_h % 2, 0)
        self.assertLess(roi_h, int(360 * 0.65))  # major bandwidth reduction
        full_bytes = comp.render_overlay_rgba_bytes(2.5)
        roi_bytes = comp.render_overlay_roi_rgba_bytes(2.5, roi_y, roi_h)
        stride = 640 * 4
        expected_slice = full_bytes[roi_y * stride : (roi_y + roi_h) * stride]
        self.assertEqual(roi_bytes, expected_slice)

        # 3. Step 5 custom NicoKara preset duplicate / rename / delete
        ctx_p = ws.ProjectContext()
        studio = Studio(ctx_p, Mock())
        orig_n = len(studio._nico_cfg.presets)
        self.assertTrue(studio.duplicate_current_preset("夜空定制"))
        self.assertEqual(len(studio._nico_cfg.presets), orig_n + 1)
        self.assertEqual(studio._nico_cfg.active_preset.name, "夜空定制")
        self.assertTrue(studio.rename_current_preset("星河定制"))
        self.assertEqual(studio._nico_cfg.active_preset.name, "星河定制")
        self.assertTrue(studio.delete_current_preset())
        self.assertEqual(len(studio._nico_cfg.presets), orig_n)
        # Cannot delete last remaining preset
        while len(studio._nico_cfg.presets) > 1:
            self.assertTrue(studio.delete_current_preset())
        self.assertFalse(studio.delete_current_preset())
        studio.cleanup()
        studio.close()

    def test_n1_n2_step7_merge_karaoke_video_dict_and_nle_key_resolution(self) -> None:
        import nle_launcher
        import nle_merge
        from qt_ui import karaoke_studio
        from qt_ui.pages import ExportPage

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lrc = d / "song.lrc"
            bg = d / "bg.mp4"
            pr_xml = d / "mad.xml"
            pr_merged = d / "merged.xml"
            au_sesx = d / "mix.sesx"
            fcpxml = d / "resolve.fcpxml"
            ae_jsx = d / "mad.jsx"
            ae_merged = d / "merged.jsx"
            n3 = d / "tpl.n3proj"
            out_mp4 = d / "out.mp4"
            for p in (bg, pr_xml, pr_merged, au_sesx, fcpxml, ae_jsx, ae_merged, n3, out_mp4):
                p.write_bytes(b"stub")
            lrc.write_text("[00:01.00]空[00:02.00]\n", encoding="utf-8")

            # N1: karaoke_video stored as dict must not raise TypeError in _export_merged_nle
            ctx = ws.ProjectContext()
            ctx.update(timed_lrc=str(lrc))
            karaoke_studio.update_video(ctx, str(bg))
            shell = Mock()
            page = ExportPage(ctx, shell)
            page.sw_pr_alpha.setChecked(False, animate=False)
            captured: dict = {}

            def _fake_merge(lrc_p, out_dir, **kw):
                captured["lrc"] = lrc_p
                captured["bg"] = kw.get("background_video")
                return {
                    "ok": True,
                    "pr_xml": str(pr_merged),
                    "srt": str(d / "sub.srt"),
                    "ae_jsx": str(ae_merged),
                    "lyric_markers_added": 1,
                    "warnings": [],
                }

            with patch.object(nle_merge, "export_merged_pr_bundle", side_effect=_fake_merge):
                page._export_merged_nle(out_dir=d / "out", announce_open=False)
            self.assertEqual(captured.get("bg"), str(bg))
            self.assertEqual(ctx.exports.get("pr_merged_xml"), str(pr_merged))

            # N2: canonical key priority + legacy fallback + no fallback mp4 for nicokara
            self.assertEqual(
                nle_launcher.resolve_export_target({"pr_xml": str(pr_xml), "pr_merged_xml": str(pr_merged)}, "premiere"),
                str(pr_merged),
            )
            self.assertEqual(
                nle_launcher.resolve_export_target({"pr_xml": str(pr_xml)}, "premiere"),
                str(pr_xml),
            )
            self.assertEqual(
                nle_launcher.resolve_export_target({"premiere_xml": str(pr_xml)}, "premiere"),
                str(pr_xml),
            )
            self.assertEqual(
                nle_launcher.resolve_export_target({"au_sesx": str(au_sesx)}, "audition"),
                str(au_sesx),
            )
            self.assertEqual(
                nle_launcher.resolve_export_target({"fcpxml": str(fcpxml)}, "davinci"),
                str(fcpxml),
            )
            self.assertEqual(
                nle_launcher.resolve_export_target({"ae_jsx": str(ae_jsx), "ae_merged_jsx": str(ae_merged)}, "after_effects"),
                str(ae_merged),
            )
            self.assertEqual(
                nle_launcher.resolve_export_target({}, "nicokara", nicokara_project=str(n3), fallback=""),
                str(n3),
            )

            # ExportPage._open_in_local_nle opens existing canonical pr_xml directly
            ctx.update(exports={"pr_xml": str(pr_xml)})
            with patch.object(nle_launcher, "launch_tool", return_value={"ok": True, "message": "ok"}) as m_launch:
                page._open_in_local_nle("premiere", "pr_xml", "pr_xml")
            m_launch.assert_called_once_with("premiere", str(pr_xml))
            page.cleanup()
            page.close()
            page.deleteLater()
            QtWidgets.QApplication.processEvents()

    def test_n3_n4_step5_audio_clock_sync_and_toast_dual_effects(self) -> None:
        from qt_ui.karaoke_studio import Studio
        from qt_ui.widgets import ToastManager

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lrc = d / "song.lrc"
            aud = d / "on.wav"
            lrc.write_text("[00:01.00]あ[00:15.00]い[00:25.00]\n", encoding="utf-8")
            aud.write_bytes(b"stub")

            # N3: synchronous play_window decode latency must not skew Step 5 playhead ahead
            ctx = ws.ProjectContext()
            ctx.update(timed_lrc=str(lrc), source_audio=str(aud))
            with patch.object(Studio, "_preload_audio_async", lambda self, _p: None):
                studio = Studio(ctx, Mock())
                studio.sw_audio.setChecked(True, animate=False)
                studio.seconds.setValue(5.0)

                def _slow_play_window(_path, start_sec, _end_sec, speed=1.0):
                    time.sleep(0.12)
                    studio._audio_player._playing = True
                    studio._audio_player._start_sec = float(start_sec)
                    studio._audio_player._end_sec = 25.0
                    studio._audio_player._speed = float(speed)
                    studio._audio_player._wall_t0 = time.perf_counter()
                    return True

                with patch.object(studio._audio_player, "play_window", side_effect=_slow_play_window), \
                     patch.object(studio._audio_player, "stop", side_effect=lambda: setattr(studio._audio_player, "_playing", False)):
                    studio.start_play()
                    studio._on_play_tick()
                    self.assertLess(studio.seconds.value(), 5.08)
                    # Toggling audio off keeps playhead continuous instead of jumping
                    before_off = studio.seconds.value()
                    studio.sw_audio.setChecked(False, animate=False)
                    studio._on_audio_toggle(False)
                    studio._on_play_tick()
                    self.assertGreaterEqual(studio.seconds.value(), before_off - 0.01)
                    self.assertLess(studio.seconds.value(), before_off + 0.08)
                    studio.stop_play()
                studio.cleanup()
                studio.close()
                studio.deleteLater()

        # N4: Toast card preserves drop shadow on inner surface while outer host animates opacity
        host = QtWidgets.QWidget()
        host.resize(800, 600)
        tm = ToastManager(host)
        tm.show_toast("完成", "消息正文", tone="ok", detail="详细日志", duration_ms=0)
        self.assertEqual(len(tm._cards), 1)
        card = tm._cards[0]
        self.assertIs(card.graphicsEffect(), card._op)
        self.assertIsInstance(card._surface.graphicsEffect(), QtWidgets.QGraphicsDropShadowEffect)
        self.assertFalse(card.grab().isNull())
        card.dismiss()
        card.dismiss()  # idempotent double dismiss
        host.close()
        host.deleteLater()
        QtWidgets.QApplication.processEvents()

    def test_n5_n6_n7_launcher_isolation_clean_paths_and_page_cleanup_unsubscribe(self) -> None:
        import app as legacy_app
        import song_runner
        from qt_ui.pages import AudioPage, ExportPage, NicoKaraPage, ProjectPage

        root = Path(__file__).resolve().parent
        # N5: both .cmd launchers are byte-identical and clear host Python/Qt env vars
        cmd_main = (root / "启动歌紡ぎ.cmd").read_bytes()
        cmd_alt = (root / "启动歌词助手.cmd").read_bytes()
        self.assertEqual(cmd_main, cmd_alt)
        text = cmd_main.decode("utf-8")
        for token in ('set "PYTHONPATH="', 'set "PYTHONNOUSERSITE=1"', 'set "QT_PLUGIN_PATH="', 'set "IMAGEIO_FFMPEG_EXE="'):
            self.assertIn(token, text)

        # N6: personal dev paths removed from TOOL_SPECS, app.py, and song_runner CLI hints
        all_hints = "\n".join(h for spec in ws.TOOL_SPECS for h in spec.hint_paths)
        self.assertNotIn("After Effects 2020", all_hints)
        self.assertNotIn("RhythmicaLyrics_v63", all_hints)
        self.assertFalse(hasattr(legacy_app, "RL"))
        cmds = song_runner._suggested_commands(
            {
                "timed_lrc": "",
                "lyrics_file": "",
                "vocals_audio": "",
                "source_audio": "",
                "instrumental_audio": "",
                "chorus_audio": "",
                "mad_project_file": "",
                "materials_plan": "",
            }
        )
        joined_cmds = "\n".join(cmds.values())
        self.assertNotIn("D:\\本曲", joined_cmds)
        self.assertNotIn("D:\\素材目录", joined_cmds)

        # N7: pages unsubscribe cleanly on cleanup() and optional slots stay hidden until mounted
        ctx = ws.ProjectContext()
        shell = Mock()
        attached: dict[str, QtWidgets.QWidget] = {}
        shell._attach_slot.side_effect = lambda slot: attached.__setitem__(slot.slot_id, slot)
        pages = [ProjectPage(ctx, shell), AudioPage(ctx, shell), NicoKaraPage(ctx, shell), ExportPage(ctx, shell)]
        self.assertIn("project.extensions", attached)
        self.assertIn("audio.advanced_separation", attached)
        self.assertTrue(attached["project.extensions"].isHidden())
        self.assertTrue(attached["audio.advanced_separation"].isHidden())
        self.assertGreaterEqual(len(ctx._listeners.get("context.changed", [])), 4)
        for p in pages:
            p.cleanup()
            p.close()
            p.deleteLater()
        QtWidgets.QApplication.processEvents()
        self.assertEqual(len(ctx._listeners.get("context.changed", [])), 0)

    def test_n8_n9_cancel_hooks_can_close_import_inst_and_shared_resolvers(self) -> None:
        import audio_drift
        import backing_vocals
        import delivery_audit
        import nle_launcher
        import ort_backend
        import separate
        import subtitle_pixels
        from qt_ui.pages import AudioPage, ExportPage, TimingPage

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_audio = d / "song.wav"
            fake_audio.write_bytes(b"RIFF")

            # N8 backend immediate cancellation
            with self.assertRaises(InterruptedError):
                separate.separate(fake_audio, d / "sep_out", cancelled=lambda: True)
            with self.assertRaises(InterruptedError):
                separate.import_instrumental(fake_audio, d / "inst_out", cancelled=lambda: True)
            with self.assertRaises(InterruptedError):
                backing_vocals.extract_backing_vocals(fake_audio, d / "bv_out", cancelled=lambda: True)
            self.assertFalse((d / "bv_out").exists())
            with self.assertRaises(InterruptedError):
                at.auto_align("[00:01.00]空へ\n", fake_audio, cancelled=lambda: True)
            with self.assertRaises(InterruptedError):
                at.auto_align_ctc("[00:01.00]空へ\n", fake_audio, cancelled=lambda: True)

            # ort_backend.infer must propagate InterruptedError without falling back to CPU
            calls: list[list[str]] = []

            class _FakeSess:
                def __init__(self, _m, sess_options=None, providers=None):
                    self._p = list(providers or [])
                    calls.append(self._p)

                def get_providers(self):
                    return self._p

            class _FakeOrt:
                class SessionOptions:
                    pass

                class ExecutionMode:
                    ORT_SEQUENTIAL = 0

                def get_available_providers(self):
                    return ["CUDAExecutionProvider", "CPUExecutionProvider"]

                InferenceSession = _FakeSess

            with patch.object(ort_backend, "runtime", return_value=_FakeOrt()):
                with self.assertRaises(InterruptedError):
                    ort_backend.infer(
                        fake_audio,
                        "auto",
                        None,
                        lambda *_a: None,
                        lambda _s, _d: (_ for _ in ()).throw(InterruptedError("stop")),
                    )
            self.assertEqual(calls, [["CUDAExecutionProvider"]])

            # N8 UI can_close guards + AudioPage import_instrumental 1-tuple unpacking
            ctx = ws.ProjectContext()
            shell = Mock()
            ap = AudioPage(ctx, shell)
            self.assertTrue(ap.can_close())
            ap._sep_running = True
            self.assertFalse(ap.can_close())
            ap._sep_running = False
            ap._bv_running = True
            self.assertFalse(ap.can_close())
            ap._bv_running = False

            inst_out = d / "imported" / "instrumental.wav"
            inst_out.parent.mkdir(parents=True, exist_ok=True)
            import wave as _wave
            with _wave.open(str(inst_out), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(8000)
                wf.writeframes(b"\x00" * 320)
            ap.sw_import_inst.setChecked(True, animate=False)
            ap.f_main_src.set_path(str(fake_audio), emit=False)
            ap.f_main_out.set_path(str(inst_out.parent), emit=False)
            with patch.object(separate, "import_instrumental", return_value=(inst_out,)):
                ap._start_primary_separate()
                deadline = time.monotonic() + 5.0
                while ap._sep_running and time.monotonic() < deadline:
                    QtWidgets.QApplication.processEvents()
                    time.sleep(0.01)
                QtWidgets.QApplication.processEvents()
            self.assertEqual(ctx.instrumental_audio, str(inst_out))
            ap.cleanup()
            ap.close()
            ap.deleteLater()

            tp = TimingPage(ctx, shell)
            self.assertTrue(tp.can_close())
            tp.workbench._align_running = True
            self.assertFalse(tp.can_close())
            tp.workbench._align_running = False
            tp.cleanup()
            tp.close()
            tp.deleteLater()

            ep = ExportPage(ctx, shell)
            self.assertTrue(ep.can_close())
            ep._merge_running = True
            self.assertFalse(ep.can_close())
            ep._merge_running = False
            ep.cleanup()
            ep.close()
            ep.deleteLater()
            QtWidgets.QApplication.processEvents()

        # N9 shared FFmpeg and Store NicoKara resolvers
        ff = ws.resolve_ffmpeg(required=True)
        self.assertTrue(Path(ff).is_file())
        self.assertEqual(audio_drift._resolve_ffmpeg(), ff)
        self.assertEqual(delivery_audit._resolve_ffmpeg(), ff)
        self.assertEqual(subtitle_pixels._resolve_ffmpeg(), ff)
        with patch.object(ws, "find_store_nicokara", return_value=""):
            self.assertFalse(nle_launcher._launch_store_nicokara(None))

    def test_v11_b4_b6_b8_stream_preview_gpu_encoder_and_messagebox_theme(self) -> None:
        import n3_model
        import nico_renderer
        from qt_ui.karaoke_studio import Delivery, Studio
        from qt_ui.theme import DARK_THEME, LIGHT_THEME, build_stylesheet

        # B8: Unified liquid-glass styling for QMessageBox in both light and dark themes
        for tok in (LIGHT_THEME, DARK_THEME):
            qss = build_stylesheet(tok)
            self.assertIn("QMessageBox {", qss)
            self.assertIn("QMessageBox QLabel {", qss)
            self.assertIn("QMessageBox QPushButton:default {", qss)
        THEME.apply_to_app()
        box = QtWidgets.QMessageBox()
        box.setWindowTitle("测试提示")
        box.setText("暗/浅色主题一致")
        box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No)
        self.assertFalse(box.grab().isNull())
        box.close()

        # B6: GPU H.264 encoder argument generation, auto resolution, fallback, and Step 7 selector
        enc, args = nico_renderer.h264_encode_args("libx264", crf=16, preset="veryfast")
        self.assertEqual(enc, "libx264")
        self.assertIn("libx264", args)
        for hw_enc in ("h264_nvenc", "h264_qsv", "h264_amf"):
            chosen, hw_args = nico_renderer.h264_encode_args(hw_enc, crf=16)
            self.assertEqual(chosen, hw_enc)
            self.assertIn(hw_enc, hw_args)
        with self.assertRaises(ValueError):
            nico_renderer.h264_encode_args("not_an_encoder")

        with patch.object(nico_renderer, "detect_hw_h264_encoders", return_value=["h264_nvenc"]):
            self.assertEqual(nico_renderer.resolve_h264_encoder("auto"), "h264_nvenc")
        with patch.object(nico_renderer, "detect_hw_h264_encoders", return_value=[]):
            self.assertEqual(nico_renderer.resolve_h264_encoder("auto"), "libx264")

        with patch.object(nico_renderer, "_HW_H264_CACHE", ["h264_nvenc"]):
            ctx = ws.ProjectContext()
            deliv = Delivery(ctx, Mock())
            nv_idx = deliv.video_encoder.findData("h264_nvenc")
            qsv_idx = deliv.video_encoder.findData("h264_qsv")
            self.assertGreaterEqual(nv_idx, 0)
            self.assertTrue(deliv.video_encoder.model().item(nv_idx).isEnabled())
            self.assertFalse(deliv.video_encoder.model().item(qsv_idx).isEnabled())
            deliv.video_encoder.setCurrentIndex(nv_idx)
            self.assertEqual(ctx.get_extra("delivery_encoder"), "h264_nvenc")
            # Stream-copy ('none') disables video encoder dropdown
            deliv.sub_engine.setCurrentIndex(deliv.sub_engine.findData("none"))
            self.assertFalse(deliv.video_encoder.isEnabled())
            deliv.close()

        # B4 + B6 end-to-end with a tiny 0.6s synthetic video
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            vid = d / "bg.mp4"
            lrc = d / "song.lrc"
            out_mp4 = d / "out.mp4"
            lrc.write_text("[00:00.10]空[00:00.50]\n", encoding="utf-8")
            ff = ws.resolve_ffmpeg(required=True)
            subprocess.run(
                [
                    ff, "-hide_banner", "-nostdin", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=navy:s=160x90:r=15:d=0.6",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid),
                ],
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

            # B4: VideoPreviewStream yields valid QImage frames and terminates FFmpeg cleanly on close()
            stream = nico_renderer.VideoPreviewStream(vid, 160, 90, start_sec=0.0, fps=10.0)
            try:
                frame = None
                deadline = time.monotonic() + 5.0
                while frame is None and time.monotonic() < deadline:
                    frame = stream.latest_frame()
                    if frame is None:
                        time.sleep(0.02)
                self.assertIsNotNone(frame)
                self.assertEqual((frame.width(), frame.height()), (160, 90))
            finally:
                stream.close()
            self.assertIsNotNone(stream._proc.poll())

            # B4 Studio integration: start_play creates stream, stop_play tears it down
            ctx_s = ws.ProjectContext()
            ctx_s.update(timed_lrc=str(lrc))
            ctx_s.set_extra("karaoke_video", {"path": str(vid), "source": ""})
            with patch.object(Studio, "_preload_audio_async", lambda self, _p: None):
                studio = Studio(ctx_s, Mock())
                studio.sw_audio.setChecked(False, animate=False)
                studio._bg_canvas = (160, 90)
                studio.start_play()
                self.assertIsNotNone(studio._bg_stream)
                proc = studio._bg_stream._proc
                studio._on_play_tick()
                studio.stop_play()
                self.assertIsNone(studio._bg_stream)
                self.assertIsNotNone(proc.poll())
                studio.cleanup()
                studio.close()

            # B6: render_video_overlay(..., encoder="auto") falls back cleanly to libx264 when a HW encoder fails
            notes: list[str] = []
            cfg = n3_model.default_config()
            orig_args = nico_renderer.h264_encode_args

            def _failing_hw_once(enc="libx264", **kw):
                if enc == "auto":
                    return "h264_nvenc", ["-c:v", "definitely_missing_hw_codec_xyz", "-pix_fmt", "yuv420p"]
                return orig_args(enc, **kw)

            with patch.object(nico_renderer, "h264_encode_args", side_effect=_failing_hw_once):
                res_p = nico_renderer.render_video_overlay(
                    vid, lrc, out_mp4, cfg, encoder="auto", progress=notes.append
                )
            self.assertTrue(res_p.is_file() and res_p.stat().st_size > 0)
            self.assertTrue(any("自动回退 CPU" in m for m in notes), notes)

    def test_v11_item4_srt_vtt_timestamps_and_portable_song_archive(self) -> None:
        import zipfile
        import karaoke

        lrc_text = (
            "[00:02.00]空[00:02.50]へ[00:03.20]\n"
            "[00:04.00]光[00:04.60]る[00:05.20]\n"
            "[00:18.00]夢[00:18.80]を[00:19.50]\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lrc_p = d / "song.lrc"
            aud_p = d / "song.wav"
            lrc_p.write_text(lrc_text, encoding="utf-8")
            aud_p.write_bytes(b"RIFFdemo")

            # Multi-format subtitles (SRT / WebVTT) + clickable description timestamps
            srt_p = karaoke.write_srt(lrc_p, d / "song.srt", reading="none")
            vtt_p = karaoke.write_vtt(lrc_p, d / "song.vtt", reading="romaji")
            srt_txt = srt_p.read_text(encoding="utf-8")
            vtt_txt = vtt_p.read_text(encoding="utf-8")
            self.assertIn("00:00:02,000 --> 00:00:03,200", srt_txt)
            self.assertTrue(vtt_txt.startswith("WEBVTT"))
            self.assertIn("00:00:02.000 --> 00:00:03.200", vtt_txt)
            stamps = karaoke.build_description_timestamps(lrc_text)
            self.assertIn("00:02 空へ", stamps)
            self.assertIn("00:18 夢を", stamps)
            self.assertNotIn("00:04 光る", stamps)  # grouped cleanly under opening section

            # Portable song ZIP archive export + safe import + relink
            ctx = ws.ProjectContext()
            ctx.update(song_title="テスト曲", source_audio=str(aud_p), lyrics_file=str(lrc_p), timed_lrc=str(lrc_p))
            arc = d / "song_archive.zip"
            exp = ws.export_project_archive(ctx, arc)
            self.assertTrue(exp["ok"])
            self.assertEqual(exp["file_count"], 2)  # lyrics_file & timed_lrc deduplicated
            with zipfile.ZipFile(arc, "r") as zf:
                names = set(zf.namelist())
                self.assertIn(ws.PROJECT_FILENAME, names)
                self.assertIn("archive_manifest.json", names)
                portable = json.loads(zf.read(ws.PROJECT_FILENAME).decode("utf-8"))
                self.assertEqual(portable["lyrics_file"], portable["timed_lrc"])
                self.assertFalse(Path(portable["source_audio"]).is_absolute())

            imported_dir = d / "restored"
            imp = ws.import_project_archive(arc, imported_dir)
            self.assertTrue(imp["ok"])
            restored = json.loads(Path(imp["project_file"]).read_text(encoding="utf-8"))
            self.assertTrue(Path(restored["source_audio"]).is_file())
            self.assertTrue(Path(restored["timed_lrc"]).is_file())
            self.assertTrue(str(Path(restored["source_audio"])).startswith(str(imported_dir.resolve())))

            # Reject path traversal zip
            bad_zip = d / "evil.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr(ws.PROJECT_FILENAME, "{}")
                zf.writestr("../escape.txt", "boom")
            with self.assertRaises(ValueError):
                ws.import_project_archive(bad_zip, d / "evil_out")

    def test_v11_b5_n3proj_multi_brush_roles_and_ae_nico_visuals(self) -> None:
        import zipfile
        import ae_lyrics
        import n3_model

        lrc_text = (
            "[00:05.00]空[00:05.50]へ[00:06.00]（飛べ）[00:06.80]\n"
            "[00:12.00]光[00:12.50]る[00:13.00]\n"
        )
        roles = {
            "version": 1,
            "roles": [
                {"id": "s1", "name": "主唱A", "before": "#FFFFFF", "after": "#FF5599"},
                {"id": "s2", "name": "合唱B", "before": "#E0F7FF", "after": "#33BBFF"},
            ],
            "assignments": {"1": "s1", "2": "s2"},
            "inline_harmony": {"enabled": True, "before": "#FFEECC", "after": "#FFAA00"},
        }
        cfg = n3_model.default_config()
        cfg.auto_cue_dots = True
        cfg.cue_gap_sec = 4.0
        cfg.active_preset.main_font.use_edge2 = True
        cfg.active_preset.main_font.edge2 = 5

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lrc_p = d / "roles.lrc"
            lrc_p.write_text(lrc_text, encoding="utf-8")
            n3_out = d / "roles.n3proj"
            base_n = len(cfg.presets)
            out_p, notes = n3_model.save_n3proj(cfg, lrc_p, n3_out, singer_roles=roles)
            self.assertTrue(out_p.is_file())
            self.assertTrue(any("声部配色画刷预设" in n for n in notes))
            with zipfile.ZipFile(out_p, "r") as zf:
                proj = json.loads(zf.read("0").decode("utf-8-sig"))
            # 2 role presets + 1 inline harmony preset appended to LyricsFonts
            self.assertEqual(len(proj["LyricsFonts"]), base_n + 3)
            line_rows = [r for r in proj["SourceLyricsInfos"][0]["LineInfos"] if r.get("Kind") == 1]
            self.assertEqual(len(line_rows), 2)
            row1_fonts = [c["FontIndex"] for c in line_rows[0]["LyricsCharInfos"]]
            row2_fonts = [c["FontIndex"] for c in line_rows[1]["LyricsCharInfos"]]
            # Line 1 lead chars use s1 preset, bracketed （飛べ） chars use inline harmony preset
            self.assertEqual(row1_fonts[0], base_n)
            self.assertEqual(row1_fonts[-1], base_n + 2)
            # Line 2 chars use s2 preset
            self.assertEqual(set(row2_fonts), {base_n + 1})

            # B5b: ae_lyrics with nico_config generates gradient, dual-outline, shadow, and cue dots
            plan_legacy = ae_lyrics.build_ae_timeline(lrc_text, singer_roles=roles)
            self.assertNotIn("nico", plan_legacy)
            plan_nico = ae_lyrics.build_ae_timeline(lrc_text, singer_roles=roles, nico_config=cfg)
            self.assertIn("nico", plan_nico)
            self.assertTrue(plan_nico["nico"]["edge2_enabled"])
            self.assertGreaterEqual(len(plan_nico["cue_dots"]), 3)
            jsx = ae_lyrics.render_ae_jsx(plan_nico)
            self.assertIn("ADBE Ramp", jsx)
            self.assertIn("_OuterEdge", jsx)
            self.assertIn("ADBE Drop Shadow", jsx)
            self.assertIn("Cue_", jsx)

    def test_v11_b3_winmm_memory_audio_player_volume_and_multispeed(self) -> None:
        from qt_ui import audio_player as ap_mod
        from qt_ui.karaoke_studio import Studio

        # 1. _WinMMWaveOutPlayer unit check with mocked winmm library (no audible sound, zero disk writes)
        calls: list[str] = []

        class _FakeWinMM:
            def waveOutOpen(self, phwo, *_args):
                phwo._obj.value = 0x1234
                calls.append("open")
                return 0

            def waveOutSetVolume(self, _hwo, vol_word):
                calls.append(f"vol:{vol_word:#x}")
                return 0

            def waveOutPrepareHeader(self, *_args):
                calls.append("prep")
                return 0

            def waveOutWrite(self, *_args):
                calls.append("write")
                return 0

            def waveOutReset(self, *_args):
                calls.append("reset")
                return 0

            def waveOutUnprepareHeader(self, *_args):
                calls.append("unprep")
                return 0

            def waveOutClose(self, *_args):
                calls.append("close")
                return 0

        wplayer = ap_mod._WinMMWaveOutPlayer(winmm_lib=_FakeWinMM())
        wplayer.set_volume(0.5)
        self.assertTrue(wplayer.play_pcm(b"\x00\x00" * 400, sample_rate=44100, channels=2))
        wplayer.set_volume(1.0)
        wplayer.stop()
        self.assertIn("open", calls)
        self.assertIn("write", calls)
        self.assertIn("vol:0xffffffff", calls)
        self.assertIn("close", calls)

        # 2. SliceAuditionPlayer with mocked _winmm plays 1.0x and 1.25x / 0.5x with ZERO temp WAV files
        with tempfile.TemporaryDirectory() as td:
            wav_p = Path(td) / "tone.wav"
            subprocess.run(
                [ap_mod.audio_tools.FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=2", str(wav_p)],
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            player = ap_mod.SliceAuditionPlayer(backend="winmm")
            player._winmm = ap_mod._WinMMWaveOutPlayer(winmm_lib=_FakeWinMM())
            try:
                player.set_volume(0.6)
                self.assertAlmostEqual(player.volume, 0.6, places=3)
                self.assertTrue(player.play_window(wav_p, 0.0, 1.0, speed=1.0))
                self.assertEqual(player.backend_name, "winmm")
                self.assertEqual(len(player._temp_files), 0)
                self.assertTrue(player.play_window(wav_p, 0.2, 1.4, speed=1.25))
                self.assertAlmostEqual(player._speed, 1.25, places=2)
                self.assertEqual(len(player._temp_files), 0)
                self.assertTrue(player.play_window(wav_p, 0.2, 1.0, speed=0.5))
                self.assertAlmostEqual(player._speed, 0.5, places=2)
                self.assertEqual(len(player._temp_files), 0)
            finally:
                player.cleanup()

        # 3. Step 4 & Step 5 volume slider + multi-speed UI controls stay synced
        ctx = ws.ProjectContext()
        wb = SyllableRibbonWorkbench(ctx, Mock())
        self.assertFalse(hasattr(wb, "sw_slow"))
        wb.speed_combo.setCurrentIndex(wb.speed_combo.findData(0.75))
        self.assertAlmostEqual(wb.current_play_speed(), 0.75, places=2)
        wb.speed_combo.setCurrentIndex(wb.speed_combo.findData(1.25))
        self.assertAlmostEqual(wb.current_play_speed(), 1.25, places=2)
        self.assertEqual(wb.speed_combo.currentText(), "1.25×")
        wb.vol_slider.setValue(45)
        self.assertAlmostEqual(wb._player.volume, 0.45, places=2)
        wb.cleanup()
        wb.close()
        wb.deleteLater()

        studio = Studio(ctx, Mock())
        studio.play_speed.setCurrentIndex(studio.play_speed.findData(0.5))
        self.assertAlmostEqual(studio.current_play_speed(), 0.5, places=2)
        studio.vol_slider.setValue(30)
        self.assertAlmostEqual(studio._audio_player.volume, 0.30, places=2)
        studio.cleanup()
        studio.close()
        studio.deleteLater()
        QtWidgets.QApplication.processEvents()

    def test_env_model_download_mirrors_tool_urls_and_launcher_guidance(self) -> None:
        import hashlib
        import io
        import urllib.error
        import model_kit
        from qt_ui.pages import ProjectPage

        # 1. model_kit mirror URL candidates + env override + fallback + SHA-256 + cancel
        kana_urls = model_kit.candidate_urls(model_kit.KANA)
        self.assertGreaterEqual(len(kana_urls), 2)
        self.assertIn("huggingface.co", kana_urls[0])
        self.assertIn("hf-mirror.com", kana_urls[1])
        with patch.dict(os.environ, {"UTATSUMUGI_HF_MIRROR": "https://mirror.example.test"}):
            override_urls = model_kit.candidate_urls(model_kit.KANA)
            self.assertIn("mirror.example.test", override_urls[0])
            self.assertIn("huggingface.co", override_urls[1])
            self.assertIn("hf-mirror.com", override_urls[2])

        payload = b"UTATSUMUGI_MODEL_PAYLOAD_1234567890"
        digest = hashlib.sha256(payload).hexdigest()
        fake_files = {"demo.onnx": ("https://primary.invalid/", len(payload), digest)}
        fake_mirrors = {"https://primary.invalid/": ("https://primary.invalid/", "https://mirror.invalid/")}

        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "ok_case"
            folder.mkdir()
            seen_urls: list[str] = []
            progress_msgs: list[str] = []

            def _fake_urlopen(req, timeout=45):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                seen_urls.append(url)
                if "primary.invalid" in url:
                    raise urllib.error.URLError("simulated primary timeout")
                return io.BytesIO(payload)

            with (
                patch.object(model_kit, "FOLDER", folder),
                patch.object(model_kit, "FILES", fake_files),
                patch.object(model_kit, "MIRRORS", fake_mirrors),
                patch.object(model_kit, "urlopen", side_effect=_fake_urlopen),
            ):
                self.assertEqual(model_kit.missing_models(["demo.onnx"]), ["demo.onnx"])
                model_kit.install(["demo.onnx"], lambda _p, m: progress_msgs.append(m))
                self.assertEqual(seen_urls, ["https://primary.invalid/demo.onnx", "https://mirror.invalid/demo.onnx"])
                self.assertTrue(model_kit.ready("demo.onnx"))
                self.assertEqual(model_kit.missing_models(["demo.onnx"]), [])
                self.assertEqual([p.name for p in folder.iterdir()], ["demo.onnx"])
                self.assertTrue(any("镜像" in m for m in progress_msgs))

            # Cancellation mid-download leaves zero leftover temporary files
            folder_cancel = Path(td) / "cancel_case"
            folder_cancel.mkdir()
            with (
                patch.object(model_kit, "FOLDER", folder_cancel),
                patch.object(model_kit, "FILES", fake_files),
                patch.object(model_kit, "MIRRORS", fake_mirrors),
                patch.object(model_kit, "urlopen", return_value=io.BytesIO(payload)),
            ):
                with self.assertRaises(InterruptedError):
                    model_kit.install(["demo.onnx"], lambda _p, _m: None, cancelled=lambda: True)
                self.assertEqual(list(folder_cancel.iterdir()), [])

            # Corrupted bytes trigger SHA-256 failure and clean up temporary file
            folder_bad = Path(td) / "bad_sha"
            folder_bad.mkdir()
            bad_bytes = b"X" * len(payload)
            with (
                patch.object(model_kit, "FOLDER", folder_bad),
                patch.object(model_kit, "FILES", fake_files),
                patch.object(model_kit, "MIRRORS", {}),
                patch.object(model_kit, "urlopen", return_value=io.BytesIO(bad_bytes)),
            ):
                with self.assertRaises(RuntimeError):
                    model_kit.install(["demo.onnx"], lambda _p, _m: None)
                self.assertEqual(list(folder_bad.iterdir()), [])

        # 2. Official download URLs on TOOL_SPECS + runtime_guidance diagnostics
        self.assertGreaterEqual(len(ws.TOOL_SPECS), 8)
        for spec in ws.TOOL_SPECS:
            self.assertTrue(spec.download_url.startswith("https://"), spec.key)
            self.assertEqual(ws.tool_download_url(spec.key), spec.download_url)

        env = ws.detect_environment()
        for spec in ws.TOOL_SPECS:
            self.assertEqual(env["tools"][spec.key]["download_url"], spec.download_url)

        broken_env = {
            "python": {"portable": False, "version": "3.12.0"},
            "ffmpeg": {"found": False, "path": ""},
            "onnx_providers": [],
            "gpu_available": False,
            "missing_models": [model_kit.MDX, model_kit.KANA],
            "missing_models_mb": 400.0,
        }
        g_keys = {g["key"] for g in ws.runtime_guidance(broken_env)}
        self.assertTrue({"portable_python", "ffmpeg", "onnxruntime", "models"}.issubset(g_keys))

        cpu_only_env = {
            "python": {"portable": True, "version": "3.12.0"},
            "ffmpeg": {"found": True, "path": "ffmpeg.exe"},
            "onnx_providers": ["CPUExecutionProvider"],
            "gpu_available": False,
            "missing_models": [],
            "missing_models_mb": 0.0,
        }
        self.assertEqual([g["key"] for g in ws.runtime_guidance(cpu_only_env)], ["gpu_accel"])

        # 3. Step 1 ProjectPage: missing-model button, official URL open, and can_close guard
        ctx = ws.ProjectContext()
        shell = Mock()
        fake_env = dict(env)
        fake_env["missing_models"] = [model_kit.KANA, model_kit.VOCAB]
        fake_env["missing_models_mb"] = 340.0
        with patch.object(ctx, "environment", return_value=fake_env):
            page = ProjectPage(ctx, shell)
            self.assertTrue(page.btn_dl_all_models.isEnabled())
            self.assertIn("2", page.btn_dl_all_models.text())
            self.assertFalse(page.env_guide_lbl.isHidden())

            # Select first tool and click "官方下载页" -> calls QDesktopServices.openUrl with official URL
            first_item = page.tool_tree.topLevelItem(0)
            self.assertIsNotNone(first_item)
            page.tool_tree.setCurrentItem(first_item)
            opened_urls: list[str] = []
            with patch.object(QtGui.QDesktopServices, "openUrl", side_effect=lambda qurl: opened_urls.append(qurl.toString()) or True):
                page._open_tool_download_url()
            first_key = first_item.data(0, QtCore.Qt.ItemDataRole.UserRole)
            self.assertEqual(opened_urls, [ws.tool_download_url(first_key)])

            # can_close blocks while model download is active
            self.assertTrue(page.can_close())
            page._dl_running = True
            self.assertFalse(page.can_close())
            page._dl_running = False
            page.cleanup()
            page.close()
            page.deleteLater()

        # 4. Step 4 run_ctc_auto_align prompts download when KANA/VOCAB are missing and respects Cancel
        with tempfile.TemporaryDirectory() as td:
            wav_p = Path(td) / "dummy.wav"
            wav_p.write_bytes(b"RIFF")
            wb = SyllableRibbonWorkbench(ctx, Mock())
            wb.doc = at.parse_lrc_document("[00:01.00]空[00:02.00]\n")
            wb.audio_path = str(wav_p)
            with (
                patch.object(model_kit, "missing_models", return_value=[model_kit.KANA, model_kit.VOCAB]),
                patch.object(
                    QtWidgets.QMessageBox,
                    "question",
                    return_value=QtWidgets.QMessageBox.StandardButton.Cancel,
                ) as q_mock,
            ):
                wb.run_ctc_auto_align()
                q_mock.assert_called_once()
                self.assertFalse(wb._align_running)
            wb.cleanup()
            wb.close()
            wb.deleteLater()
        QtWidgets.QApplication.processEvents()

        # 5. Portable .cmd launchers stay byte-identical CRLF and include GitHub Releases URL
        cmd1 = (ROOT / "启动歌紡ぎ.cmd").read_bytes()
        cmd2 = (ROOT / "启动歌词助手.cmd").read_bytes()
        self.assertEqual(cmd1, cmd2)
        self.assertIn(b"\r\n", cmd1)
        self.assertFalse(cmd1.startswith(b"\xef\xbb\xbf"))
        text = cmd1.decode("utf-8")
        self.assertIn(ws.PORTABLE_RELEASE_URL, text)
        self.assertIn("exit /b 1", text.lower())


if __name__ == "__main__":
    unittest.main()
