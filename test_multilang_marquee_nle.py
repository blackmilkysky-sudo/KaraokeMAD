"""Regression & integration tests for 2026-12-16 features:
1. Step 4 timing canvas Explorer-style marquee multi-selection & scrub-zone restriction;
2. zh / en / ko multilingual forced alignment + Korean Hanja-Hangul ruby & Revised Romanization;
3. PR / AE subtitle auto-merge (AE unified comp + PR FCP7 XML V2 alpha .mov + SRT + lyric markers);
4. Step 7 export upload portal button (default Bilibili + customizable URL persistence).
"""
from __future__ import annotations

import math
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import wave
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor"), str(ROOT / "audio_vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from PySide6 import QtCore, QtGui, QtWidgets

import ass_ruby
import auto_timing as at
import dual_ruby as dr
import karaoke
import korean_lang
import lyric_files
import multilang_align as mla
import n3_model
import nico_renderer
import nle_merge
import project_ir as ir
import readings
import workflow_state as ws


def _ensure_qt() -> QtWidgets.QApplication:
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication([])
    return app


def _make_pulsed_vocal_wav(path: Path, pulses: list[tuple[float, float, float]], duration: float = 4.0, sr: int = 16000) -> Path:
    """Write a synthetic mono 16kHz PCM WAV with harmonic singing-like bursts at specified (start, end, f0)."""
    n = int(round(duration * sr))
    buf = [0.0] * n
    for s, e, f0 in pulses:
        i0 = max(0, int(round(s * sr)))
        i1 = min(n, int(round(e * sr)))
        L = max(1, i1 - i0)
        for i in range(i0, i1):
            t = (i - i0) / float(sr)
            env = math.sin(math.pi * (i - i0) / float(L))
            val = env * (0.45 * math.sin(2 * math.pi * f0 * t) + 0.25 * math.sin(2 * math.pi * 2 * f0 * t) + 0.12 * math.sin(2 * math.pi * 3 * f0 * t))
            buf[i] = max(-0.95, min(0.95, buf[i] + val))
    raw = struct.pack(f"<{n}h", *(int(v * 32000) for v in buf))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(raw)
    return path


def _make_tiny_video(path: Path, duration: float = 2.0, width: int = 320, height: int = 180, fps: int = 24) -> Path:
    from imageio_ffmpeg import get_ffmpeg_exe
    cmd = [
        get_ffmpeg_exe(), "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=#182840:s={width}x{height}:r={fps}:d={duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path),
    ]
    subprocess.run(cmd, check=True)
    return path


def _mouse_event(ev_type: QtCore.QEvent.Type, pt: QtCore.QPointF, button: QtCore.Qt.MouseButton, buttons: QtCore.Qt.MouseButton, mods: QtCore.Qt.KeyboardModifier = QtCore.Qt.KeyboardModifier.NoModifier) -> QtGui.QMouseEvent:
    return QtGui.QMouseEvent(ev_type, pt, pt, button, buttons, mods)


