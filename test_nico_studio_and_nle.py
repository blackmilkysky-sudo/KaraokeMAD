"""Automated tests for native NicoKara gradient/dual-outline studio, .n3proj I/O, and local NLE options."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent
for _p in (str(ROOT), str(ROOT / "mad"), str(ROOT / "vendor"), str(ROOT / "audio_vendor"), str(ROOT / "ui_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import numpy as np
from PySide6 import QtWidgets as W

import delivery
import karaoke
import layout as n3_layout
import n3_model
import nico_renderer
import nle_launcher
import song_runner
import styles
import subtitle_pixels
import workflow_state as ws

app = W.QApplication.instance() or W.QApplication([])


class NicoStudioAndNleTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="nico_nle_test_", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)

    def test_nle_detection_and_dry_run_launcher(self):
        env = ws.detect_environment()
        tools = env["tools"]
        for key in ("after_effects", "premiere", "audition", "davinci", "nicokara"):
            self.assertIn(key, tools)
        avail = nle_launcher.available_tools()
        self.assertEqual([t["key"] for t in avail], ["after_effects", "premiere", "audition", "davinci", "nicokara"])

        # Dry-run launch with explicit synthetic executable succeeds without spawning processes
        fake_exe = self.d / "FakeApp.exe"
        fake_exe.write_bytes(b"MZ")
        fake_proj = self.d / "proj.xml"
        fake_proj.write_text("<xmeml/>", encoding="utf-8")
        for key in ("after_effects", "premiere", "audition", "davinci"):
            res = nle_launcher.launch_tool(key, fake_proj, executable=fake_exe, dry_run=True)
            self.assertTrue(res["ok"], res)
            self.assertEqual(Path(res["executable"]), fake_exe.resolve())

        # Missing tool reports needs_setup=True cleanly
        with patch.object(nle_launcher, "find_tool_executable", return_value=""):
            miss = nle_launcher.launch_tool("davinci", fake_proj, dry_run=True)
            self.assertFalse(miss["ok"])
            self.assertTrue(miss.get("needs_setup"))

    def test_n3_model_standalone_roundtrip_and_styles_compat(self):
        lrc = self.d / "song.lrc"
        lrc.write_text(
            "[00:01.00]夢[00:01.40]見[00:01.80]鳥[00:02.20]\n"
            "[00:02.50]空[00:03.00]へ[00:03.60]\n"
            "@Ruby1=夢,ゆめ\n@Ruby2=鳥,とり\n@Ruby3=空,そら\n",
            encoding="utf-8",
        )
        cfg = n3_model.default_config()
        preset = cfg.active_preset
        preset.name = "测试渐变双描边"
        preset.main_font.size = 82
        preset.main_font.edge1 = 6
        preset.main_font.use_edge2 = True
        preset.main_font.edge2 = 4
        preset.brushes["before_fill"] = n3_model.BrushSpec(
            "gradient",
            "#FFFFFF",
            [n3_model.GradientStop(0.0, "#FFFFFF"), n3_model.GradientStop(1.0, "#99EEFF")],
        )
        preset.brushes["after_fill"] = n3_model.BrushSpec(
            "gradient",
            "#FF44AA",
            [
                n3_model.GradientStop(0.0, "#FFCCEE"),
                n3_model.GradientStop(0.5, "#FF5599"),
                n3_model.GradientStop(1.0, "#8833FF"),
            ],
        )
        preset.brushes["before_edge2"] = n3_model.BrushSpec("solid", "#112233")
        cfg.layout.mode = "dual_stagger"
        cfg.layout.fade_in_ms = 200

        out = self.d / "standalone.n3proj"
        out_p, notes = n3_model.save_n3proj(cfg, lrc, out)
        self.assertEqual(out_p, out.resolve())
        self.assertFalse(notes)

        # Must refuse overwrite by default
        with self.assertRaises(FileExistsError):
            n3_model.save_n3proj(cfg, lrc, out)

        # Must validate against legacy styles._read_project and layout.load_project
        proj, _raw = styles._read_project(out)
        self.assertEqual(len(proj["LyricsFonts"]), len(cfg.presets))
        lay_proj = n3_layout.load_project(out)
        self.assertEqual(lay_proj["SourceLyricsInfos"][0]["AtTagsForSave"], "@Ruby1=夢,ゆめ\n@Ruby2=鳥,とり\n@Ruby3=空,そら")

        # Round-trip load via n3_model.load_n3proj
        reloaded = n3_model.load_n3proj(out)
        rp = reloaded.active_preset
        self.assertEqual(rp.name, "测试渐变双描边")
        self.assertEqual(rp.main_font.size, 82)
        self.assertEqual(rp.main_font.edge1, 6)
        self.assertTrue(rp.main_font.use_edge2)
        self.assertEqual(rp.main_font.edge2, 4)
        self.assertEqual(rp.brush("after_fill").mode, "gradient")
        self.assertEqual(len(rp.brush("after_fill").stops), 3)
        self.assertEqual(rp.brush("after_fill").stops[2].color, "#8833FF")
        self.assertEqual(rp.brush("before_edge2").solid_color, "#112233")
        self.assertEqual(reloaded.layout.mode, "dual_stagger")
        self.assertEqual(reloaded.layout.fade_in_ms, 200)

    def test_n3_model_template_cloning_preserves_extra_entries(self):
        lrc = self.d / "song.lrc"
        lrc.write_text("[00:00.50]空[00:01.00]へ[00:01.50]\n@Ruby1=空,そら\n", encoding="utf-8")
        tpl = self.d / "tpl.n3proj"
        base_cfg = n3_model.default_config()
        n3_model.save_n3proj(base_cfg, lrc, tpl)
        # Inject an extra untouched ZIP entry into template
        with ZipFile(tpl, "a") as zf:
            zf.writestr("custom_extra", b"keep-me-intact")
        tpl_bytes_before = tpl.read_bytes()

        edited = n3_model.load_n3proj(tpl)
        edited.active_preset.brushes["after_fill"] = n3_model.BrushSpec(
            "gradient", "#FFAA00", [n3_model.GradientStop(0.0, "#FFEE55"), n3_model.GradientStop(1.0, "#FF4400")]
        )
        out = self.d / "cloned.n3proj"
        n3_model.save_n3proj(edited, lrc, out, template_path=tpl)

        self.assertEqual(tpl.read_bytes(), tpl_bytes_before)
        with ZipFile(out, "r") as zf:
            self.assertEqual(zf.read("custom_extra"), b"keep-me-intact")
        styles._read_project(out)
        reloaded = n3_model.load_n3proj(out)
        self.assertEqual(reloaded.active_preset.brush("after_fill").stops[-1].color, "#FF4400")

    def test_nico_renderer_sweep_dual_outline_and_cuedots(self):
        lrc_text = (
            "[00:03.00]夢[00:03.50]見[00:04.00]鳥[00:04.50](声)[00:05.00]\n"
            "@Ruby1=夢,ゆめ\n@Ruby2=鳥,とり\n"
        )
        cfg = n3_model.default_config()
        cfg.auto_cue_dots = True
        cfg.reading = "both"
        cfg.active_preset.main_font.use_edge2 = True
        cfg.active_preset.main_font.edge1 = 5
        cfg.active_preset.main_font.edge2 = 3
        cfg.active_preset.brushes["before_fill"] = n3_model.BrushSpec("solid", "#FFFFFF")
        cfg.active_preset.brushes["after_fill"] = n3_model.BrushSpec(
            "gradient",
            "#FF1144",
            [n3_model.GradientStop(0.0, "#FF2200"), n3_model.GradientStop(1.0, "#FF00AA")],
        )
        roles = {
            "version": 1,
            "roles": [{"id": "harm", "name": "和声", "before": "#AAFFAA", "after": "#00EE44"}],
            "assignments": {},
            "inline_harmony_role": "harm",
        }
        comp = nico_renderer.NicoFrameCompositor(lrc_text, cfg, width=640, height=360, singer_roles=roles)
        # Verify offscreen QPA loads a real Windows CJK font file instead of tofu fallback
        resolved_fam = nico_renderer._resolve_qt_font_family("Meiryo UI", "Bold")
        self.assertTrue(resolved_fam)
        self.assertIn(resolved_fam, set(nico_renderer.QtGui.QFontDatabase.families()))
        self.assertEqual(len(comp.plates), 1)
        self.assertIsNotNone(comp.plates[0].cue_dots)

        def _rgba(t: float) -> np.ndarray:
            return np.frombuffer(comp.render_overlay_rgba_bytes(t), dtype=np.uint8).reshape(360, 640, 4)

        red_px = lambda a: int(((a[:, :, 0] > 175) & (a[:, :, 1] < 80) & (a[:, :, 3] > 180)).sum())
        green_px = lambda a: int(((a[:, :, 1] > 175) & (a[:, :, 0] < 90) & (a[:, :, 3] > 180)).sum())
        opaque_px = lambda a: int((a[:, :, 3] > 180).sum())

        # During countdown before 3.0s (after 0.25s fade-in finishes at 1.75s): plate + cue dots fully opaque
        f_pre = _rgba(2.0)
        self.assertGreater(opaque_px(f_pre), 500)

        # Mid sweep at 3.8s: red sung pixels on left, unsung on right
        f_mid = _rgba(3.8)
        self.assertGreater(red_px(f_mid), 150)

        # End of line at 5.1s: full red gradient on main + green harmony pixels on '(声)'!
        f_end = _rgba(5.1)
        self.assertGreater(red_px(f_end), red_px(f_mid))
        self.assertGreater(green_px(f_end), 40)

    def test_native_qc_slot_handover_and_real_overlap(self):
        cfg = n3_model.default_config()
        cfg.layout.mode = "single_bottom"
        cfg.reading = "none"
        cfg.auto_cue_dots = False
        lines = "[00:01.00]AAA[00:02.00]\n[00:02.20]BBB[00:03.00]"
        comp = nico_renderer.NicoFrameCompositor(lines, cfg)
        self.assertEqual(comp.plates[0].end_sec, comp.plates[1].begin_sec)
        self.assertEqual(comp._active_indices(2.0), [1])
        self.assertFalse(subtitle_pixels.inspect_nico(lines, cfg)["findings"])
        overlap = lines.replace("02.00", "02.50")
        report = subtitle_pixels.inspect_nico(overlap, cfg, max_samples=1)
        self.assertEqual(len(report["samples"]), 1)
        collision, = [i for i in report["findings"] if i["code"] == "collision"]
        self.assertEqual((collision["line"], collision["seconds"]), (2, 2.35))

    def test_native_qc_explicit_cue_ruby_and_missing_content(self):
        cfg = n3_model.default_config()
        cfg.auto_cue_dots = True
        cfg.reading = "both"
        text = "[00:03.00]⚪⚪[00:03.60]夢[00:04.00]見[00:05.00]\n@Ruby1=夢,ゆめ"
        plate, = nico_renderer.NicoFrameCompositor(text, cfg).plates
        self.assertIsNone(plate.cue_dots)
        self.assertTrue(plate.text.startswith("⚪⚪"))
        self.assertFalse(subtitle_pixels.inspect_nico(text, cfg)["findings"])
        cfg.auto_cue_dots = False
        cfg.reading = "none"
        cfg.layout.auto_fit = False
        broken = ("[00:01.00]" + "夢" * 40 + "[00:02.00]\nmissing timing\n"
                  "[00:04.00]abc\U0010fffd[00:05.00]\n[00:07.00]\u200b[00:08.00]")
        report = subtitle_pixels.inspect_nico(broken, cfg)
        locations = {(i["code"], i["line"]) for i in report["findings"]}
        self.assertTrue({("edge_touch", 1), ("incomplete_lyrics", 2), ("missing_glyph", 3),
                         ("no_visible_glyph", 4)} <= locations, locations)
        self.assertEqual(report["blocking_count"], len(report["findings"]))

    def test_native_qc_detects_dropped_line_even_with_visible_neighbour(self):
        cfg = n3_model.default_config()
        cfg.layout.mode = "dual_center"
        cfg.auto_cue_dots = False
        text = "[00:01.00]AAA[00:03.00]\n[00:02.00]BBB[00:04.00]"
        cls = nico_renderer.NicoFrameCompositor
        with patch.object(cls, "_active_indices", return_value=[1]):
            report = subtitle_pixels.inspect_nico(text, cfg)
        lost, = [i for i in report["findings"] if i["code"] == "empty_frame"]
        self.assertEqual((lost["line"], lost["seconds"]), (1, 2.0))

    def test_native_qc_real_video_size_and_short_background(self):
        video = self.d / "background.mp4"
        karaoke.ffmpeg(["-f", "lavfi", "-i", "color=s=640x360:r=24:d=1", "-c:v", "libx264",
                        video.name], self.d)
        cfg = n3_model.default_config()
        report = nico_renderer.inspect_pixels_subprocess("[00:00.20]abc[00:02.00]", cfg, video)
        self.assertEqual((report["engine"], report["width"], report["height"]), ("nico", 640, 360))
        self.assertIn("past_video_end", [i["code"] for i in report["findings"]])
        invalid = self.d / "invalid.mp4"
        invalid.write_bytes(b"invalid")
        with self.assertRaisesRegex(ValueError, "画面尺寸"):
            nico_renderer.probe_video_stream(invalid)

    def test_native_qc_reports_missing_fonts(self):
        cfg = n3_model.default_config()
        cfg.cue_font_file = str(self.d / "not-installed.ttf")
        cfg.active_preset.main_font.font_name = "Does Not Exist 95675"
        report = subtitle_pixels.inspect_nico("[00:01.00]AAA[00:03.00]", cfg)
        self.assertIn("missing_cue_font", [f["code"] for f in report["findings"]])
        self.assertTrue(any("回退字体" in w for w in report["warnings"]))

    def test_delivery_with_nico_gradient_engine_end_to_end(self):
        v = self.d / "bg.mp4"
        karaoke.ffmpeg(["-f", "lavfi", "-i", "color=c=0x102038:s=640x360:r=24:d=1.2", "-c:v", "libx264", v.name], self.d)
        tracks = {}
        for i, key in enumerate(("on", "off")):
            tracks[key] = self.d / f"{key}.flac"
            karaoke.ffmpeg(["-f", "lavfi", "-i", f"sine=f={420 + i * 180}:d=1.2", tracks[key].name], self.d)
        lrc = self.d / "s.lrc"
        lrc.write_text("[00:00.20]歌声[00:01.00]\n@Ruby1=歌,うた\n", encoding="utf-8")

        cfg = n3_model.default_config()
        out_dir = self.d / "delivered"
        files = delivery.deliver(v, tracks, out_dir, fmt="mkv", nico_config=cfg, nico_lrc=lrc)
        self.assertEqual(set(files.keys()), {"karaoke_on", "karaoke_off"})
        for p in files.values():
            self.assertTrue(Path(p).is_file())

        def _vhash(path: str | Path) -> bytes:
            return karaoke.ffmpeg(["-i", str(path), "-map", "0:v:0", "-c", "copy", "-f", "hash", "-"], self.d)

        # Both versions share the exact same single-encoded NicoKara video stream, different from raw bg
        self.assertEqual(_vhash(files["karaoke_on"]), _vhash(files["karaoke_off"]))
        self.assertNotEqual(_vhash(files["karaoke_on"]), _vhash(v))

    def test_qt_step5_studio_and_local_nle_options(self):
        from qt_ui.pages import ExportPage, NicoKaraPage, ProjectPage
        from qt_ui import workflow_tools

        ctx = ws.ProjectContext()
        ctx.project_dir = self.d
        ctx.project_file = self.d / "demo.project.json"
        lrc = self.d / "demo.lrc"
        lrc.write_text("[00:00.50]空[00:01.20]へ[00:02.00]\n@Ruby1=空,そら\n", encoding="utf-8")
        ctx.update(timed_lrc=str(lrc), lyrics_file=str(lrc), export_dir=str(self.d / "exports"))
        shell = Mock()

        page5 = NicoKaraPage(ctx, shell)
        studio = page5.karaoke
        self.assertIsNotNone(studio._compositor)
        # Switch preset and verify config persists into ctx.extras["nicokara_studio"]
        studio.preset_combo.setCurrentIndex(2)
        app.processEvents()
        saved = ctx.get_extra("nicokara_studio")
        self.assertIsInstance(saved, dict)
        self.assertEqual(saved["active_preset_index"], 2)
        self.assertIn("存入工程", studio.save_state.text())
        with patch.object(ctx, "save", side_effect=PermissionError("locked")):
            studio._nico_cfg.active_preset.main_font.size = 81
            studio.nico_config()
            self.assertIn("未写入", studio.save_state.text())
        studio.nico_config()
        self.assertIn("存入工程", studio.save_state.text())

        # Toggle dual outline & edit size
        studio.sw_edge2.setChecked(True)
        studio.edge2.setValue(5)
        studio.size.setValue(80)
        app.processEvents()
        self.assertEqual(studio.nico_config(persist=False).active_preset.main_font.size, 80)
        self.assertEqual(studio.nico_config(persist=False).active_preset.main_font.edge2, 5)

        # Export brand-new standalone .n3proj without template via Studio.save(True)
        out_n3 = self.d / "exports" / "studio_out.n3proj"
        with patch.object(W.QFileDialog, "getSaveFileName", return_value=(str(out_n3), "")):
            studio.save(True)
        self.assertTrue(out_n3.is_file())
        styles._read_project(out_n3)

        # Step 7 ExportPage & Delivery controls
        page7 = ExportPage(ctx, shell)
        self.assertIn("尚未选择", page7.karaoke.version_summary.text())
        page7.karaoke.expected_files = {"karaoke_on", "karaoke_off"}
        page7.karaoke.finish({"karaoke_off": str(out_n3)}, "")
        self.assertIn("不符", page7.karaoke.message.text())
        self.assertEqual(page7.karaoke.sub_engine.currentData(), "nico")
        self.assertFalse(page7.karaoke.sw_open_nle.isChecked())  # Opt-in default False!
        self.assertGreaterEqual(page7.karaoke.nle_combo.count(), 5)
        self.assertTrue(hasattr(page7, "btn_open_local_nle"))

        # Step 1 ProjectPage has local tool launcher
        page1 = ProjectPage(ctx, shell)
        self.assertTrue(hasattr(page1, "_launch_selected_tool"))

        # song_runner plan_song exposes local_nle_tools and run_song respects opt-in open_in
        manifest = ctx.to_dict()
        plan = song_runner.plan_song(manifest, base_dir=self.d)
        self.assertIn("local_nle_tools", plan)
        self.assertEqual(len(plan["local_nle_tools"]), 5)

        called = []
        run_dir = self.d / "runner_out"
        res_run = song_runner.run_song(
            manifest,
            run_dir,
            base_dir=self.d,
            export_ae_jsx=True,
            open_in="ae",
            executors={"open_in": lambda tool, fpath: (called.append((tool, fpath)), {"ok": True, "tool": tool, "file": fpath})[1]},
        )
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][0], "after_effects")
        self.assertTrue(str(called[0][1]).lower().endswith(".jsx"))
        self.assertTrue(res_run.get("local_nle_launch", {}).get("ok"))

        # Runner GUI dialog exposes opt-in open_in combo defaulting to ""
        runner_dlg = workflow_tools.Runner(page1)
        self.assertEqual(runner_dlg.open_in.currentData(), "")

        page5.cleanup()

    def test_cross_step_automatic_file_flow_without_step1_project(self):
        """Uploading lyrics or audio in ANY step (even without Step 1 project) flows automatically to ALL steps."""
        from qt_ui.pages import AudioPage, ExportPage, LyricsPage, NicoKaraPage, ProjectPage, TimingPage

        ctx = ws.ProjectContext()  # Pure shortcut mode: NO project_dir, NO project_file!
        shell = Mock()

        lrc_a = self.d / "song_a.lrc"
        lrc_a.write_text("[00:01.00]空[00:01.50]へ[00:02.00]\n@Ruby1=空,そら\n", encoding="utf-8")
        lrc_b = self.d / "song_b.lrc"
        lrc_b.write_text("[00:00.50]夢[00:01.00]見[00:01.50]鳥[00:02.00]\n@Ruby1=夢,ゆめ\n", encoding="utf-8")
        plain_c = self.d / "song_c.txt"
        plain_c.write_text("新しい歌詞\n二行目\n", encoding="utf-8")
        aud_a = self.d / "song_a.wav"
        karaoke.ffmpeg(["-f", "lavfi", "-i", "sine=f=440:d=1", aud_a.name], self.d)
        aud_voc = self.d / "song_b_vocals.wav"
        karaoke.ffmpeg(["-f", "lavfi", "-i", "sine=f=520:d=1", aud_voc.name], self.d)

        p1 = ProjectPage(ctx, shell)
        p2 = AudioPage(ctx, shell)
        p3 = LyricsPage(ctx, shell)
        p4 = TimingPage(ctx, shell)
        p5 = NicoKaraPage(ctx, shell)
        p7 = ExportPage(ctx, shell)
        try:
            def _flush():
                for _ in range(4):
                    app.processEvents()

            # 1) Upload timed LRC in Step 3 -> flows to Steps 1, 2, 4, 5, 7
            p3.open_file(lrc_a)
            _flush()
            self.assertEqual(Path(ctx.lyrics_file), lrc_a.resolve())
            self.assertEqual(Path(ctx.timed_lrc), lrc_a.resolve())
            self.assertEqual(Path(p2.f_lrc.path()), lrc_a.resolve())
            self.assertEqual(Path(p4.workbench.lyrics_path), lrc_a.resolve())
            self.assertEqual(Path(p5.karaoke.lrc.path()), lrc_a.resolve())
            self.assertIn("song_a.lrc", p7.karaoke.message.text())

            # 2) Upload a different timed LRC in Step 5 -> flows BACK to Steps 2, 3, 4, 7
            p5.karaoke.lrc.set_path(str(lrc_b), emit=True)
            _flush()
            self.assertEqual(Path(ctx.timed_lrc), lrc_b.resolve())
            self.assertEqual(Path(ctx.lyrics_file), lrc_b.resolve())
            self.assertEqual(p3.path, lrc_b.resolve())
            self.assertIn("夢", p3.edit.toPlainText())
            self.assertEqual(Path(p4.workbench.lyrics_path), lrc_b.resolve())
            self.assertEqual(Path(p2.f_lrc.path()), lrc_b.resolve())

            # 3) Upload plain untimed lyrics + vocals audio in Step 4 -> flows to Steps 2, 3, 5, 7 & clears stale timed_lrc
            p4.workbench.load_lyrics(plain_c, silent=False)
            p4.workbench.load_audio(aud_voc, silent=False)
            _flush()
            self.assertEqual(Path(ctx.lyrics_file), plain_c.resolve())
            self.assertEqual(ctx.timed_lrc, "")
            self.assertEqual(Path(ctx.vocals_audio), aud_voc.resolve())
            self.assertEqual(p3.path, plain_c.resolve())
            self.assertIn("新しい歌詞", p3.edit.toPlainText())
            self.assertEqual(Path(p3.dual_preview.audio_path), aud_voc.resolve())
            self.assertEqual(Path(p2.f_voc.path()), aud_voc.resolve())
            self.assertEqual(Path(p2.f_lrc.path()), plain_c.resolve())

            # 4) Upload source audio & LRC in Step 2 -> flows to Steps 3, 4, 5
            p2.f_main_src.set_path(str(aud_a), emit=True)
            p2.f_lrc.set_path(str(lrc_a), emit=True)
            _flush()
            self.assertEqual(Path(ctx.source_audio), aud_a.resolve())
            self.assertEqual(p3.path, lrc_a.resolve())
            self.assertEqual(Path(p4.workbench.lyrics_path), lrc_a.resolve())
            self.assertEqual(Path(p5.karaoke.lrc.path()), lrc_a.resolve())

            # 5) Unsaved edits in Step 3 are NEVER silently clobbered when another step loads a file
            p3.edit.setPlainText("未保存的手工修改稿")
            p5.karaoke.lrc.set_path(str(lrc_b), emit=True)
            _flush()
            self.assertEqual(p3.edit.toPlainText(), "未保存的手工修改稿")
            self.assertEqual(Path(p4.workbench.lyrics_path), lrc_b.resolve())
            self.assertIsNotNone(p1)
        finally:
            p3.cleanup()
            p4.cleanup()
            p5.cleanup()

    def test_step5_audio_track_selector_and_stem_flow(self):
        """Step 5 music track buttons reflect live audio availability & Step 2 mix-instrumental defaults ON."""
        from qt_ui.pages import AudioPage, ExportPage, NicoKaraPage

        ctx = ws.ProjectContext()
        shell = Mock()
        p2 = AudioPage(ctx, shell)
        p5 = NicoKaraPage(ctx, shell)
        p7 = ExportPage(ctx, shell)
        try:
            def _flush():
                for _ in range(4):
                    app.processEvents()

            # Step 2 backing vocals mix-instrumental option defaults ON
            self.assertTrue(p2.sw_mix_inst.isChecked())
            self.assertFalse(p2.f_inst_for_bv.isHidden())
            p2.sw_mix_inst.setChecked(False, animate=False)
            self.assertTrue(p2.f_inst_for_bv.isHidden())
            p2.sw_mix_inst.setChecked(True, animate=False)

            # Initially no audio uploaded -> all 3 buttons greyed out + small hint shown
            studio = p5.karaoke
            self.assertFalse(studio.audio_track_btns["source"].isEnabled())
            self.assertFalse(studio.audio_track_btns["off"].isEnabled())
            self.assertFalse(studio.audio_track_btns["chorus"].isEnabled())
            self.assertFalse(studio.no_audio_hint.isHidden())

            # Create synthetic audio stems
            src_wav = self.d / "orig.wav"
            inst_wav = self.d / "instrumental.wav"
            cho_wav = self.d / "chorus_instrumental.wav"
            for fpath, freq in ((src_wav, 440), (inst_wav, 330), (cho_wav, 550)):
                karaoke.ffmpeg(["-f", "lavfi", "-i", f"sine=f={freq}:d=0.6", fpath.name], self.d)

            # Upload original song in Step 2 -> Step 5 '原曲' enabled & selected; hint hides; Step 7 'on' enabled
            p2.f_main_src.set_path(str(src_wav), emit=True)
            _flush()
            self.assertTrue(studio.audio_track_btns["source"].isEnabled())
            self.assertFalse(studio.audio_track_btns["off"].isEnabled())
            self.assertFalse(studio.audio_track_btns["chorus"].isEnabled())
            self.assertTrue(studio.no_audio_hint.isHidden())
            self.assertEqual(Path(studio.selected_audio_path()), src_wav.resolve())
            self.assertTrue(p7.karaoke.switches["on"].isEnabled())
            self.assertFalse(p7.karaoke.switches["off"].isEnabled())

            # Step 2 finishes Off Vocal + Chorus -> flows to Step 2 f_inst_for_bv, Step 5 all 3 buttons, Step 7 all 3 switches
            ctx.update(instrumental_audio=str(inst_wav), chorus_audio=str(cho_wav))
            _flush()
            self.assertEqual(Path(p2.f_inst_for_bv.path()), inst_wav.resolve())
            self.assertTrue(studio.audio_track_btns["off"].isEnabled())
            self.assertTrue(studio.audio_track_btns["chorus"].isEnabled())
            self.assertTrue(p7.karaoke.switches["off"].isEnabled())
            self.assertTrue(p7.karaoke.switches["chorus"].isEnabled())

            # Switching Step 5 track selector updates active preview audio path cleanly
            studio.select_audio_track("off")
            self.assertEqual(Path(studio.selected_audio_path()), inst_wav.resolve())
            studio.select_audio_track("chorus")
            self.assertEqual(Path(studio.selected_audio_path()), cho_wav.resolve())
        finally:
            p5.cleanup()

    def test_backing_vocals_mix_instrumental_toggle_and_reuse(self):
        """backing_vocals.extract_backing_vocals respects mix_instrumental=True (default) & False and reuses instrumental."""
        import backing_vocals as bv
        from scipy.io import wavfile

        sr = bv.SAMPLE_RATE
        t = np.linspace(0.0, 0.3, int(sr * 0.3), endpoint=False, dtype=np.float32)
        src_data = np.column_stack([0.3 * np.sin(2 * np.pi * 440 * t), 0.3 * np.sin(2 * np.pi * 440 * t)])
        voc_data = np.column_stack([0.1 * np.sin(2 * np.pi * 880 * t), 0.1 * np.sin(2 * np.pi * 880 * t)])
        inst_data = np.column_stack([0.2 * np.sin(2 * np.pi * 220 * t), 0.2 * np.sin(2 * np.pi * 220 * t)])

        src_p = self.d / "src.wav"
        voc_p = self.d / "vocals.wav"
        inst_p = self.d / "my_inst.wav"
        wavfile.write(str(src_p), sr, src_data)
        wavfile.write(str(voc_p), sr, voc_data)
        wavfile.write(str(inst_p), sr, inst_data)

        fake_kara = lambda arr, *_a, **_kw: (arr * 0.4, arr * 0.6, "Instrumental")

        with patch.object(bv.model_kit, "ready", return_value=True), patch.object(bv.sep, "run_mdx_array", side_effect=fake_kara):
            out_mix = self.d / "bv_mixed"
            r_mix = bv.extract_backing_vocals(
                src_p, out_mix, existing_vocals=voc_p, existing_instrumental=inst_p, mix_instrumental=True, export_au_sesx=False
            )
            self.assertTrue(r_mix["mixed_instrumental"])
            self.assertTrue(Path(r_mix["chorus_instrumental"]).is_file())
            self.assertTrue(Path(r_mix["backing_vocals"]).is_file())

            out_nomix = self.d / "bv_nomix"
            r_nomix = bv.extract_backing_vocals(
                src_p, out_nomix, existing_vocals=voc_p, existing_instrumental=inst_p, mix_instrumental=False, export_au_sesx=False
            )
            self.assertFalse(r_nomix["mixed_instrumental"])
            self.assertEqual(r_nomix["chorus_instrumental"], "")
            self.assertFalse((out_nomix / "chorus_instrumental.wav").exists())
            self.assertTrue(Path(r_nomix["backing_vocals"]).is_file())

    def test_layout_controls_persistence_n3_and_rendering(self):
        from qt_ui.karaoke_studio import Studio
        ctx = ws.ProjectContext()
        studio = Studio(ctx, Mock())
        self.addCleanup(studio.close)
        text = "[00:00.00]星空星空[00:02.00]\n[00:02.00]星空星空[00:04.00]\n"
        lrc = self.d / "spacing.lrc"
        lrc.write_text(text, encoding="utf-8")
        def render(cfg):
            cfg.reading = "none"
            comp = nico_renderer.NicoFrameCompositor(text, cfg, width=960, height=540)
            image = np.frombuffer(comp.render_overlay_rgba_bytes(1.3), dtype=np.uint8).reshape(540,960,4)
            return comp.plates, image[:,:,3]
        before, frame = render(n3_model.default_config())
        values = dict(lyrics_interval=12, line_space=96, horizontal_margin=152, vertical_margin=104)
        for key, val in values.items():
            getattr(studio, key).setValue(val)
        cfg = n3_model.NicoKaraConfig.from_dict(ctx.get_extra("nicokara_studio"))
        after, updated = render(cfg)
        self.assertFalse(np.array_equal(frame, updated))
        self.assertAlmostEqual(after[0].before_plate.width()-before[0].before_plate.width(), 18, delta=1)
        self.assertGreater(after[0].canvas_x, before[0].canvas_x + 20)
        self.assertAlmostEqual(after[0].canvas_y-before[0].canvas_y, -50, delta=1)
        self.assertAlmostEqual(after[1].canvas_y-before[1].canvas_y, -30, delta=1)
        out, _ = n3_model.save_n3proj(cfg, lrc, self.d / "layout.n3proj")
        imported = n3_model.load_n3proj(out)
        for key, val in values.items():
            self.assertEqual(getattr(imported.layout, key), val)
        studio.vertical_align.setCurrentIndex(1)
        studio.layout_mode.setCurrentIndex(studio.layout_mode.findData("single_bottom"))
        self.assertFalse(studio.line_space.isEnabled())
        self.assertFalse(studio.vertical_margin.isEnabled())
        studio._reset_spacing()
        for key in values:
            self.assertEqual(getattr(studio, key).value(), getattr(n3_model.NicoLayoutSpec(), key))
        self.assertEqual(studio.vertical_align.currentIndex(), 1)
        self.assertTrue(studio.import_n3proj_file(out, announce=False))
        self.assertEqual(studio.line_space.value(), 96)
        self.assertTrue(studio.line_space.isEnabled())
        self.assertTrue(studio.vertical_margin.isEnabled())
        cfg.layout.lyrics_interval = -4
        _, notes = n3_model.save_n3proj(cfg, lrc, self.d / "negative.n3proj")
        self.assertTrue(any("负字距" in n for n in notes))
        self.assertEqual(cfg.layout.lyrics_interval, -4)

    def test_custom_ruby_and_romaji_settings_and_pixels(self):
        """Step 5 independently customizes furigana and romaji fonts, sizes, edges, gaps, colors & sweep."""
        from qt_ui.pages import NicoKaraPage

        ctx = ws.ProjectContext()
        lrc = self.d / "ruby_rom.lrc"
        lrc.write_text("[00:00.20]夢[00:00.60]空[00:01.00]\n@Ruby1=夢,ゆめ\n@Ruby2=空,そら\n", encoding="utf-8")
        ctx.update(timed_lrc=str(lrc), lyrics_file=str(lrc))

        p5 = NicoKaraPage(ctx, Mock())
        try:
            studio = p5.karaoke
            studio.reading.setCurrentIndex(karaoke.READINGS.index("both"))
            studio.ruby_size.setValue(42)
            studio.ruby_edge1.setValue(4)
            studio.ruby_gap.setValue(10)
            studio.sw_ruby_sweep.setChecked(True)
            studio.sw_ruby_custom_color.setChecked(True)

            studio.romaji_size.setValue(36)
            studio.romaji_edge1.setValue(3)
            studio.romaji_gap.setValue(12)
            studio.romaji_case.setCurrentIndex(studio.romaji_case.findData("upper"))
            studio.sw_romaji_sweep.setChecked(False)
            studio.sw_romaji_custom_color.setChecked(True)
            app.processEvents()

            cfg = studio.nico_config(persist=True)
            pr = cfg.active_preset
            pr.ruby_before_color = "#FFEE00"
            pr.ruby_after_color = "#FF00CC"
            pr.romaji_before_color = "#00EE55"
            pr.romaji_after_color = "#FF0000"  # Should NOT appear because romaji_sweep=False!

            # Persistence round-trip check
            cfg2 = n3_model.NicoKaraConfig.from_dict(cfg.to_dict())
            self.assertEqual(cfg2.active_preset.ruby_font.size, 42)
            self.assertEqual(cfg2.active_preset.romaji_font.size, 36)
            self.assertEqual(cfg2.active_preset.romaji_case, "upper")
            self.assertFalse(cfg2.active_preset.romaji_sweep)
            self.assertEqual(cfg2.layout.lyrics_ruby_gap, 10)
            self.assertEqual(cfg2.layout.lyrics_romaji_gap, 12)

            # Pixel verification on rendered frames
            comp = nico_renderer.NicoFrameCompositor(lrc.read_text(encoding="utf-8"), cfg2, width=640, height=360)
            f_pre = np.frombuffer(comp.render_overlay_rgba_bytes(0.1), dtype=np.uint8).reshape(360, 640, 4)
            f_end = np.frombuffer(comp.render_overlay_rgba_bytes(1.1), dtype=np.uint8).reshape(360, 640, 4)

            yellow = lambda a: int(((a[:, :, 0] > 200) & (a[:, :, 1] > 190) & (a[:, :, 2] < 80) & (a[:, :, 3] > 180)).sum())
            magenta = lambda a: int(((a[:, :, 0] > 200) & (a[:, :, 1] < 80) & (a[:, :, 2] > 160) & (a[:, :, 3] > 180)).sum())
            green = lambda a: int(((a[:, :, 1] > 180) & (a[:, :, 0] < 80) & (a[:, :, 2] < 130) & (a[:, :, 3] > 180)).sum())

            # Before sing: yellow ruby + green romaji visible, zero magenta
            self.assertGreater(yellow(f_pre), 80)
            self.assertEqual(magenta(f_pre), 0)
            self.assertGreater(green(f_pre), 80)

            # After sing: ruby swept to magenta; romaji stayed green (romaji_sweep=False)!
            self.assertGreater(magenta(f_end), 80)
            self.assertGreater(green(f_end), 80)
        finally:
            p5.cleanup()


if __name__ == "__main__":
    unittest.main()
