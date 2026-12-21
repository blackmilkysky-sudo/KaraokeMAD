"""Automated tests for Utatsumugi (歌紡ぎ) Workflow Shell, MAD Timeline IR, Audio Alignment, NLE Interchange, and Agent CLI."""
from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import wave

ROOT = Path(__file__).resolve().parent
MAD_DIR = ROOT / "mad"
for _p in (str(ROOT), str(MAD_DIR), str(ROOT / "vendor"), str(ROOT / "audio_vendor")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from unittest.mock import patch
import numpy as np

import audio_tools
import auto_timing as at
import backing_vocals as bv
import dual_ruby as dr
import interchange
import lyrics_search as ls
import project_ir as ir
import proofing
import ruby_positions as rp
import timing_bridge as tb
import workflow_state as ws

SAMPLE_TIMELINE = MAD_DIR / "check" / "20261213_194639_512781" / "timeline.json"


def _write_test_wav(path: Path, samples: np.ndarray, sr: int = 48000) -> Path:
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype("<i2")
    if pcm.ndim == 1:
        pcm = np.stack([pcm, pcm], axis=1)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _make_chirp_signal(duration_sec: float = 4.0, sr: int = 48000) -> np.ndarray:
    t = np.linspace(0.0, duration_sec, int(sr * duration_sec), endpoint=False)
    # Rich non-periodic burst signal (FM chirp + percussive pulses) for sharp xcorr peak
    sig = 0.25 * np.sin(2.0 * math.pi * (220.0 * t + 140.0 * t * t))
    for p_sec in (0.6, 1.35, 2.1, 2.95):
        env = np.exp(-((t - p_sec) / 0.04) ** 2)
        sig += 0.45 * env * np.sin(2.0 * math.pi * 680.0 * t)
    return sig.astype(np.float32)


class TestWorkflowState(unittest.TestCase):
    def test_project_lifecycle_and_extras(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "SongA"
            folder.mkdir()
            (folder / "demo.lrc").write_text("[00:01.00]テスト\n", encoding="utf-8")
            (folder / "instrumental.wav").write_bytes(b"RIFF")

            ctx = ws.ProjectContext()
            events: list[str] = []
            ctx.subscribe("context.changed", lambda diff: events.append(str(list(diff.keys()))))

            manifest = ctx.create_project(folder, song_title="夢見鳥の恋")
            self.assertTrue(manifest.is_file())
            self.assertTrue(ctx.lyrics_file.endswith("demo.lrc"))
            self.assertTrue(ctx.instrumental_audio.endswith("instrumental.wav"))

            ctx.set_extra("gpt_test", {"enabled": True, "threshold": 0.8})
            ctx2 = ws.ProjectContext()
            ctx2.open_project(manifest)
            self.assertEqual(ctx2.song_title, "夢見鳥の恋")
            self.assertEqual(ctx2.get_extra("gpt_test"), {"enabled": True, "threshold": 0.8})
            self.assertTrue(events)

    def test_environment_detection(self) -> None:
        env = ws.detect_environment()
        self.assertIn("python", env)
        self.assertTrue(env["ffmpeg"]["found"])
        self.assertIn("tools", env)
        self.assertIn("audition", env["tools"])
        self.assertIn("davinci", env["tools"])


class TestAudioTools(unittest.TestCase):
    def test_waveform_align_positive_and_negative_offset(self) -> None:
        sr = 48000
        base = _make_chirp_signal(5.0, sr=sr)
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            ref_wav = _write_test_wav(td / "ref.wav", base, sr=sr)

            # Case 1: target starts 0.35s AFTER ref t=0 (shorter intro -> offset_sec ≈ +0.350)
            shift_pos = int(0.35 * sr)
            tgt_pos_wav = _write_test_wav(td / "tgt_pos.wav", base[shift_pos:] * 0.6, sr=sr)
            res_pos = audio_tools.align_audio_offset(ref_wav, tgt_pos_wav, max_offset_sec=2.0)
            self.assertAlmostEqual(res_pos["offset_sec"], 0.35, delta=0.01)
            self.assertGreater(res_pos["confidence"], 0.5)

            # Case 2: target has 0.25s EXTRA leading silence -> offset_sec ≈ -0.250
            shift_neg = int(0.25 * sr)
            padded = np.concatenate([np.zeros(shift_neg, dtype=np.float32), base * 0.5])
            tgt_neg_wav = _write_test_wav(td / "tgt_neg.wav", padded, sr=sr)
            res_neg = audio_tools.align_audio_offset(ref_wav, tgt_neg_wav, max_offset_sec=2.0)
            self.assertAlmostEqual(res_neg["offset_sec"], -0.25, delta=0.01)
            self.assertGreater(res_neg["confidence"], 0.5)

            # Loudness measurement & peak-protected gain calculation
            m_ref = audio_tools.measure_loudness(ref_wav)
            m_tgt = audio_tools.measure_loudness(tgt_pos_wav)
            self.assertIsNotNone(m_ref["lufs"])
            self.assertIsNotNone(m_tgt["lufs"])
            self.assertGreater(m_ref["lufs"], m_tgt["lufs"])
            match = audio_tools.compute_loudness_match(m_tgt["lufs"], m_ref["lufs"], m_tgt["true_peak_dbtp"], max_peak_dbtp=-1.0)
            self.assertGreater(match["applied_gain_db"], 0.0)
            self.assertLessEqual(match["projected_peak_dbtp"], -0.95)

            # Waveform peaks + cache
            wf1 = audio_tools.extract_waveform_peaks(ref_wav, bins_per_sec=40, cache_dir=td / "cache")
            wf2 = audio_tools.extract_waveform_peaks(ref_wav, bins_per_sec=40, cache_dir=td / "cache")
            self.assertGreater(len(wf1["peaks"]), 150)
            self.assertEqual(wf1["peaks"], wf2["peaks"])


class TestProjectIRAndInterchange(unittest.TestCase):
    def _sample_session(self) -> ir.TimelineSession:
        if SAMPLE_TIMELINE.is_file():
            return ir.TimelineSession.load(SAMPLE_TIMELINE)
        proj = ir.new_empty_project("Synth MAD")
        proj["bpm"] = 140.0
        proj["media"]["videos"] = [{"id": "v1", "path": "D:/demo/v1.mp4", "original": "D:/demo/v1.mp4", "fps": ir.DEFAULT_FPS, "width": 1920, "height": 1080, "duration_frames": 1000, "shots_json": ""}]
        proj["tracks"]["video"][0]["clips"] = [
            {"id": "c001", "shot": "1-1", "source": 0, "media_id": "v1", "start": 0, "length": 60, "frame": 10, "effect": "cut", "lyric": "L1"},
            {"id": "c002", "shot": "1-2", "source": 0, "media_id": "v1", "start": 60, "length": 48, "frame": 100, "effect": "push", "lyric": "L2"},
        ]
        proj["tracks"]["audio"] = [
            {"id": "A1", "name": "Main", "role": "main", "path": "D:/demo/song.wav", "original": "D:/demo/song.wav", "offset_sec": 0.0, "source_in_sec": 0.0, "duration_sec": 10.0, "gain_db": 0.0, "mute": False, "solo": False},
        ]
        proj["markers"] = [{"id": "m001", "time": 1.25, "duration": 0.0, "name": "Verse 1", "kind": "lyric", "color": "blue"}]
        return ir.TimelineSession(proj)

    def test_atomic_ops_undo_redo_and_rollback(self) -> None:
        sess = self._sample_session()
        orig_count = len(sess.video_clips)
        first_id = sess.video_clips[0]["id"]
        first_len = sess.video_clips[0]["length"]

        # Split
        res = sess.apply_op({"op": "split_clip", "clip_id": first_id, "at_frame": first_len // 2})
        self.assertEqual(len(sess.video_clips), orig_count + 1)
        self.assertTrue(sess.can_undo)

        # Set props
        sess.apply_op({"op": "set_clip_props", "clip_id": res["right_id"], "effect": "dissolve", "note": "agent_edit"})
        _, right_clip = sess.find_clip(res["right_id"])
        self.assertEqual(right_clip["effect"], "dissolve")
        self.assertEqual(right_clip["note"], "agent_edit")

        # Rolling trim preserves total duration
        total_before = sess.project["duration_frames"]
        sess.apply_op({"op": "trim_clip", "clip_id": first_id, "delta_out": 4, "ripple": False})
        self.assertEqual(sess.project["duration_frames"], total_before)

        # Invalid op must roll back cleanly
        with self.assertRaises(ValueError):
            sess.apply_op({"op": "split_clip", "clip_id": first_id, "at_frame": 0})
        self.assertEqual(len(sess.video_clips), orig_count + 1)

        # Undo & redo
        self.assertTrue(sess.undo())
        self.assertTrue(sess.undo())
        self.assertTrue(sess.undo())
        self.assertEqual(len(sess.video_clips), orig_count)
        self.assertTrue(sess.redo())
        self.assertEqual(len(sess.video_clips), orig_count + 1)

    def test_xml_clip_edits_and_safe_repeat_export(self):
        sess = self._sample_session()
        edits = dict(scale=125.0, speed=1.25, opacity=0.6, transition_in=5, transition_out=3,
                     effect_params={"label": "A|B"})
        sess.video_clips[1].update(edits)
        with tempfile.TemporaryDirectory() as tmp:
            exports = interchange.export_targets(sess.project, tmp, ["pr_xml", "fcpxml"])
            for path in exports.values():
                clip = interchange.import_nle(path)["tracks"]["video"][0]["clips"][1]
                self.assertEqual({k: clip[k] for k in edits}, edits)
                Path(path).write_bytes(b"manual")
            again = interchange.export_targets(sess.project, tmp, list(exports))
            for key, path in exports.items():
                self.assertEqual(Path(path).read_bytes(), b"manual")
                self.assertNotEqual(path, again[key])
                self.assertTrue(Path(again[key]).is_file())

    def test_export_commit_collision_preserves_concurrent_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            with self.assertRaises(FileExistsError):
                with interchange.staged_export(dest, ["a", "b"]) as (stage, _):
                    (stage / "a").write_bytes(b"new")
                    (stage / "b").write_bytes(b"new")
                    (dest / "b").write_bytes(b"manual")
            self.assertEqual((dest / "b").read_bytes(), b"manual")
            self.assertFalse((dest / "a").exists())

    def test_cross_nle_roundtrips_pr_resolve_au_ae_edl(self) -> None:
        sess = self._sample_session()
        # Add a second aligned audio track with non-zero offset & LUFS gain
        sess.project["tracks"]["audio"].append(
            {
                "id": "A2",
                "name": "Instrumental",
                "role": "aux",
                "path": sess.audio_tracks[0]["path"] if sess.audio_tracks else "D:/demo/inst.wav",
                "original": "D:/demo/inst.wav",
                "offset_sec": 0.425,
                "source_in_sec": 0.0,
                "duration_sec": sess.project["duration_sec"],
                "gain_db": -2.5,
                "mute": True,
                "solo": False,
                "lufs": -11.5,
                "true_peak_dbtp": -0.5,
                "sync_confidence": 0.92,
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            exports = interchange.export_targets(
                sess.project, td, ["pr_xml", "fcpxml", "au_sesx", "ae_jsx", "pr_jsx", "edl"]
            )
            for k, p in exports.items():
                self.assertTrue(Path(p).is_file(), f"Missing exported file for {k}")

            # 1. Premiere Pro FCP 7 XML round-trip
            pr_in = interchange.import_fcp7_xml(exports["pr_xml"])
            self.assertEqual(len(pr_in["tracks"]["video"][0]["clips"]), len(sess.video_clips))
            self.assertEqual(pr_in["tracks"]["video"][0]["clips"][0]["shot"], sess.video_clips[0]["shot"])
            self.assertEqual(len(pr_in["tracks"]["audio"]), 2)
            self.assertAlmostEqual(pr_in["tracks"]["audio"][1]["gain_db"], -2.5, delta=0.1)
            self.assertTrue(pr_in["tracks"]["audio"][1]["mute"])
            self.assertEqual(len(pr_in["markers"]), len(sess.markers))

            # 2. DaVinci Resolve FCPXML 1.10 round-trip
            dr_in = interchange.import_fcpxml(exports["fcpxml"])
            self.assertEqual(len(dr_in["tracks"]["video"][0]["clips"]), len(sess.video_clips))
            self.assertEqual(dr_in["tracks"]["video"][0]["clips"][0]["frame"], sess.video_clips[0]["frame"])
            self.assertEqual(len(dr_in["tracks"]["audio"]), 2)
            self.assertAlmostEqual(dr_in["tracks"]["audio"][1]["gain_db"], -2.5, delta=0.1)
            self.assertAlmostEqual(dr_in["tracks"]["audio"][1]["offset_sec"], 0.425, delta=0.06)

            # 3. Adobe Audition .sesx round-trip + merge into existing video cuts
            au_merged = interchange.import_audition_sesx(exports["au_sesx"], base_project=sess.project)
            self.assertEqual(len(au_merged["tracks"]["video"][0]["clips"]), len(sess.video_clips))
            self.assertEqual(len(au_merged["tracks"]["audio"]), 2)
            self.assertAlmostEqual(au_merged["tracks"]["audio"][1]["offset_sec"], 0.425, delta=0.002)
            self.assertAlmostEqual(au_merged["tracks"]["audio"][1]["gain_db"], -2.5, delta=0.05)
            self.assertTrue(au_merged["tracks"]["audio"][1]["mute"])
            self.assertEqual(len(au_merged["markers"]), len(sess.markers))

            # 4. Verify AE.jsx & EDL content
            ae_text = Path(exports["ae_jsx"]).read_text(encoding="utf-8-sig")
            self.assertIn("utatsumugi.timeline.v1", ae_text)
            self.assertIn("audioLevels", ae_text)
            edl_text = Path(exports["edl"]).read_text(encoding="utf-8")
            self.assertIn("FCM: NON-DROP FRAME", edl_text)
            self.assertIn("FROM CLIP NAME", edl_text)

    def test_agent_cli_end_to_end(self) -> None:
        sess = self._sample_session()
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            proj_path = sess.save(td / "mad_project.json")
            cli = str(MAD_DIR / "agent_cli.py")
            py = sys.executable

            r1 = subprocess.run([py, "-X", "utf8", cli, "inspect", str(proj_path)], capture_output=True, text=True, check=True)
            d1 = json.loads(r1.stdout)
            self.assertEqual(d1["clip_count"], len(sess.video_clips))

            ops = json.dumps([{"op": "set_clip_props", "clip_id": sess.video_clips[0]["id"], "effect": "push", "note": "cli_ok"}])
            r2 = subprocess.run(
                [py, "-X", "utf8", cli, "edit", str(proj_path), "--ops", ops, "--sync-legacy"],
                capture_output=True,
                text=True,
                check=True,
            )
            d2 = json.loads(r2.stdout)
            self.assertTrue(d2["ok"])
            self.assertTrue((td / "timeline.json").is_file())

            r3 = subprocess.run(
                [py, "-X", "utf8", cli, "export", str(proj_path), "--targets", "pr_xml,fcpxml,au_sesx"],
                capture_output=True,
                text=True,
                check=True,
            )
            d3 = json.loads(r3.stdout)
            self.assertTrue(d3["ok"])
            self.assertTrue(Path(d3["exports"]["au_sesx"]).is_file())


class TestMultiSourceProofingAndBackingVocals(unittest.TestCase):
    def test_multisource_proofing_fallback_bangumi_and_baidu(self) -> None:
        text = "空門蒼(CV.高森奈津美)\n@Ruby1=空,そら\n@Ruby2=門,もん\n@Ruby3=蒼,あお\n@Ruby4=高森,たかもり\n@Ruby5=奈津美,なつみ"
        lines, words = rp.index_text(text)

        # 1. Wikipedia times out -> auto falls back to Bangumi characters API
        proofing._WIKI_UNREACHABLE_UNTIL = 0.0
        bgm_char = json.dumps({
            "data": [{
                "id": 60740,
                "name": "空門蒼",
                "infobox": [{"key": "别名", "value": [{"k": "纯假名", "v": "そらかど あお"}]}],
            }]
        })

        def _fake_get_bgm(url, data=None, headers=None, timeout=6):
            if "wikipedia.org" in url:
                raise TimeoutError("wiki blocked")
            if "api.bgm.tv/v0/search/persons" in url:
                return json.dumps({"data": []})
            if "api.bgm.tv/v0/search/characters" in url:
                return bgm_char
            raise OSError("unexpected")

        with patch("proofing.get", side_effect=_fake_get_bgm):
            items = proofing.check_names(["空門蒼"], lines, words, lambda *_: None)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].kana, "かど")
        self.assertIn("Bangumi", items[0].note)
        self.assertIn("bgm.tv/character/60740", items[0].url)

        # 2. Wiki + Bangumi + Moegirl miss/block -> falls back to Baidu Baike
        proofing._WIKI_UNREACHABLE_UNTIL = 0.0

        def _fake_get_baidu(url, data=None, headers=None, timeout=6):
            if "wikipedia.org" in url or "moegirl" in url:
                raise OSError("blocked")
            if "api.bgm.tv" in url:
                return json.dumps({"data": []})
            if "wapbaike.baidu.com" in url:
                return "<html><body>高森奈津美（たかもり なつみ），日本女性配音演员</body></html>"
            raise OSError("unexpected")

        with patch("proofing.get", side_effect=_fake_get_baidu):
            items2 = proofing.check_names(["高森奈津美"], lines, words, lambda *_: None)
        self.assertTrue(items2 and all(i.verified for i in items2))
        self.assertIn("百度百科", items2[0].note)
        proofing._WIKI_UNREACHABLE_UNTIL = 0.0

    def test_backing_vocals_bracket_parse_and_smooth_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lrc = Path(tmp) / "song.lrc"
            lrc.write_text(
                "[00:04.00]空門蒼(CV.高森奈津美)\n"
                "[00:10.00]秘め続けた(見つけて)[00:13.00]\n"
                "[00:20.00]いつか届け（おはよう）[00:22.50]\n",
                encoding="utf-8",
            )
            windows = bv.parse_bracket_windows(lrc, duration_sec=30.0, pad_sec=0.25)
            # CV credit line must be ignored; 2 real bracket windows extracted
            self.assertEqual(len(windows), 2)
            self.assertIn("見つけて", windows[0]["label"])
            self.assertIn("おはよう", windows[1]["label"])

            sr = 1000
            ones = np.ones((30 * sr, 2), dtype=np.float32)
            gated = bv.apply_bracket_gate(ones, sr, windows, attenuation_db=-12.0, fade_sec=0.1)
            # Outside bracket window (at t=2.0s) should be attenuated to ~0.251 (-12 dB)
            self.assertAlmostEqual(float(gated[2 * sr, 0]), 10.0 ** (-12.0 / 20.0), delta=0.01)
            # Inside bracket window (at t=11.5s) should remain 1.0
            self.assertAlmostEqual(float(gated[int(11.5 * sr), 0]), 1.0, delta=0.001)


class TestLyricsSearchDualRubyAndAutoTiming(unittest.TestCase):
    def test_lrclib_search_sorting_and_parsing(self) -> None:
        fake_payload = [
            {"id": 1, "trackName": "夏影", "artistName": "Lia", "albumName": "AIR", "duration": 177.0, "syncedLyrics": "", "plainLyrics": "夏の風が"},
            {"id": 2, "trackName": "夏影 (Sync)", "artistName": "Lia", "albumName": "AIR", "duration": 177.0, "syncedLyrics": "[00:05.00]夏の風が", "plainLyrics": "夏の風が"},
        ]
        with patch("lyrics_search._fetch_json", return_value=fake_payload):
            hits = ls.search_lyrics("夏影")
        self.assertEqual(len(hits), 2)
        # Synced LRC result must be prioritized first
        self.assertTrue(hits[0].has_synced)
        self.assertEqual(hits[0].id, 2)
        self.assertEqual(hits[0].duration_text, "02:57")

    def test_dual_ruby_override_reactivity_and_exports(self) -> None:
        text = "[00:04.00]空門蒼の夢\n@Ruby1=空門,そらかど\n@Ruby2=蒼,あお"
        rows = dr.build_dual_ruby(text)
        self.assertEqual(len(rows), 1)
        self.assertIn("そらかど", rows[0].full_kana)
        self.assertIn("sorakado", rows[0].full_romaji.lower())
        self.assertIn("ao", rows[0].full_romaji.lower())

        ass_out = dr.export_dual_ass(text)
        self.assertIn("Style: Romaji", ass_out)
        self.assertIn("Dialogue: 0,", ass_out)
        txt_out = dr.export_dual_text(text)
        self.assertIn("Romaji:", txt_out)

    def test_auto_timing_parse_distribute_snap_and_roundtrip(self) -> None:
        raw = "[ti:Demo]\n[00:10.00]夏の木陰で\n[00:14.00]微睡み映す\n@Ruby1=木陰,こかげ"
        doc = at.parse_lrc_document(raw)
        self.assertEqual(len(doc.lines), 2)
        self.assertEqual(doc.trailing_rules, ["@Ruby1=木陰,こかげ"])

        at.distribute_line_evenly(doc.lines[0], 10.0, 13.0)
        self.assertEqual(doc.lines[0].status, "review")
        for t in doc.lines[0].tokens:
            t.manual = True
        self.assertEqual(doc.lines[0].status, "ready")
        # Snap to synthetic waveform onset peak
        peaks = [0.0] * 1000
        for sec in (10.04, 10.62, 11.24, 11.84, 12.42):
            peaks[int(sec * 50)] = 0.9
        moved = at.snap_line_to_waveform(doc.lines[0], peaks, bins_per_sec=50, radius_sec=0.08)
        self.assertGreaterEqual(moved, 1)

        # Shift & render round-trip must preserve @Ruby rules
        at.shift_line(doc.lines[0], 0.1)
        rendered = at.render_lrc_document(doc)
        self.assertIn("@Ruby1=木陰,こかげ", rendered)
        self.assertIn("[ti:Demo]", rendered)
        self.assertIn("[00:10.", rendered)

    def test_timing_bridge_sug_and_link_roundtrip_and_agent_cli(self) -> None:
        # 1. Environment detection registers SUG & Lin-K tools
        env = ws.detect_environment()
        self.assertIn("strange_uta_game", env["tools"])
        self.assertIn("link_lyrics", env["tools"])

        # 2. Inline Ruby {原文||读音} <-> @Ruby lossless round-trip preserving timestamps
        src_lrc = "[00:04.00]空門蒼の夢\n@Ruby1=空門,そらかど\n@Ruby2=蒼,あお\n"
        inline = tb.to_inline_ruby(src_lrc)
        self.assertIn("{空門||そらかど}", inline)
        self.assertIn("{蒼||あお}", inline)
        self.assertIn("[00:04.00]", inline)
        back = tb.from_inline_ruby(inline)
        self.assertIn("@Ruby1=空門,そらかど", back)
        self.assertIn("@Ruby2=蒼,あお", back)
        self.assertIn("[00:04.00]空門蒼の夢", back)

        # 3. Synthetic .sug JSON project parsing + handoff bundle + Agent CLI import-result
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ctx = ws.ProjectContext()
            proj_file = ctx.create_project(tdir / "SongSUG", song_title="SummerDemo")
            lyr_file = tdir / "SongSUG" / "draft.lrc"
            lyr_file.write_text(src_lrc, encoding="utf-8")
            fake_exe = tdir / "StrangeUtaGame.exe"
            fake_exe.write_bytes(b"MZ")

            # Missing exe returns needs_setup=True + official release URL + generated handoff bundle
            miss = tb.launch_external_timer("link", lyrics_path=str(lyr_file), dry_run=True)
            if not miss["ok"]:
                self.assertTrue(miss["needs_setup"])
                self.assertIn("karaoke-studio", miss["download_url"])
                self.assertTrue(Path(miss["bundle"]["inline_ruby_file"]).is_file())
                self.assertTrue(Path(miss["bundle"]["manifest_path"]).is_file())

            # Dry-run launch with explicit exe succeeds & records manifest
            ok_res = tb.launch_external_timer("sug", ctx=ctx, exe_override=str(fake_exe), lyrics_path=str(lyr_file), dry_run=True)
            self.assertTrue(ok_res["ok"])
            self.assertTrue(ok_res["dry_run"])
            self.assertTrue(Path(ok_res["bundle"]["inline_ruby_file"]).is_file())

            # Create a .sug JSON project (v0.3-style sentences/characters/rubies) and import via CLI
            sug_file = tdir / "SongSUG" / "done.sug"
            sug_payload = {
                "version": "0.3.0",
                "metadata": {"title": "SummerDemo"},
                "sentences": [
                    {
                        "characters": [
                            {"text": "空", "start": 4.0, "end": 4.5},
                            {"text": "門", "start": 4.5, "end": 5.0},
                            {"text": "蒼", "start": 5.0, "end": 5.6},
                        ],
                        "rubies": [
                            {"start_index": 0, "end_index": 2, "reading": "そらかど"},
                            {"start_index": 2, "end_index": 3, "reading": "あお"},
                        ],
                    }
                ],
            }
            sug_file.write_text(json.dumps(sug_payload, ensure_ascii=False), encoding="utf-8")

            cli_out = subprocess.check_output(
                [sys.executable, "-X", "utf8", str(ROOT / "timing_bridge.py"), "import-result", str(sug_file), "--project", str(proj_file)],
                text=True,
                encoding="utf-8",
            )
            parsed = json.loads(cli_out)
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["lines"], 1)
            self.assertTrue(Path(parsed["saved_to"]).is_file())
            out_txt = Path(parsed["saved_to"]).read_text(encoding="utf-8")
            self.assertIn("@Ruby1=空門,そらかど", out_txt)
            self.assertIn("[00:04.00]空[00:04.50]門[00:05.00]蒼[00:05.60]", out_txt)

            # Project manifest timed_lrc updated automatically
            ctx2 = ws.ProjectContext()
            ctx2.open_project(proj_file)
            self.assertEqual(Path(ctx2.timed_lrc).resolve(), Path(parsed["saved_to"]).resolve())


class TestStudioShellAndEditorSmoke(unittest.TestCase):
    def test_qt_frosted_shell_all_steps_toast_theme_and_mad_editor(self) -> None:
        from PySide6 import QtWidgets
        from qt_ui import shell as qt_shell
        from qt_ui.theme import THEME
        from qt_ui.widgets import CollapsibleGlassCard, FrostedMenu, InfoHint, ToggleSwitch

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        THEME.apply_to_app()
        win = qt_shell.UtatsumugiWindow(initial_step="project")
        mounted_flag = []

        def _gpt_slot_factory(parent, ctx, sh):
            mounted_flag.append(True)
            return QtWidgets.QLabel("GPT Qt Slot OK", parent)

        win.register_slot_widget("timing.auto_align", _gpt_slot_factory)

        for sid in ("project", "audio", "lyrics", "timing", "nicokara", "mad", "export"):
            win.go_to(sid)
            app.processEvents()

        self.assertTrue(mounted_flag)

        # Verify Step 2 Off Vocal-first hierarchy: Backing Vocals & Waveform Align collapsed by default
        audio_page = win.get_page("audio")
        self.assertIsNotNone(audio_page)
        self.assertIsInstance(audio_page.c_bv, CollapsibleGlassCard)
        self.assertIsInstance(audio_page.c_al, CollapsibleGlassCard)
        self.assertFalse(audio_page.c_bv.is_expanded())
        self.assertFalse(audio_page.c_al.is_expanded())
        audio_page.c_bv.toggle()
        self.assertTrue(audio_page.c_bv.is_expanded())
        audio_page.c_bv.set_expanded(False)
        self.assertFalse(audio_page.c_bv.is_expanded())

        # Verify Step 4 external SUG / Lin-K bridge button is present
        timing_page = win.get_page("timing")
        self.assertIsNotNone(timing_page)
        self.assertTrue(hasattr(timing_page.workbench, "btn_external"))
        self.assertIn("外部打轴", timing_page.workbench.btn_external.text())
        self.assertIn("SUG", timing_page.workbench.btn_external.toolTip())

        # Verify '!' InfoHint badge
        ih = InfoHint("悬停说明内容", parent=win)
        self.assertEqual(ih.toolTip(), "悬停说明内容")
        self.assertEqual(ih.text(), "!")

        # Toggle Light -> Dark -> Light frosted glass theme
        THEME.set_dark(True)
        app.processEvents()
        THEME.set_dark(False)
        app.processEvents()

        # Verify ToastManager error alert with expandable details & ToggleSwitch & FrostedMenu
        win.toast("测试报错提醒", "网络超时时自动回退国内源", tone="error", detail="Stack detail line 1")
        sw = ToggleSwitch(False, "开关测试")
        sw.setChecked(True, animate=False)
        self.assertTrue(sw.isChecked())
        menu = FrostedMenu(win)
        menu.add_action("测试二级菜单项", lambda: None, "副标题")
        self.assertIsNotNone(menu)

        mad_page = win.get_page("mad")
        self.assertIsNotNone(mad_page)
        if SAMPLE_TIMELINE.is_file():
            mad_page.editor.open_project_file(SAMPLE_TIMELINE, silent=True)
            app.processEvents()
            self.assertGreater(len(mad_page.editor.session.video_clips), 0)

        for page in list(win._pages.values()):
            page.cleanup()
        win.close()
        app.processEvents()

    def test_legacy_tk_shell_navigation_slots_and_mad_editor_mount(self) -> None:
        from tkinterdnd2 import TkinterDnD
        import studio_shell
        from tkinter import ttk

        root = TkinterDnD.Tk()
        root.withdraw()
        try:
            shell = studio_shell.StudioShell(root, initial_step="project")
            mounted_flag = []

            def _gpt_slot_factory(parent, ctx, sh):
                mounted_flag.append(True)
                return ttk.Label(parent, text="GPT Test Slot Widget")

            shell.register_slot_widget("timing.auto_align", _gpt_slot_factory)

            for sid in ("project", "audio", "lyrics", "timing", "nicokara", "mad", "export"):
                shell.go_to(sid)
                root.update_idletasks()

            self.assertTrue(mounted_flag)
            mad_step = shell.get_step("mad")
            self.assertIsNotNone(mad_step)
            if SAMPLE_TIMELINE.is_file():
                mad_step.editor.open_project_file(SAMPLE_TIMELINE, silent=True)
                root.update_idletasks()
                self.assertGreater(len(mad_step.editor.session.video_clips), 0)

            for panel in list(shell._mounted.values()):
                panel.cleanup()
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