class TestTimingCanvasMarqueeAndScrubZone(unittest.TestCase):
    """Task 2: Explorer-style marquee multi-selection & restricting playhead scrub to top ruler/waveform."""

    def test_scrub_restricted_to_top_and_marquee_multi_select_group_drag(self) -> None:
        app = _ensure_qt()
        from qt_ui.timing_editor import SyllableRibbonWorkbench

        ctx = ws.ProjectContext()
        wb = SyllableRibbonWorkbench(context=ctx, shell=None)
        wb.resize(1040, 620)
        lrc = "[00:01.00]夢[00:01.40]見[00:01.80]鳥[00:02.20]の[00:02.60]恋[00:03.20]\n"
        wb.doc = at.parse_lrc_document(lrc)
        wb._refresh_line_list()
        wb.select_line(0)
        wb.ribbon.resize(760, 320)
        wb.ribbon.view_start = 0.0
        wb.ribbon.view_end = 5.0
        wb.ribbon.playhead_sec = 1.0
        app.processEvents()

        seeks: list[float] = []
        wb.ribbon.seek_requested.connect(seeks.append)

        # 1. Click in upper waveform/ruler area (y <= SCRUB_BOTTOM) -> MUST scrub playhead
        top_x = wb.ribbon._sec_to_x(2.5)
        top_pt = QtCore.QPointF(top_x, 60.0)
        wb.ribbon.mousePressEvent(_mouse_event(QtCore.QEvent.Type.MouseButtonPress, top_pt, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.LeftButton))
        wb.ribbon.mouseReleaseEvent(_mouse_event(QtCore.QEvent.Type.MouseButtonRelease, top_pt, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.NoButton))
        self.assertEqual(len(seeks), 1)
        self.assertAlmostEqual(wb.ribbon.playhead_sec, 2.5, delta=0.05)

        # 2. Click & drag in blank area BELOW capsules (y = 260) -> MUST NOT scrub playhead, MUST marquee-select!
        seeks.clear()
        orig_playhead = wb.ribbon.playhead_sec
        x_start = wb.ribbon._sec_to_x(1.30)  # overlaps token 0/1..2
        x_end = wb.ribbon._sec_to_x(2.35)
        p0 = QtCore.QPointF(x_start, 270.0)  # blank space well below RIBBON_Y + RIBBON_H (210)
        p1 = QtCore.QPointF(x_end, wb.ribbon.RIBBON_Y + 40.0)  # drag up over capsules 1, 2, 3
        wb.ribbon.mousePressEvent(_mouse_event(QtCore.QEvent.Type.MouseButtonPress, p0, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.LeftButton))
        wb.ribbon.mouseMoveEvent(_mouse_event(QtCore.QEvent.Type.MouseMove, p1, QtCore.Qt.MouseButton.NoButton, QtCore.Qt.MouseButton.LeftButton))
        wb.ribbon.mouseReleaseEvent(_mouse_event(QtCore.QEvent.Type.MouseButtonRelease, p1, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.NoButton))

        self.assertEqual(seeks, [], "Dragging in bottom blank space must NEVER seek playhead")
        self.assertAlmostEqual(wb.ribbon.playhead_sec, orig_playhead, places=3)
        sel = wb.ribbon.get_selected_indices()
        self.assertGreaterEqual(len(sel), 2)
        self.assertIn(1, sel)
        self.assertIn(2, sel)
        self.assertIn("已选", wb.tok_info_lbl.text())
        self.assertEqual(wb._nudge_btns[0].text(), "整体 -20ms")

        # 3. Group drag on selected tokens [1, 2] shifts them rigidly together with 1 undo step
        wb.ribbon.set_selection({1, 2}, primary=1, emit=True)
        orig_t1 = wb.doc.lines[0].tokens[1].start
        orig_t2 = wb.doc.lines[0].tokens[2].start
        orig_t0 = wb.doc.lines[0].tokens[0].start
        undo_before = len(wb._undo)
        wb.nudge_selected_token("start", 0.08)
        self.assertEqual(len(wb._undo), undo_before + 1)
        self.assertAlmostEqual(wb.doc.lines[0].tokens[1].start, orig_t1 + 0.08, delta=0.005)
        self.assertAlmostEqual(wb.doc.lines[0].tokens[2].start, orig_t2 + 0.08, delta=0.005)
        self.assertAlmostEqual(wb.doc.lines[0].tokens[0].start, orig_t0, delta=0.005)

        # Undo restores both timestamps and multi-selection
        wb.undo()
        self.assertAlmostEqual(wb.doc.lines[0].tokens[1].start, orig_t1, delta=0.005)
        self.assertEqual(wb.ribbon.get_selected_indices(), [1, 2])

        # 4. Clicking blank area without dragging clears selection without seeking
        blank_click = QtCore.QPointF(wb.ribbon._sec_to_x(4.2), 270.0)
        wb.ribbon.mousePressEvent(_mouse_event(QtCore.QEvent.Type.MouseButtonPress, blank_click, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.LeftButton))
        wb.ribbon.mouseReleaseEvent(_mouse_event(QtCore.QEvent.Type.MouseButtonRelease, blank_click, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.NoButton))
        self.assertEqual(wb.ribbon.get_selected_indices(), [])
        self.assertEqual(seeks, [])

        # 5. Ctrl+A selects all tokens
        wb.ribbon.select_all_tokens()
        self.assertEqual(wb.ribbon.get_selected_indices(), [0, 1, 2, 3, 4])

        wb.cleanup()
        wb.close()


