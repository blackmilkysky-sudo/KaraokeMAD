"""Unit tests for song_runner (Task K · Minimal Resumable Single-Song Workflow Runner)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import song_runner as sr


def _make_tiny_mad_project(folder: Path) -> Path:
    """Write a minimal valid utatsumugi.timeline.v1 mad_project.json + library.json."""
    folder.mkdir(parents=True, exist_ok=True)
    vid = folder / "src_clip.mp4"
    vid.write_bytes(b"fake_mp4_header")
    lib_path = folder / "library.json"
    lib_path.write_text(
        json.dumps(
            {
                "sources": [{"path": str(vid), "original": str(vid)}],
                "shots": {"1-1": {"source": 0, "start": 0, "end": 120, "motion": 1.5, "vision": {"tags": ["天空"]}}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    proj_path = folder / "mad_project.json"
    proj_path.write_text(
        json.dumps(
            {
                "schema": "utatsumugi.timeline.v1",
                "name": "Demo MAD",
                "fps": {"num": 24, "den": 1},
                "resolution": {"width": 1920, "height": 1080},
                "media": {"videos": [{"id": "v1", "path": str(vid), "original": str(vid), "fps": 24.0}], "audios": []},
                "tracks": {
                    "video": [
                        {
                            "id": "V1",
                            "name": "主视频轨",
                            "locked": False,
                            "muted": False,
                            "clips": [
                                {"id": "c001", "shot": "1-1", "source": 0, "start": 0, "length": 48, "frame": 10, "speed": 1.0}
                            ],
                        }
                    ],
                    "audio": [],
                },
                "metadata": {"library_json": str(lib_path)},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return proj_path


class TestSongRunner(unittest.TestCase):
    def test_plan_zero_side_effects_and_pending_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "[単曲] 夢見鳥 计划"
            root.mkdir(parents=True, exist_ok=True)
            audio = root / "song.wav"
            audio.write_bytes(b"RIFF_AUDIO")
            lyrics_plain = root / "plain.txt"
            lyrics_plain.write_text("夢見鳥の恋\n", encoding="utf-8")
            manifest_path = root / "utatsumugi.project.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "schema": "utatsumugi.project.v1",
                        "song_title": "夢見鳥",
                        "source_audio": str(audio),
                        "lyrics_file": str(lyrics_plain),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            before_files = sorted(str(p) for p in root.rglob("*"))

            plan = sr.plan_song(manifest_path, work_dir=root / "new_work_never_created")
            after_files = sorted(str(p) for p in root.rglob("*"))
            self.assertEqual(before_files, after_files)  # Strictly zero side effects
            self.assertFalse((root / "new_work_never_created").exists())

            by_step = {s["id"]: s for s in plan["steps"]}
            self.assertEqual(by_step["ass"]["action"], "awaiting_confirmation")
            self.assertIn("auto_timing.py", by_step["ass"]["suggested_command"])
            self.assertEqual(by_step["mad_project"]["action"], "awaiting_confirmation")
            self.assertEqual(by_step["delivery"]["action"], "skip")

    def test_project_only_run_lyrics_change_missing_artifact_and_failure_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "[工程] 夢見鳥 [01]"
            root.mkdir(parents=True, exist_ok=True)
            lrc = root / "timed.lrc"
            lrc.write_text("[00:01.00]夢[00:01.50]見[00:02.00]鳥[00:03.00]\n", encoding="utf-8")
            mad_proj = _make_tiny_mad_project(root / "mad_src")
            manifest_path = root / "utatsumugi.project.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "schema": "utatsumugi.project.v1",
                        "song_title": "夢見鳥",
                        "timed_lrc": str(lrc),
                        "mad_project_file": str(mad_proj),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            work_dir = root / "runner_work"

            # 1. Run with simulated transient failure on mad_quality -> ass succeeds, mad_quality fails
            def _failing_qc(_mp, _out):
                raise RuntimeError("模拟质检临时失败")

            st1 = sr.run_song(manifest_path, work_dir, executors={"mad_quality": _failing_qc})
            self.assertEqual(st1["overall_status"], "failed")
            self.assertEqual(st1["steps"]["ass"]["status"], "done")
            self.assertEqual(st1["steps"]["mad_quality"]["status"], "failed")
            self.assertEqual(st1["steps"]["delivery"]["status"], "skipped")
            ass_r1 = Path(st1["steps"]["ass"]["outputs"][0])
            self.assertTrue(ass_r1.is_file())

            # Refuses re-running 'run' into non-empty work_dir
            with self.assertRaises(FileExistsError):
                sr.run_song(manifest_path, work_dir)

            # 2. Resume recovers mad_quality WITHOUT recomputing unchanged ass!
            st2 = sr.resume_song(work_dir)
            self.assertEqual(st2["overall_status"], "ok")
            self.assertEqual(st2["last_recomputed"], ["mad_quality"])
            self.assertEqual(st2["steps"]["ass"]["outputs"][0], str(ass_r1))
            qc_r2 = Path(st2["steps"]["mad_quality"]["outputs"][0])
            self.assertTrue(qc_r2.is_file())

            # 3. Edit timed_lrc -> resume recomputes ONLY ass into a NEW path, preserving ass_r1!
            lrc.write_text("[00:01.00]青[00:01.60]空[00:02.40]\n", encoding="utf-8")
            st3 = sr.resume_song(work_dir)
            self.assertEqual(st3["last_recomputed"], ["ass"])
            ass_r3 = Path(st3["steps"]["ass"]["outputs"][0])
            self.assertNotEqual(ass_r3, ass_r1)
            self.assertTrue(ass_r1.is_file())  # Old artifact never overwritten or deleted!
            self.assertTrue(ass_r3.is_file())
            self.assertEqual(st3["steps"]["mad_quality"]["outputs"][0], str(qc_r2))

            # 4. Delete qc artifact -> resume detects missing artifact and regenerates to a new path
            qc_r2.unlink()
            st4 = sr.resume_song(work_dir)
            self.assertEqual(st4["last_recomputed"], ["mad_quality"])
            qc_r4 = Path(st4["steps"]["mad_quality"]["outputs"][0])
            self.assertNotEqual(qc_r4, qc_r2)
            self.assertTrue(qc_r4.is_file())

    def test_background_reuse_simulated_delivery_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "song dir [背景]"
            root.mkdir(parents=True, exist_ok=True)
            lrc = root / "timed.lrc"
            lrc.write_text("[00:01.00]星[00:02.00]\n", encoding="utf-8")
            bg = root / "bg.mp4"
            bg.write_bytes(b"FAKE_BG_VIDEO")
            on_audio = root / "on.flac"
            on_audio.write_bytes(b"FAKE_ON_AUDIO")

            manifest_path = root / "utatsumugi.project.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "schema": "utatsumugi.project.v1",
                        "song_title": "背景复用",
                        "source_audio": str(on_audio),
                        "timed_lrc": str(lrc),
                        "exports": {"mad_video": str(bg)},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            work_dir = root / "work_deliv"
            calls: list[tuple[str, dict, str]] = []

            def _mock_delivery(video_path, tracks, out_folder, ass_path, fmt, _prog):
                out_folder.mkdir(parents=True, exist_ok=True)
                out_file = out_folder / f"On Vocal.{fmt}"
                with out_file.open("xb") as fh:
                    fh.write(b"MOCK_DELIVERED")
                calls.append((video_path, dict(tracks), str(out_file)))
                return {"outputs": [str(out_file)], "delivered": {"karaoke_on": str(out_file)}}

            st = sr.run_song(
                manifest_path,
                work_dir,
                deliver_enabled=True,
                versions=["on"],
                fmt="mkv",
                executors={"delivery": _mock_delivery},
            )
            self.assertEqual(st["overall_status"], "ok")
            self.assertEqual(st["steps"]["mad_project"]["status"], "reused_background")
            self.assertEqual(st["steps"]["mad_quality"]["status"], "skipped")
            self.assertEqual(st["steps"]["delivery"]["status"], "done")
            self.assertEqual(len(calls), 1)
            first_out = Path(st["steps"]["delivery"]["outputs"][0])
            self.assertTrue(first_out.is_file())

            # Resume with no changes -> mock_delivery NOT called again!
            st_noop = sr.resume_song(work_dir, executors={"delivery": _mock_delivery})
            self.assertEqual(st_noop["last_recomputed"], [])
            self.assertEqual(len(calls), 1)

            # Edit lyrics -> ASS & delivery both recompute into NEW delivery folder without touching first_out!
            lrc.write_text("[00:01.00]星空[00:02.50]\n", encoding="utf-8")
            st_upd = sr.resume_song(work_dir, executors={"delivery": _mock_delivery})
            self.assertEqual(st_upd["last_recomputed"], ["ass", "delivery"])
            self.assertEqual(len(calls), 2)
            second_out = Path(st_upd["steps"]["delivery"]["outputs"][0])
            self.assertNotEqual(second_out, first_out)
            self.assertTrue(first_out.is_file() and second_out.is_file())

            # CLI --help and CLI plan check
            h = subprocess.run(
                [sys.executable, "-X", "utf8", str(Path(sr.__file__).resolve()), "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(h.returncode, 0)
            p = subprocess.run(
                [sys.executable, "-X", "utf8", str(Path(sr.__file__).resolve()), "plan", str(manifest_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(json.loads(p.stdout)["mode"], "plan")

    def test_discover_song_folder_and_cli_overwrite_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            song_dir = Path(td) / "[曲目] 空門蒼 夢見鳥"
            song_dir.mkdir(parents=True, exist_ok=True)
            (song_dir / "01_song.flac").write_bytes(b"FLAC_FAKE" * 20)
            (song_dir / "01_song.mp3").write_bytes(b"MP3_FAKE")
            (song_dir / "song_off_vocal.wav").write_bytes(b"OFF_FAKE")
            (song_dir / "vocals.wav").write_bytes(b"VOC_FAKE")
            (song_dir / "chorus_backing.wav").write_bytes(b"CHO_FAKE")
            (song_dir / "lyrics.txt").write_text("夢見鳥の恋\n", encoding="utf-8")
            (song_dir / "timed.lrc").write_text(
                "[00:01.00]夢[00:01.30]見[00:01.60]鳥[00:02.00]\n"
                "[00:03.00]空[00:03.30]へ[00:03.60]飛[00:04.00]ぶ[00:04.50]\n"
                "@Ruby1=夢見鳥,ゆめみどり\n",
                encoding="utf-8",
            )
            (song_dir / "template.n3proj").write_bytes(b"N3_FAKE")
            (song_dir / "song 60fps.mp4").write_bytes(b"BG60" * 10)
            (song_dir / "On Vocal.mp4").write_bytes(b"ON_RENDER_SHOULD_IGNORE" * 20)
            (song_dir / "readme.txt").write_text("ignore notes\n", encoding="utf-8")
            ep_dir = song_dir / "Ao_Media"
            ep_dir.mkdir()
            (ep_dir / "Ao01.mp4").write_bytes(b"EP01")
            (ep_dir / "Ao02.mp4").write_bytes(b"EP02")
            ref_dir = song_dir / "refs"
            ref_dir.mkdir()
            (ref_dir / "ao_main.png").write_bytes(b"PNG1")
            (ref_dir / "other_char.png").write_bytes(b"PNG2")
            autosave = song_dir / "Adobe Auto-Save"
            autosave.mkdir()
            (autosave / "junk.mp4").write_bytes(b"JUNK")

            disc = sr.discover_song_folder(song_dir)
            m = disc["manifest"]
            self.assertEqual(Path(m["source_audio"]).name, "01_song.flac")
            self.assertEqual(Path(m["instrumental_audio"]).name, "song_off_vocal.wav")
            self.assertEqual(Path(m["vocals_audio"]).name, "vocals.wav")
            self.assertEqual(Path(m["chorus_audio"]).name, "chorus_backing.wav")
            self.assertEqual(Path(m["timed_lrc"]).name, "timed.lrc")
            self.assertEqual(Path(m["lyrics_file"]).name, "lyrics.txt")
            self.assertEqual(Path(m["nicokara_project"]).name, "template.n3proj")
            self.assertEqual(Path(m["exports"]["mad_video"]).name, "song 60fps.mp4")
            self.assertEqual([Path(p).name for p in m["mad_videos"]], ["Ao01.mp4", "Ao02.mp4"])
            self.assertEqual([Path(p).name for p in m["extras"]["references"]], ["ao_main.png"])
            self.assertEqual([Path(p).name for p in m["extras"]["avoid_references"]], ["other_char.png"])

            # CLI discover writes brand-new manifest and refuses overwriting existing
            out_m = Path(td) / "discovered_manifest.json"
            c1 = subprocess.run(
                [sys.executable, "-X", "utf8", str(Path(sr.__file__).resolve()), "discover", str(song_dir), "--output", str(out_m)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(c1.returncode, 0, c1.stderr)
            self.assertTrue(out_m.is_file())
            c2 = subprocess.run(
                [sys.executable, "-X", "utf8", str(Path(sr.__file__).resolve()), "discover", str(song_dir), "--output", str(out_m)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertNotEqual(c2.returncode, 0)

    def test_full_pipeline_orchestration_and_strict_qc_gate_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "bare_song [full]"
            root.mkdir()
            (root / "orig.wav").write_bytes(b"ORIG_WAV")
            (root / "lyrics.txt").write_text("夢見鳥の恋\n", encoding="utf-8")
            _make_tiny_mad_project(root)

            lex_path = Path(td) / "lex.json"
            lex_path.write_text(json.dumps([{"surface": "夢見鳥", "kana": "ゆめみどり"}], ensure_ascii=False), encoding="utf-8")

            import style_presets
            preset_path = Path(td) / "preset.v1.json"
            style_presets.save_preset_file(
                style_presets.build_preset({"font": "Meiryo", "size": 80, "reading": "both"}, name="demo"),
                preset_path,
            )

            calls: dict[str, int] = {}

            def _mock_sep(src, out_dir, **kwargs):
                calls["sep"] = calls.get("sep", 0) + 1
                out_dir.mkdir(parents=True, exist_ok=True)
                inst = out_dir / "instrumental.wav"
                voc = out_dir / "lead_vocals.wav"
                cho = out_dir / "chorus_instrumental.wav"
                inst.write_bytes(b"INST")
                voc.write_bytes(b"VOC")
                cho.write_bytes(b"CHO")
                return {
                    "outputs": [str(inst), str(voc), str(cho)],
                    "instrumental_audio": str(inst),
                    "vocals_audio": str(voc),
                    "chorus_audio": str(cho),
                }

            def _mock_timing(lyr, aud, out_lrc, out_iss, prog):
                calls["timing"] = calls.get("timing", 0) + 1
                out_lrc.parent.mkdir(parents=True, exist_ok=True)
                out_lrc.write_text("[00:01.00]夢[00:01.40]見[00:01.80]鳥[00:02.40]\n", encoding="utf-8")
                out_iss.parent.mkdir(parents=True, exist_ok=True)
                out_iss.write_text("{}", encoding="utf-8")
                return {"outputs": [str(out_lrc), str(out_iss)], "timed_lrc": str(out_lrc), "issue_count": 0, "error_count": 0}

            def _mock_render(mp, out_mp4, fps, prog):
                calls["render"] = calls.get("render", 0) + 1
                out_mp4.parent.mkdir(parents=True, exist_ok=True)
                out_mp4.write_bytes(b"BG_MP4")
                return {"outputs": [str(out_mp4)], "background_video": str(out_mp4)}

            qc_state = {"block_sub": True}

            def _mock_qc_sub(ass_p, out_j, out_s, max_s):
                calls["qc_sub"] = calls.get("qc_sub", 0) + 1
                out_j.parent.mkdir(parents=True, exist_ok=True)
                out_j.write_text("{}", encoding="utf-8")
                blk = 1 if qc_state["block_sub"] else 0
                return {"outputs": [str(out_j)], "finding_count": blk, "blocking_count": blk}

            def _mock_qc_drift(ref, tgts, out_j):
                calls["qc_drift"] = calls.get("qc_drift", 0) + 1
                out_j.parent.mkdir(parents=True, exist_ok=True)
                out_j.write_text("{}", encoding="utf-8")
                return {"outputs": [str(out_j)], "classifications": {k: "fixed_offset" for k in tgts}, "blocking_count": 0}

            def _mock_qc_trans(mp, bg, out_j, out_s):
                calls["qc_trans"] = calls.get("qc_trans", 0) + 1
                out_j.parent.mkdir(parents=True, exist_ok=True)
                out_j.write_text("{}", encoding="utf-8")
                return {"outputs": [str(out_j)], "finding_count": 0, "blocking_count": 0,
                        "coverage_complete": False, "warnings": ["切点窗口不足"]}

            def _mock_deliv(bg, tracks, out_dir, ass_p, fmt, prog):
                calls["delivery"] = calls.get("delivery", 0) + 1
                out_dir.mkdir(parents=True, exist_ok=True)
                delivered = {}
                for v in tracks:
                    fp = out_dir / f"{v}.{fmt}"
                    fp.write_bytes(b"FINAL")
                    delivered[v] = str(fp)
                return {"outputs": list(delivered.values()), "delivered": delivered}

            execs = {
                "audio_separate": _mock_sep,
                "auto_timing": _mock_timing,
                "mad_render": _mock_render,
                "qc_subtitle_pixels": _mock_qc_sub,
                "qc_audio_drift": _mock_qc_drift,
                "qc_transitions": _mock_qc_trans,
                "delivery": _mock_deliv,
            }

            work = Path(td) / "full_work"
            # Run directly against the BARE SONG FOLDER (no pre-built manifest.json needed!)
            r1 = sr.run_song(
                root,
                work,
                style_preset=preset_path,
                lexicon=lex_path,
                auto_separate="both",
                auto_timing=True,
                export_ae_jsx=True,
                render_mad=True,
                qc_gates=True,
                strict_qc=True,
                deliver_enabled=True,
                versions=["on", "off", "chorus"],
                executors=execs,
            )
            # Upstream stages all ran, including real reading_lexicon, real ass, real ae_lyrics!
            self.assertEqual(r1["steps"]["audio_separate"]["status"], "done")
            self.assertEqual(r1["steps"]["reading_lexicon"]["status"], "done")
            self.assertEqual(r1["steps"]["auto_timing"]["status"], "done")
            self.assertEqual(r1["steps"]["ass"]["status"], "done")
            self.assertEqual(r1["steps"]["ae_lyrics"]["status"], "done")
            self.assertFalse(r1["steps"]["ae_lyrics"]["verified_in_ae"])
            self.assertEqual(r1["steps"]["mad_render"]["status"], "done")
            self.assertEqual(r1["steps"]["qc_subtitle_pixels"]["status"], "done")
            self.assertEqual(r1["steps"]["qc_audio_drift"]["status"], "done")
            self.assertEqual(r1["steps"]["qc_transitions"]["status"], "done")
            self.assertIn("切点窗口不足", r1["steps"]["qc_transitions"]["warnings"])
            self.assertTrue(any("转场质检未能完整核验" in s for s in r1["qc_summary"]["blocking_reasons"]))
            # Strict QC gate blocked delivery cleanly!
            self.assertFalse(r1["qc_summary"]["passed"])
            self.assertEqual(r1["steps"]["delivery"]["status"], "awaiting_confirmation")
            self.assertEqual(calls.get("delivery", 0), 0)
            self.assertEqual(r1["overall_status"], "partial_awaiting_confirmation")

            # Resume with strict_qc overridden (after human review) -> upstream reused, delivery completes!
            r2 = sr.resume_song(work, params_override={"strict_qc": False}, executors=execs)
            self.assertEqual(r2["overall_status"], "ok")
            self.assertEqual(r2["steps"]["delivery"]["status"], "done")
            self.assertEqual(calls["sep"], 1)
            self.assertEqual(calls["timing"], 1)
            self.assertEqual(calls["render"], 1)
            self.assertEqual(calls["delivery"], 1)

    def test_real_style_preset_lexicon_ae_and_subtitle_pixels_integration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lrc = d / "song.lrc"
            lrc.write_text("[00:01.00]夢[00:01.50]見[00:02.00]鳥[00:02.80]\n", encoding="utf-8")
            lex = d / "lex.json"
            lex.write_text(json.dumps([{"surface": "夢見鳥", "kana": "ゆめみどり"}], ensure_ascii=False), encoding="utf-8")
            import style_presets
            preset = d / "preset.json"
            style_presets.save_preset_file(
                style_presets.build_preset({"font": "Meiryo", "size": 84, "reading": "both"}, name="real_test"),
                preset,
            )
            work = d / "real_work"
            res = sr.run_song(
                {"song_title": "real_test", "timed_lrc": str(lrc)},
                work,
                style_preset=preset,
                lexicon=lex,
                export_ae_jsx=True,
                qc_gates=True,
                qc_max_samples=4,
            )
            self.assertEqual(res["steps"]["reading_lexicon"]["status"], "done")
            self.assertEqual(res["steps"]["reading_lexicon"]["summary"]["suggest"], 1)
            self.assertEqual(res["steps"]["ass"]["status"], "done")
            self.assertEqual(res["steps"]["ae_lyrics"]["status"], "done")
            self.assertEqual(res["steps"]["qc_subtitle_pixels"]["status"], "done")
            self.assertEqual(res["steps"]["qc_subtitle_pixels"]["blocking_count"], 0)


class TestNicoRunner(unittest.TestCase):
    def fixtures(self, root):
        import n3_model
        lrc=root/'逐字 [台词].lrc'
        lrc.write_text('[00:00.50]あ[00:01.00]の星[00:02.50]\n',encoding='utf-8')
        audio=root/'source.wav'; audio.write_bytes(b'synthetic audio stub')
        bg=root/'background.mp4'; bg.write_bytes(b'synthetic video stub')
        cfg=n3_model.default_config()
        cfg.layout.lyrics_interval=12
        cfg.active_preset.main_font.edge2=8
        cfg.reading='both'
        roles=dict(version=1,roles=[dict(id='lead',name='领唱',before='#FFFFFF',after='#EA4444')],
                   assignments={'1':'lead'})
        data=dict(song_title="Nico runner",timed_lrc=lrc.name,source_audio=audio.name,
                  exports=dict(mad_video=bg.name),
                  extras=dict(nicokara_studio=cfg.to_dict(),singer_roles=roles))
        return data,cfg,lrc,roles

    def test_plan_uses_full_style_and_keeps_delivery_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            data,cfg,_,_=self.fixtures(root)
            dest=root/'not created'
            result=sr.plan_song(data,base_dir=root,work_dir=dest,
                                ass_style=dict(reading='none'),export_n3proj=True,subtitle_engine='nico')
            self.assertFalse(dest.exists())
            self.assertEqual(result['ass_style']['reading'],'none')
            self.assertEqual(result['nico_config']['reading'],'both')
            self.assertEqual(result['nico_config']['layout']['lyrics_interval'],12)
            steps={item['id']:item for item in result['steps']}
            self.assertEqual(steps['nico']['action'],'run')
            self.assertEqual(steps['delivery']['action'],'skip')
            data.pop('timed_lrc')
            result=sr.plan_song(data,base_dir=root,deliver_enabled=True,
                                versions=['on'],subtitle_engine='nico')
            step=next(x for x in result['steps'] if x['id']=='delivery')
            self.assertEqual(step['action'],'awaiting_confirmation')
            self.assertIn('逐字时间轴',step['reason'])

    def test_nico_delivery_n3_and_resume_use_related_inputs_only(self):
        from zipfile import ZipFile
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            data,cfg,lrc,roles=self.fixtures(root)
            seen=[]
            font=root/'cue.ttf'
            font.write_bytes(b'old font stub')
            data['cue_font_file']=font.name
            def native(bg,tracks,dest,lrc_path,settings,role_data,fmt,progress):
                self.assertEqual(role_data,roles)
                self.assertEqual(Path(lrc_path),lrc)
                self.assertEqual(settings['cue_font_file'],str(font))
                seen.append(settings['layout']['lyrics_interval'])
                dest.mkdir(parents=True)
                name=dest/'On Vocal.mp4'
                name.write_bytes(bytes([seen[-1]]))
                return dict(outputs=[str(name)],delivered={'karaoke_on':str(name)})
            execs={'delivery_nico':native}
            wd=root/'work'
            first=sr.run_song(data,wd,base_dir=root,export_n3proj=True,
                              deliver_enabled=True,versions=['on'],subtitle_engine='nico',executors=execs)
            self.assertEqual(first['overall_status'],'ok',
                             {key:step['error'] for key,step in first['steps'].items()})
            self.assertEqual(first['steps']['delivery']['subtitle_engine'],'nico')
            self.assertTrue(first['steps']['nico']['warnings'])
            n3=Path(first['steps']['nico']['outputs'][0])
            first_video=Path(first['steps']['delivery']['outputs'][0])
            with ZipFile(n3) as z:
                project=json.loads(z.read('0').decode('utf-8-sig'))
                self.assertEqual(Path(project['SourceLyricsInfos'][0]['SourceLyricsPath']),lrc)
            self.assertFalse(first['steps']['nico']['verified_in_nicokara'])
            base=sr.resume_song(wd,executors=execs)
            self.assertEqual(base['last_recomputed'],[])
            compat=sr.resume_song(wd,params_override={'ass_style':{'size':73}},executors=execs)
            self.assertIn('ass',compat['last_recomputed'])
            self.assertNotIn('delivery',compat['last_recomputed'])
            cfg.layout.lyrics_interval=19
            data['extras']['nicokara_studio']=cfg.to_dict()
            edited=sr.resume_song(wd,manifest_override=data,executors=execs)
            self.assertEqual(set(edited['last_recomputed']),{'nico','delivery'})
            self.assertNotEqual(edited['steps']['nico']['outputs'][0],str(n3))
            self.assertEqual(first_video.read_bytes(),b'\x0c')
            font.write_bytes(b'new font stub')
            ref=Path(str(lrc)+'.reference.json')
            ref.write_text('{}',encoding='utf-8')
            refreshed=sr.resume_song(wd,manifest_override=data,executors=execs)
            self.assertIn('delivery',refreshed['last_recomputed'])
            self.assertIn('reference',refreshed['steps']['delivery']['input_fingerprints']['timed_lrc'])
            self.assertEqual(seen,[12,19,19])

    def test_strict_gate_never_treats_ass_as_nico_pixel_coverage(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            data,_cfg,_lrc,_roles=self.fixtures(root)
            native=Mock(return_value={})
            ass_qc=Mock(return_value={'blocking_count':0,'outputs':[]})
            launch=Mock(return_value={})
            bad_qc=Mock(side_effect=RuntimeError("Nico 检查进程异常退出"))
            executors=dict(delivery_nico=native,qc_subtitle_pixels=ass_qc,qc_nico_pixels=bad_qc,open_in=launch)
            result=sr.run_song(data,root/'w',base_dir=root,deliver_enabled=True,
                               versions=['on'],subtitle_engine='nico',strict_qc=True,
                               executors=executors)
            self.assertEqual(result['steps']['delivery']['status'],'awaiting_confirmation')
            self.assertIn('Nico 检查进程异常退出',result['steps']['delivery']['reason'])
            self.assertEqual(result['qc_summary']['subtitle_pixels_engine'],'nico')
            self.assertFalse(result['qc_summary']['passed'])
            self.assertEqual(result["steps"]["ass"]["status"], "done")
            self.assertEqual(result["steps"]["qc_subtitle_pixels"]["status"], "failed")
            for report in ({"engine": "nico", "blocking_count": 0},
                           {"engine": "ass", "blocking_count": 0, "line_count": 1, "samples": [1.5]}):
                with self.subTest(report=report):
                    def invalid(_lrc, _video, _config, _roles, output, _max_samples):
                        output.parent.mkdir(exist_ok=True)
                        output.write_text(json.dumps(report), encoding="utf-8")
                        return report
                    executors["qc_nico_pixels"] = invalid
                    retry = sr.resume_song(root/"w", executors=executors)
                    self.assertIn("有效的 Nico 原生像素报告", retry["steps"]["delivery"]["reason"])
                    self.assertFalse(retry["qc_summary"]["passed"])
            ass_qc.assert_not_called()
            native.assert_not_called()
            launch.assert_not_called()

    def test_strict_real_nico_pixels_check_video_size_and_block_true_overlap(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, cfg, lrc, _roles = self.fixtures(root)
            cfg.layout.mode = "single_bottom"
            data["extras"]["nicokara_studio"] = cfg.to_dict()
            video = root / "tiny.mp4"
            subprocess.run([sr.delivery.get_ffmpeg_exe(), "-nostdin", "-v", "error", "-f", "lavfi",
                            "-i", "color=black:s=640x360:r=24:d=3", "-c:v", "libx264", str(video)],
                           creationflags=sr.delivery.FLAGS, check=True)
            data["exports"]["mad_video"] = video.name
            work = root / "work"
            options = dict(base_dir=root, deliver_enabled=True, versions=["on"], subtitle_engine="nico",
                           strict_qc=True, qc_max_samples=1)
            plan = sr.plan_song(data, work_dir=work, **options)
            planned = {s["id"]: s for s in plan["steps"]}
            self.assertTrue(plan["pipeline_options"]["qc_gates"])
            self.assertIn("Nico 原生", planned["qc_subtitle_pixels"]["reason"])
            self.assertEqual(planned["delivery"]["action"], "run")
            self.assertFalse(work.exists())
            native = Mock(return_value={})
            execs = dict(delivery_nico=native)
            result = sr.run_song(data, work, executors=execs, **options)
            self.assertTrue(result["qc_summary"]["passed"], result["qc_summary"])
            step = result["steps"]["qc_subtitle_pixels"]
            report = json.loads(Path(step["outputs"][0]).read_text("utf-8"))
            self.assertEqual((report["engine"], report["width"], report["height"]), ("nico", 640, 360))
            self.assertEqual(report["samples"], [1.5])
            native.assert_called_once()
            lrc.write_text(lrc.read_text("utf-8") + "[00:01.50]あ[00:02.00]の星[00:02.80]\n", encoding="utf-8")
            blocked = sr.resume_song(work, executors=execs)
            self.assertFalse(blocked["qc_summary"]["passed"])
            step = blocked["steps"]["qc_subtitle_pixels"]
            self.assertEqual(step["status"], "done", step)
            report = json.loads(Path(step["outputs"][0]).read_text("utf-8"))
            self.assertIn("collision", {f["code"] for f in report["findings"]})
            self.assertEqual(blocked["steps"]["delivery"]["status"], "awaiting_confirmation")
            native.assert_called_once()
            accepted = sr.resume_song(work, params_override={"strict_qc": False}, executors=execs)
            self.assertEqual(accepted["steps"]["delivery"]["status"], "done")
            self.assertFalse(accepted["qc_summary"]["passed"])
            self.assertEqual(native.call_count, 2)

    def test_nico_qc_resume_invalidation_and_engine_switch(self):
        from unittest.mock import Mock, patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, cfg, _lrc, roles = self.fixtures(root)
            work = root / "work"
            font = root / "cue.ttf"
            font.write_bytes(b"first font")
            data["cue_font_file"] = font.name
            report = dict(engine="nico", samples=[1.5], line_count=1, finding_count=0, blocking_count=0)
            def ass_qc(_ass, out, _sheet, _cap):
                out.write_text("{}", encoding="utf-8")
                return dict(blocking_count=0)
            execs = {"qc_subtitle_pixels": Mock(side_effect=ass_qc)}
            def resume(**params):
                return sr.resume_song(work, manifest_override=data, params_override=params, executors=execs)
            with patch("nico_renderer.inspect_pixels_subprocess", return_value=report) as inspect:
                first = sr.run_song(data, work, base_dir=root, subtitle_engine="nico",
                                    qc_gates=True, executors=execs)
                step = first["steps"]["qc_subtitle_pixels"]
                self.assertEqual(step["status"], "done", step)
                self.assertEqual(inspect.call_args.args[1].layout.lyrics_interval, 12)
                self.assertEqual(inspect.call_args.args[3], roles)
                self.assertEqual(resume()["last_recomputed"], [])
                self.assertEqual(resume(ass_style={"size": 72})["last_recomputed"], ["ass"])
                inspect.assert_called_once()
                Path(step["outputs"][0]).write_text("{}", encoding="utf-8")
                self.assertEqual(resume()["last_recomputed"], ["qc_subtitle_pixels"])
                cfg.layout.lyrics_interval = 19
                data["extras"]["nicokara_studio"] = cfg.to_dict()
                self.assertEqual(resume()["last_recomputed"], ["qc_subtitle_pixels"])
                self.assertEqual(inspect.call_args.args[1].layout.lyrics_interval, 19)
                font.write_bytes(b"second font")
                self.assertEqual(resume()["last_recomputed"], ["qc_subtitle_pixels"])
                (root / "background.mp4").write_bytes(b"new background")
                self.assertEqual(resume()["last_recomputed"], ["qc_subtitle_pixels"])
                roles["roles"][0]["after"] = "#111111"
                self.assertIn("qc_subtitle_pixels", resume()["last_recomputed"])
                self.assertEqual(resume(qc_max_samples=3)["last_recomputed"], ["qc_subtitle_pixels"])
                self.assertEqual(inspect.call_args.args[4], 3)
                switched = resume(subtitle_engine="ass")
                execs["qc_subtitle_pixels"].assert_called_once()
                self.assertEqual(switched["steps"]["qc_subtitle_pixels"]["engine"], "ass")
                self.assertEqual(resume(subtitle_engine="nico")["last_recomputed"], ["qc_subtitle_pixels"])
                data.pop("timed_lrc")
                missing = resume()
                self.assertFalse(missing["qc_summary"]["passed"])
                self.assertNotIn("qc_subtitle_pixels", missing["steps"])
                disabled = resume(qc_gates=False)
                self.assertNotIn("qc_summary", disabled)

    def test_strict_ass_missing_source_and_failed_audio_gate_cannot_pass(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data, _cfg, lrc, _roles = self.fixtures(root)
            work = root / "work"
            invalid = dict(data, timed_lrc="missing.lrc")
            options = dict(base_dir=root, strict_qc=True, deliver_enabled=True, versions=["on"])
            plan = sr.plan_song(invalid, **options)
            self.assertEqual(next(s["action"] for s in plan["steps"] if s["id"] == "delivery"),
                             "awaiting_confirmation")
            def ass_qc(_ass, out, _sheet, _cap):
                out.parent.mkdir(exist_ok=True)
                out.write_text("{}", encoding="utf-8")
                return dict(blocking_count=0)
            deliver = Mock(return_value={})
            execs = dict(delivery=deliver, qc_subtitle_pixels=ass_qc,
                         qc_audio_drift=Mock(side_effect=RuntimeError("音频解码失败")))
            missing = sr.run_song(invalid, work, executors=execs, **options)
            self.assertFalse(missing["qc_summary"]["passed"])
            stem = root / "stem.wav"
            stem.write_bytes(b"stub")
            failed = sr.resume_song(work, manifest_override=dict(data, instrumental_audio=stem.name),
                                    executors=execs)
            self.assertIn("音频解码失败", failed["steps"]["delivery"]["reason"])
            self.assertFalse(failed["qc_summary"]["passed"])
            deliver.assert_not_called()
            on_only = sr.resume_song(work, manifest_override=data, executors=execs)
            self.assertTrue(on_only["qc_summary"]["passed"])
            self.assertNotIn("qc_audio_drift", on_only["steps"])
            deliver.assert_called_once()

    def test_native_missing_or_partial_lrc_does_not_fall_back(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            data,cfg,lrc,_roles=self.fixtures(root)
            data['extras'].pop('singer_roles')
            orig=data.pop('timed_lrc')
            with patch.object(sr.delivery,'deliver') as call:
                absent=sr.run_song(data,root/'missing',base_dir=root,deliver_enabled=True,
                                   versions=['on'],subtitle_engine='nico')
                self.assertEqual(absent['steps']['delivery']['status'],'awaiting_confirmation')
                call.assert_not_called()
                data['timed_lrc']=orig
                lrc.write_text(lrc.read_text('utf-8')+'未打轴\n',encoding='utf-8')
                partial=sr.run_song(data,root/'partial',base_dir=root,deliver_enabled=True,
                                    versions=['on'],subtitle_engine='nico')
                self.assertEqual(partial['steps']['delivery']['status'],'failed')
                self.assertIn('未打轴',partial['steps']['delivery']['error'])
                call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
