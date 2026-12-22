import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import batch_projects as batch
import n3_model
from workflow_state import PROJECT_FILENAME, SCHEMA_VERSION, ProjectContext


def put(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def get(path):
    return json.loads(path.read_text(encoding="utf-8"))


class TestBatchProjects(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "歌曲"
        self.source.mkdir()
        self.out = self.root / "新工程"

    def test_dry_run_and_batch_generated_timing_review(self):
        import auto_timing
        fixtures = self.root / "review"
        fixtures.mkdir()
        paths = {}
        for name in ("manual", "new"):
            folder = fixtures / name
            folder.mkdir()
            axis = put(folder / "manual.lrc", "[00:01.00]あ[00:02.00]\n")
            paths[name] = folder / PROJECT_FILENAME
            data = {"schema": SCHEMA_VERSION, "song_title": name,
                    "source_audio": str(put(folder / "example.wav", "fixture")),
                    "lyrics_file": str(put(folder / "draft.txt", "あ")),
                    "timed_lrc": str(axis) if name == "manual" else ""}
            put(paths[name], json.dumps(data))
        before = {p: p.read_bytes() for p in fixtures.rglob("*") if p.is_file()}
        preview = batch.preview_batch_projects(fixtures, steps=("align", "export_srt"))
        self.assertEqual({v["steps"]["export_srt"] for v in preview["items"]}, {"ready", "needs_review"})
        self.assertEqual(before, {p: p.read_bytes() for p in fixtures.rglob("*") if p.is_file()})
        with patch.object(auto_timing, "auto_align"), patch.object(auto_timing, "render_lrc_document", return_value="[00:01.00]あ[00:02.00]"):
            report = batch.run_batch_projects(fixtures, steps=("align", "export_srt"))
        blocked = next(x for x in report["items"] if x["title"] == "new")
        self.assertIn("待人工确认", blocked["steps"]["export_srt"])
        self.assertFalse((paths["new"].parent / "exports").exists())
        self.assertTrue((paths["manual"].parent / "exports" / "manual.srt").is_file())
        saved = get(paths["new"])
        batch.approve_batch_timing(paths["new"])
        report = batch.run_batch_projects(fixtures, steps=("export_srt",))
        self.assertEqual(next(x for x in report["items"] if x["title"] == "new")["steps"]["export_srt"], "done")
        put(Path(saved["timed_lrc"]), "[00:01.25]あ[00:02.00]\n")
        report = batch.run_batch_projects(fixtures, steps=("export_srt",))
        self.assertIn("待人工确认", next(x for x in report["items"] if x["title"] == "new")["steps"]["export_srt"])

    def test_versioned_exports_preserve_existing_and_stale_review(self):
        song = self.root / "real"
        song.mkdir()
        axis = put(song / "score.lrc", "[00:01.00]あ[00:02.00]\n")
        mf = put(song / PROJECT_FILENAME, json.dumps({
            "schema": SCHEMA_VERSION, "timed_lrc": str(axis),
            "extras": {"batch_timing_review": {"approved_sha256": None}},
        }))
        out = song / "exports"
        out.mkdir()
        external = put(out / "score.srt", "keep this unrelated export")
        snapshot = batch.timing_review_snapshot(mf)
        batch.approve_batch_timing(mf, expected_sha256=snapshot["sha256"])
        first = batch.run_batch_projects([mf], steps=["export_srt"])
        artifact = Path(first["items"][0]["outputs"]["karaoke_srt"])
        old = artifact.read_bytes()
        self.assertNotEqual(external, artifact)
        self.assertEqual(external.read_text(), "keep this unrelated export")
        self.assertTrue(artifact.with_suffix(".srt.batch.json").is_file())
        put(axis, "[00:01.40]い[00:02.00]\n")
        with self.assertRaisesRegex(ValueError, "时间轴已变动"):
            batch.approve_batch_timing(mf, expected_sha256=snapshot["sha256"])
        blocked = batch.run_batch_projects([mf], steps=["export_srt"])
        self.assertEqual(blocked["items"][0]["status"], "needs_review")
        batch.approve_batch_timing(mf, expected_sha256=batch.timing_review_snapshot(mf)["sha256"])
        second = batch.run_batch_projects([mf], steps=["export_srt"])
        newer = Path(second["items"][0]["outputs"]["karaoke_srt"])
        self.assertNotEqual(newer, artifact)
        self.assertIn("い", newer.read_text(encoding="utf-8-sig"))
        self.assertEqual(artifact.read_bytes(), old)

    def song(self, name, audio="music.wav"):
        folder = self.source / name
        folder.mkdir()
        put(folder / audio, "audio")
        return folder

    def test_preview_is_readonly_then_creates_openable_project_and_style_only(self):
        song = self.song("星の歌 [01]", "source.flac")
        put(song / "source.mp3", "same stem, other encoding")
        lyric = put(song / "同步.lrc", "[00:00.12]星[00:00.43]が[00:00.74]\n[00:01.00]光[00:01.31]る[00:01.58]\n")
        sidecar = put(song / f"{lyric.name}.reference.json", '{"version":1}')
        put(song / "背景.mp4", "video")
        another = self.song("Second")
        put(another / "歌词.txt", "synthetic lyrics")
        template = self.root / PROJECT_FILENAME
        cfg = n3_model.default_config()
        cfg.cue_font_file = "old-song-cue.ttf"
        cfg.layout.lyrics_interval = 37
        cfg.active_preset.main_font.edge2 = 17
        put(template, json.dumps({
            "schema": SCHEMA_VERSION, "source_audio": "never-copy.wav", "nicokara_project": "never-copy.n3proj",
            "extras": {"nicokara_studio": cfg.to_dict(), "ass_style": {"size": 46},
                       "singer_roles": {"never_copy": True}, "references": ["old.jpg"]},
        }))
        old = {p: hashlib.sha256(p.read_bytes()).digest() for p in self.source.rglob("*") if p.is_file()}
        plan = batch.plan_projects(self.source, self.out, template=template)
        self.assertFalse(self.out.exists())
        self.assertEqual(plan["counts"], {"ready": 2})
        for item in plan["items"]:
            mf = item["manifest"]
            self.assertEqual(set(mf["extras"]), {"nicokara_studio", "ass_style"})
            self.assertEqual(mf["extras"]["ass_style"]["size"], 46)
            self.assertEqual(mf["extras"]["nicokara_studio"]["layout"]["lyrics_interval"], 37)
            self.assertEqual(mf["extras"]["nicokara_studio"]["cue_font_file"], "")
            self.assertEqual(mf["nicokara_project"], "")
        result = batch.create_projects(plan)
        self.assertEqual(result["counts"], {"created": 2})
        self.assertEqual({p.name for p in self.out.iterdir()}, {song.name, another.name})
        ctx = ProjectContext()
        with patch("workflow_state.remember_project"):
            ctx.open_project(self.out / song.name / PROJECT_FILENAME)
        self.assertEqual(Path(ctx.source_audio), song / "source.flac")
        self.assertEqual(Path(ctx.timed_lrc), lyric)
        self.assertEqual(Path(ctx.reference_json), sidecar)
        self.assertEqual(Path(ctx.mad_work_dir), self.out / song.name / "mad")
        self.assertEqual({p: hashlib.sha256(p.read_bytes()).digest() for p in self.source.rglob("*") if p.is_file()}, old)
        with self.assertRaisesRegex(ValueError, "重新预览"):
            batch.create_projects(plan)

    def test_ambiguity_leaves_fields_empty_and_unsupported_songs_are_isolated(self):
        song = self.song("ambiguous")
        put(song / "alternative.mp3", "alternate")
        two_lines = "[00:00.12]一[00:00.43]二[00:00.74]\n[00:01.00]三[00:01.31]四[00:01.58]\n"
        put(song / "A.lrc", two_lines)
        put(song / "B.lrc", two_lines)
        self.song("old").joinpath(PROJECT_FILENAME).write_bytes(b"{malformed but still a project}")
        empty = self.source / "empty"
        empty.mkdir()
        put(empty / "说明.txt", "example")
        self.song("collision")
        self.out.mkdir()
        old_target = self.out / "collision"
        old_target.mkdir()
        put(old_target / PROJECT_FILENAME, "don't touch")
        plan = batch.plan_projects(self.source, self.out)
        self.assertEqual(plan["counts"], {"review": 1, "skipped": 3})
        item = next(i for i in plan["items"] if i["title"] == "ambiguous")
        self.assertEqual(set(item["candidates"]), {"source_audio", "timed_lrc"})
        self.assertFalse(any(item["manifest"][k] for k in ("source_audio", "lyrics_file", "timed_lrc")))
        result = batch.create_projects(plan)
        self.assertEqual(result["counts"], {"created": 1, "skipped": 3})
        self.assertEqual((old_target / PROJECT_FILENAME).read_text(), "don't touch")
        self.assertFalse((self.out / "old").exists())
        self.assertFalse((self.out / "empty").exists())

    def test_alias_boundaries_stale_previews_and_batch_error_isolation(self):
        a, b = self.song("A"), self.song("B")
        with self.assertRaisesRegex(ValueError, "互相包含"):
            batch.plan_projects(self.source, self.source / "out")
        with self.assertRaisesRegex(ValueError, "互相包含"):
            batch.plan_projects(self.source, self.root)
        plan = batch.plan_projects(self.source, self.out)
        put(a / "another.wav", "new since preview")
        with self.assertRaisesRegex(ValueError, "重新预览"):
            batch.create_projects(plan)
        self.assertFalse(self.out.exists())
        plan = batch.plan_projects(self.source, self.out)
        original = batch._create_manifest
        with patch.object(batch, "_create_manifest", side_effect=lambda path, manifest: (
            (_ for _ in ()).throw(PermissionError("A is not writable"))
            if path.parent.name == "A" else original(path, manifest))):
            result = batch.create_projects(plan)
        self.assertEqual(result["counts"], {"error": 1, "created": 1})
        self.assertEqual(get(self.out / b.name / PROJECT_FILENAME)["song_title"], b.name)

    def test_link_ignored_even_under_a_real_song(self):
        song = self.song("本地歌曲")
        local = self.root / "do-not-traverse"
        local.mkdir()
        put(local / "歌词.txt", "bound outside")
        link = song / "linked"
        top_link = self.source / "alias"
        try:
            link.symlink_to(local, target_is_directory=True)
            top_link.symlink_to(local, target_is_directory=True)
        except OSError:
            # The Windows test runner may lack the Symlink privilege.
            link.mkdir(exist_ok=True)
            top_link.mkdir(exist_ok=True)
            put(link / "歌词.txt", "don't bind")
            fake_attrs = {link, top_link}
        else:
            fake_attrs = set()
        real = batch.song_runner._is_reparse_point
        with patch.object(batch.song_runner, "_is_reparse_point", side_effect=lambda p: (
            p in fake_attrs or real(p)
        )):
            plan = batch.plan_projects(self.source, self.out)
        self.assertEqual(plan["counts"], {"review": 1, "skipped": 1})
        self.assertEqual(next(i["manifest"]["lyrics_file"] for i in plan["items"] if "manifest" in i), "")

    def test_empty_input_and_unrelated_template_do_not_create_output(self):
        result = batch.create_projects(batch.plan_projects(self.source, self.out))
        self.assertEqual(result["items"], [])
        self.assertFalse(self.out.exists())
        file = put(self.root / "not-a-template.json", '{"schema":"unknown","extras":{}}')
        with self.assertRaisesRegex(ValueError, "须是"):
            batch.plan_projects(self.source, self.out, template=file)

    def test_run_batch_projects_exports_resumes_and_isolates_errors(self):
        lrc_body = "[00:01.00]星[00:01.50]空[00:02.00]\n[00:03.00]光[00:03.50]る[00:04.00]\n"
        s1 = self.song("SongA")
        put(s1 / "a.lrc", lrc_body)
        s2 = self.song("SongB")
        put(s2 / "b.lrc", lrc_body)
        plan = batch.plan_projects(self.source, self.out)
        self.assertEqual(batch.create_projects(plan)["counts"], {"created": 2})

        # Add a 3rd broken song manifest to confirm error isolation
        bad_dir = self.out / "SongBad"
        bad_dir.mkdir()
        put(bad_dir / PROJECT_FILENAME, "{bad json")

        res1 = batch.run_batch_projects(
            self.out,
            steps=("export_ass", "export_srt", "export_vtt"),
            skip_completed=True,
        )
        self.assertEqual(res1["schema"], batch.RUN_RESULT)
        self.assertEqual(res1["counts"].get("done"), 2)
        self.assertEqual(res1["counts"].get("error"), 1)
        self.assertTrue((self.out / batch.RUN_STATE_FILENAME).is_file())
        m1 = get(self.out / "SongA" / PROJECT_FILENAME)
        for key in ("karaoke_ass", "karaoke_srt", "karaoke_vtt"):
            self.assertTrue(Path(m1["exports"][key]).is_file())

        # Second run with skip_completed=True skips the 2 completed songs from breakpoint state
        res2 = batch.run_batch_projects(
            self.out,
            steps=("export_ass", "export_srt", "export_vtt"),
            skip_completed=True,
        )
        self.assertEqual(res2["counts"].get("skipped"), 2)
        self.assertEqual(res2["counts"].get("error"), 1)

    def test_run_batch_projects_supports_pause_and_cancel(self):
        import threading

        lrc_body = "[00:01.00]空[00:01.50]へ[00:02.00]\n[00:03.00]光[00:03.50]る[00:04.00]\n"
        for name in ("One", "Two"):
            s = self.song(name)
            put(s / f"{name}.lrc", lrc_body)
        batch.create_projects(batch.plan_projects(self.source, self.out))

        # Immediate cancel stops cleanly
        cancel_ev = threading.Event()
        cancel_ev.set()
        res_c = batch.run_batch_projects(self.out, steps=("export_srt",), cancel_event=cancel_ev)
        self.assertTrue(res_c["cancelled"])
        self.assertEqual(res_c["counts"].get("cancelled"), 1)

        # Pause pauses execution until resumed by another thread
        pause_ev = threading.Event()
        pause_ev.set()
        resumed = threading.Event()

        def _unpause():
            threading.Event().wait(0.15)
            resumed.set()
            pause_ev.clear()

        t = threading.Thread(target=_unpause, daemon=True)
        t.start()
        res_p = batch.run_batch_projects(self.out, steps=("export_srt",), pause_event=pause_ev)
        t.join(timeout=2)
        self.assertTrue(resumed.is_set())
        self.assertFalse(res_p["cancelled"])
        self.assertEqual(res_p["counts"].get("done"), 2)


if __name__ == "__main__":
    unittest.main()