class TestKoreanAndMultilingualPipeline(unittest.TestCase):
    """Task 3: Korean Hanja-Hangul ruby + Korean RR + zh/en/ko multilingual alignment."""

    def test_korean_hanja_dueum_and_romanization(self) -> None:
        # Hanja-Hangul conversion with Dueum Beopchik & irregular compounds
        self.assertEqual(korean_lang.hanja_run_to_hangul("愛情"), "애정")
        self.assertEqual(korean_lang.hanja_run_to_hangul("歷史"), "역사")
        self.assertEqual(korean_lang.hanja_run_to_hangul("女子"), "여자")
        self.assertEqual(korean_lang.hanja_run_to_hangul("花樣年華"), "화양연화")
        self.assertEqual(korean_lang.hanja_run_to_hangul("不定"), "부정")
        self.assertEqual(korean_lang.hanja_run_to_hangul("不安"), "불안")
        self.assertEqual(korean_lang.hanja_run_to_hangul("六月"), "유월")

        # Phonological Revised Romanization rules
        self.assertEqual(korean_lang.romanize_korean("사랑을"), "sarangeul")
        self.assertEqual(korean_lang.romanize_korean("음악"), "eumak")
        self.assertEqual(korean_lang.romanize_korean("같이"), "gachi")
        self.assertEqual(korean_lang.romanize_korean("국민"), "gungmin")
        self.assertEqual(korean_lang.romanize_korean("입니다"), "imnida")
        self.assertEqual(korean_lang.romanize_korean("좋다"), "jota")
        self.assertEqual(korean_lang.romanize_korean("신라"), "silla")
        self.assertEqual(korean_lang.romanize_korean("愛情을 맹세해 baby"), "aejeongeul maengsehae baby")

    def test_korean_ruby_annotation_ass_and_nico_renderer(self) -> None:
        raw_ko = "[00:00.50]愛[00:00.80]情[00:01.10]을 [00:01.40]運[00:01.70]命[00:02.00]의 [00:02.30]밤[00:02.80]\n"
        annotated, warns = readings.annotate(raw_ko, "kana")
        self.assertIn("@Ruby1=愛情,애정", annotated)
        self.assertIn("@Ruby2=運命,운명", annotated)

        rows = dr.build_dual_ruby(annotated)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].lang, "ko")
        hanja_spans = [s for s in rows[0].spans if s.is_kanji]
        self.assertEqual([(s.surface, s.top_kana) for s in hanja_spans], [("愛情", "애정"), ("運命", "운명")])
        self.assertIn("aejeongeul", rows[0].full_romaji)
        self.assertIn("unmyeongui", rows[0].full_romaji)

        # ASS generation places Hangul ruby above Hanja + Korean Romanization below
        ass_text, _ = karaoke.make_ass(annotated, karaoke.Style(reading="both"))
        self.assertIn("애정", ass_text)
        self.assertIn("운명", ass_text)
        self.assertIn("aejeongeul", ass_text)

        # Native NicoKara renderer renders Korean Hanja + Hangul ruby + Romanization without errors
        _ensure_qt()
        cfg = n3_model.default_config()
        cfg.reading = "both"
        comp = nico_renderer.NicoFrameCompositor(annotated, cfg, width=960, height=540)
        img = comp.render_preview_image(1.2)
        self.assertEqual((img.width(), img.height()), (960, 540))
        # Confirm non-transparent subtitle pixels were actually drawn
        raw_bytes = comp.render_overlay_rgba_bytes(1.2)
        self.assertTrue(any(b > 0 for b in raw_bytes[3::4]))

    def test_personal_dict_accepts_korean_hangul_entries(self) -> None:
        _ensure_qt()
        from qt_ui.lyrics_extras import PersonalDictDialog

        with TemporaryDirectory() as tmp:
            fake_settings = Path(tmp) / "settings.json"
            with patch.object(lyric_files, "SETTINGS", fake_settings), patch.object(lyric_files, "LEGACY_SETTINGS", fake_settings):
                dlg = PersonalDictDialog()
                dlg.edit.setPlainText("空門=そらかど\n愛情=애정\n運命=운명")
                entries, err = dlg._parse_editor_entries()
                self.assertEqual(err, "")
                self.assertEqual(entries, {"空門": "そらかど", "愛情": "애정", "運命": "운명"})

    def test_multilang_auto_align_zh_en_ko(self) -> None:
        with TemporaryDirectory() as tmp:
            wav = _make_pulsed_vocal_wav(
                Path(tmp) / "vocals.wav",
                [
                    (0.30, 0.70, 260.0),
                    (0.80, 1.25, 310.0),
                    (1.35, 1.80, 350.0),
                    (1.90, 2.35, 390.0),
                    (2.45, 2.95, 330.0),
                    (3.05, 3.55, 290.0),
                ],
                duration=4.0,
            )

            # 1. Chinese (zh)
            zh_lrc = "[00:00.25]夜空中最亮的星\n"
            self.assertEqual(mla.detect_language(zh_lrc), "zh")
            zh_aligned = at.auto_align(zh_lrc, wav, lang="zh")
            zh_toks = [t for t in zh_aligned.lines[0].tokens if t.start is not None]
            self.assertEqual(len(zh_toks), 7)
            self.assertTrue(all(a.start <= b.start for a, b in zip(zh_toks, zh_toks[1:])))
            self.assertEqual(zh_toks[0].kana, "ye")

            # 2. English (en) - word level vs syllable level
            en_lrc = "[00:00.25]Love you forever tonight\n"
            self.assertEqual(mla.detect_language(en_lrc), "en")
            en_word = at.auto_align(en_lrc, wav, lang="en", en_unit="word")
            en_words = [t.text for t in en_word.lines[0].tokens if t.start is not None]
            self.assertEqual(en_words, ["Love", "you", "forever", "tonight"])

            en_syl = at.auto_align(en_lrc, wav, lang="en", en_unit="syllable")
            en_syls = [t.text for t in en_syl.lines[0].tokens if t.start is not None]
            self.assertGreater(len(en_syls), len(en_words))

            # 3. Korean Hanja-Hangul mixed (ko)
            ko_lrc = "[00:00.25]愛情을 노래해\n"
            self.assertEqual(mla.detect_language(ko_lrc), "ko")
            ko_aligned = at.auto_align(ko_lrc, wav, lang="ko")
            ko_toks = [t for t in ko_aligned.lines[0].tokens if t.start is not None]
            self.assertEqual([t.text for t in ko_toks], ["愛", "情", "을", "노", "래", "해"])
            self.assertEqual(ko_toks[0].kana, "애")
            self.assertEqual(ko_toks[1].kana, "정")
            self.assertTrue(all(a.start <= b.start for a, b in zip(ko_toks, ko_toks[1:])))


class TestPrAeAutoMerge(unittest.TestCase):
    """Task 4: PR / AE subtitle auto-merge."""

    def test_ae_and_pr_auto_merge_with_v2_alpha_mov(self) -> None:
        _ensure_qt()
        with TemporaryDirectory() as tmp:
            td = Path(tmp)
            vid = _make_tiny_video(td / "clip.mp4", duration=1.5, width=320, height=180, fps=24)
            aud = _make_pulsed_vocal_wav(td / "song.wav", [(0.2, 1.2, 300.0)], duration=1.5)
            lrc = td / "song.lrc"
            lrc.write_text("[00:00.20]愛[00:00.60]情[00:01.00]을\n@Ruby1=愛情,애정\n", encoding="utf-8")

            # Build a minimal MAD project IR
            proj = ir.new_empty_project(name="测试合并工程")
            proj["fps"] = {"num": 24, "den": 1}
            proj["resolution"] = {"width": 320, "height": 180}
            proj["duration_sec"] = 1.5
            proj["duration_frames"] = 36
            proj["media"]["videos"] = [{"id": "v1", "path": str(vid), "original": str(vid), "width": 320, "height": 180, "duration_frames": 36, "duration_sec": 1.5}]
            proj["tracks"]["video"] = [{"id": "V1", "name": "主视频轨", "locked": False, "muted": False, "clips": [{"id": "c001", "source": 0, "start": 0, "frame": 0, "length": 36, "shot": "S1", "effect": "cut", "scale": 100.0, "opacity": 1.0, "lyric": ""}]}]
            proj["tracks"]["audio"] = [{"id": "A1", "name": "原唱", "role": "main", "path": str(aud), "original": str(aud), "offset_sec": 0.0, "source_in_sec": 0.0, "duration_sec": 1.5, "gain_db": 0.0, "mute": False, "solo": False}]

            # 1. AE Auto-Merge
            ae_out = td / "merged_ae.jsx"
            ae_res = nle_merge.export_merged_ae_jsx(
                lrc, ae_out, mad_project=proj, style_kwargs={"reading": "both"}, overwrite=False
            )
            self.assertTrue(ae_res["ok"])
            self.assertTrue(ae_out.is_file())
            jsx_body = ae_out.read_text(encoding="utf-8-sig")
            self.assertIn("buildSubtitleComp", jsx_body)
            self.assertIn("MASTER 60fps", jsx_body)
            self.assertIn("master.layers.add(subComp)", jsx_body)
            self.assertIn("app.beginUndoGroup", jsx_body)
            # Refuses overwrite when overwrite=False
            with self.assertRaises(FileExistsError):
                nle_merge.export_merged_ae_jsx(lrc, ae_out, mad_project=proj, overwrite=False)

            # 2. PR Auto-Merge WITH real transparent Alpha QuickTime .mov V2 track
            pr_dir = td / "pr_merged"
            cfg = n3_model.default_config()
            cfg.reading = "both"
            pr_res = nle_merge.export_merged_pr_bundle(
                lrc,
                pr_dir,
                mad_project=proj,
                nico_config=cfg,
                style_kwargs={"reading": "both"},
                render_alpha_mov=True,
            )
            self.assertTrue(pr_res["ok"])
            self.assertTrue(pr_res["has_v2_subtitle_track"])
            self.assertTrue(Path(pr_res["alpha_mov"]).is_file())
            self.assertGreater(Path(pr_res["alpha_mov"]).stat().st_size, 1000)
            self.assertTrue(Path(pr_res["srt"]).is_file())
            self.assertIn("愛情을", Path(pr_res["srt"]).read_text(encoding="utf-8-sig"))
            self.assertTrue(Path(pr_res["ae_jsx"]).is_file())
            self.assertTrue(Path(pr_res["pr_jsx"]).is_file())

            for key in ("pr_xml", "pr_jsx"):
                self.assertNotIn(".export-", Path(pr_res[key]).read_text(encoding="utf-8-sig"))
            original = {p.name: p.stat().st_mtime_ns for p in pr_dir.iterdir()}
            with self.assertRaises(FileExistsError):
                nle_merge.export_merged_pr_bundle(lrc, pr_dir, mad_project=proj)
            self.assertEqual(original, {p.name: p.stat().st_mtime_ns for p in pr_dir.iterdir()})
            checks = iter([False, True])
            with self.assertRaises(InterruptedError):
                nle_merge.export_merged_pr_bundle(lrc, td / "cancel", mad_project=proj,
                                                  cancelled=lambda: next(checks))
            self.assertFalse(list((td / "cancel").iterdir()))

            # Validate FCP7 XML structure: V1 + V2 (straight alpha) + lyric markers
            root = ET.parse(pr_res["pr_xml"]).getroot()
            vtracks = root.findall("./sequence/media/video/track")
            self.assertEqual(len(vtracks), 2)
            self.assertEqual(vtracks[1].findtext("./clipitem/alphatype"), "straight")
            markers = root.findall("./sequence/marker")
            self.assertTrue(any("愛情을" in (m.findtext("name") or "") for m in markers))


class TestExportUploadButton(unittest.TestCase):
    """Task 5: Export page Bilibili upload button & customizable URL persistence."""

    def test_upload_url_validation_persistence_and_open_button(self) -> None:
        _ensure_qt()
        from qt_ui.karaoke_studio import (
            DEFAULT_UPLOAD_URL,
            Delivery,
            load_upload_url,
            normalize_upload_url,
            save_upload_url,
        )

        # Validation
        self.assertEqual(normalize_upload_url("member.bilibili.com/platform/upload/video/frame"), DEFAULT_UPLOAD_URL)
        with self.assertRaises(ValueError):
            normalize_upload_url("")
        with self.assertRaises(ValueError):
            normalize_upload_url("javascript:alert(1)")
        with self.assertRaises(ValueError):
            normalize_upload_url("file:///C:/Windows/System32")

        with TemporaryDirectory() as tmp:
            fake_settings = Path(tmp) / "settings.json"
            with patch.object(lyric_files, "SETTINGS", fake_settings), patch.object(lyric_files, "LEGACY_SETTINGS", fake_settings):
                self.assertEqual(load_upload_url(), DEFAULT_UPLOAD_URL)

                ctx = ws.ProjectContext()
                shell = Mock()
                deliv = Delivery(ctx, shell)
                self.assertTrue(hasattr(deliv, "btn_upload"))
                self.assertTrue(hasattr(deliv, "btn_upload_cfg"))
                self.assertIn("bilibili.com", deliv.btn_upload.toolTip())

                # Custom URL saves & persists & opens in browser via QDesktopServices
                custom = save_upload_url("https://studio.youtube.com/channel/upload")
                self.assertEqual(load_upload_url(), custom)
                deliv._refresh_upload_tooltip()
                self.assertIn("studio.youtube.com", deliv.btn_upload.toolTip())

                with patch.object(QtGui.QDesktopServices, "openUrl", return_value=True) as mock_open:
                    ok = deliv.open_upload_page()
                    self.assertTrue(ok)
                    mock_open.assert_called_once()
                    called_url = mock_open.call_args[0][0].toString()
                    self.assertEqual(called_url, "https://studio.youtube.com/channel/upload")


if __name__ == "__main__":
    unittest.main()
