from pathlib import Path
from tempfile import TemporaryDirectory
import os
import copy
import hashlib
import zipfile
import json
import unittest
from unittest.mock import patch

from test_adobe_retime import ir, project, interchange
from tools import build_release
from tools.release_inventory import audit_inventory
from mad.project_compare import compare_projects


class ReleaseReadiness(unittest.TestCase):
    def test_release_rejects_missing_or_reversed_roadmap_boundaries(self):
        start, end = "## 12 项验收清单", "## 历史执行记录 · 2026"
        with TemporaryDirectory() as tmp:
            guide = Path(tmp) / "ROADMAP.md"
            for text in (start + "\ninternal", end + "\n" + start,
                         start + "\n\n" + end, "see " + start + "\ntext\n" + end):
                guide.write_text(text, encoding="utf8")
                with self.assertRaisesRegex(ValueError, "ROADMAP"):
                    build_release._roadmap_bytes(guide)
            guide.write_text(f"private\n{start}\npublic\n{end}\nprivate", encoding="utf8")
            self.assertEqual(build_release._roadmap_bytes(guide), f"{start}\npublic\n".encode())

    def test_portable_python_requires_the_running_bundled_interpreter(self):
        import workflow_state as ws
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "歌紡ぎ portable"
            runtime = root / "runtime"
            runtime.mkdir(parents=True)
            with patch.object(ws, "__file__", str(root / "workflow_state.py")):
                self.assertFalse(ws._uses_portable_python(str(runtime / "python.exe")))
                for name in ("python.exe", "pythonw.exe"):
                    (runtime / name).touch()
                    self.assertTrue(ws._uses_portable_python(str(runtime / name)))
                (root / "python.exe").touch()
                self.assertFalse(ws._uses_portable_python(str(root / "python.exe")))

    def test_release_omits_nested_tests_and_requires_vocabulary(self):
        tracked = b"qt_ui/main.py\0qt_ui/test_example.py\0mad/test_clip.py\0"
        with patch.object(build_release.subprocess, "check_output", return_value=tracked), \
                patch.object(build_release, "RUNTIME_TREES", ()):
            members = set(build_release.release_files())
        self.assertIn(Path("qt_ui/main.py"), members)
        self.assertNotIn(Path("qt_ui/test_example.py"), members)
        self.assertNotIn(Path("mad/test_clip.py"), members)
        with patch.object(build_release, "release_files", return_value=[]):
            _, report = build_release.inspect_release()
        self.assertIn("models/vocab.json", json.dumps(report["errors"]))

    def test_portable_launchers_only_use_local_python(self):
        root = build_release.ROOT
        main = (root / "启动歌紡ぎ.cmd").read_text(encoding="utf8")
        self.assertEqual(main, (root / "启动歌词助手.cmd").read_text(encoding="utf8"))
        for script in (main, (root / "mad/launch.cmd").read_text(encoding="utf8")):
            self.assertIn(r'runtime\python.exe" -X utf8', script)
            self.assertNotRegex(script, r"(?im)^\s*python(?:w)?(?:\.exe)?\s+")
            self.assertIn("exit /b 1", script.lower())

    def test_candidate_manifest_matches_packaged_bytes_and_protects_old_files(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"docs").mkdir()
            (root/"docs/ROADMAP.md").write_text(
                "internal\n## 12 项验收清单\npublic\n## 历史执行记录\nprivate", encoding="utf8")
            (root/"app.py").write_bytes(b"example")
            (root/"README.md").write_text("see [guide](docs/ROADMAP.md)", encoding="utf8")
            files = [Path("docs/ROADMAP.md"), Path("app.py"), Path("README.md")]
            with patch.object(build_release, "ROOT", root), patch.object(
                    build_release, "inspect_release", return_value=(files, {"ok": True})), patch.object(
                    build_release, "_source_revision", return_value={"head": "abc", "dirty": True}):
                target = build_release.build("v1.0.0-rc.1")
                manifest = target.with_suffix(".manifest.json")
                sha = target.with_suffix(".zip.sha256")
                data = json.loads(manifest.read_bytes())
                self.assertEqual(data["sha256"], hashlib.sha256(target.read_bytes()).hexdigest())
                self.assertEqual(sha.read_text().split(), [data["sha256"], target.name])
                with zipfile.ZipFile(target) as z:
                    self.assertNotIn(b"private", z.read("KaraokeMAD/app/docs/ROADMAP.md"))
                    top_entries = {name.split("/")[1] for name in z.namelist() if name.startswith("KaraokeMAD/")}
                    self.assertEqual(top_entries, {"app", "启动歌紡ぎ.cmd", "README.md"})
                    launcher_txt = z.read("KaraokeMAD/启动歌紡ぎ.cmd").decode("utf8")
                    self.assertIn(r'app\runtime\pythonw.exe" -X utf8 "%~dp0app\app.py"', launcher_txt)
                    self.assertIn(r'app\runtime\python.exe" -X utf8 "%~dp0app\app.py"', launcher_txt)
                    self.assertIn("](app/docs/ROADMAP.md)", z.read("KaraokeMAD/README.md").decode("utf8"))
                    for entry in data["files"]:
                        raw = z.read(entry["path"])
                        self.assertEqual(entry["bytes"], len(raw))
                        self.assertEqual(entry["sha256"], hashlib.sha256(raw).hexdigest())
                for old in (target, sha, manifest):
                    before = old.read_bytes()
                    with self.assertRaises(FileExistsError):
                        build_release.build("v1.0.0-rc.1")
                    self.assertEqual(old.read_bytes(), before)
                    old.unlink()

    def test_editing_lite_links_companion_without_overwriting(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "models").mkdir()
            (root / "models" / "fixture.onnx").write_bytes(b"fixture-only")
            (root / "models" / "vocab.json").write_text("{}", encoding="utf8")
            with patch.object(build_release, "ROOT", root), patch.object(
                    build_release, "OPTIONAL_ONNX", ("fixture.onnx",)), patch.object(
                    build_release, "inspect_release",
                    return_value=([Path("models/vocab.json")], {"ok": True})), patch.object(
                    build_release, "_source_revision", return_value={"head": "same", "dirty": False}):
                target = build_release.build("v0.95.0-beta", lite=True)
                main = json.loads(target.with_suffix(".manifest.json").read_bytes())
                companion = target.parent / main["model_companion"]["archive"]
                addon = json.loads(companion.with_suffix(".manifest.json").read_bytes())
                self.assertEqual(main["git"], addon["git"])
                self.assertEqual(addon["editing_lite"]["sha256"], main["sha256"])
                self.assertEqual(main["model_companion"]["sha256"], hashlib.sha256(companion.read_bytes()).hexdigest())
                with zipfile.ZipFile(target) as bundle:
                    self.assertIn("KaraokeMAD/app/models/vocab.json", bundle.namelist())
                    self.assertIn("KaraokeMAD/app/portable-edition.json", bundle.namelist())
                    self.assertFalse(any(name.endswith(".onnx") for name in bundle.namelist()))
                with zipfile.ZipFile(companion) as bundle:
                    self.assertEqual(bundle.namelist(), ["models/fixture.onnx"])
                    self.assertEqual(addon["files"][0]["sha256"], hashlib.sha256(bundle.read("models/fixture.onnx")).hexdigest())
                old = companion.read_bytes()
                with self.assertRaises(FileExistsError):
                    build_release.build("v0.95.0-beta", lite=True)
                self.assertEqual(companion.read_bytes(), old)

    def test_save_pair_keeps_old_files_and_edits_when_locked(self):
        with TemporaryDirectory() as tmp:
            session = ir.TimelineSession(project())
            main = session.save(Path(tmp)/"mad_project.json", also_write_legacy=True)
            legacy = main.with_name("timeline.json")
            old = {p: p.read_bytes() for p in (main, legacy)}
            session.apply_op(dict(op="set_clip_props", clip_id="slow", scale=125, locked=True))
            write = ir.write_json_atomic
            for locked in (main, legacy):
                def save(path, data):
                    if path == locked:
                        raise PermissionError(path)
                    write(path, data)
                with patch.object(ir, "write_json_atomic", side_effect=save), self.assertRaises(PermissionError):
                    session.save(also_write_legacy=True)
                self.assertTrue(session.dirty)
                self.assertEqual(old, {p: p.read_bytes() for p in Path(tmp).iterdir()})
            session.save(also_write_legacy=True)
            self.assertTrue(session.compare_with_disk()["equal"])
            self.assertTrue(ir.TimelineSession.load(main).video_clips[0]["locked"])
            current = main.read_bytes()
            legacy.write_bytes(b'{"external":true}')
            with self.assertRaises(FileExistsError):
                session.save(also_write_legacy=True)
            self.assertEqual(current, main.read_bytes())
            self.assertEqual(b'{"external":true}', legacy.read_bytes())

    def test_legacy_import_and_external_edits_do_not_overwrite(self):
        with TemporaryDirectory() as tmp:
            legacy = Path(tmp)/"timeline.json"
            legacy.write_text(json.dumps(ir.to_legacy_timeline(project())), encoding="utf8")
            session = ir.TimelineSession.load(legacy)
            main = session.save(also_write_legacy=True)
            self.assertNotEqual(main, legacy)
            self.assertEqual(ir.SCHEMA, json.loads(main.read_bytes())["schema"])
            self.assertIn("cuts", json.loads(legacy.read_bytes()))
            with self.assertRaises(FileExistsError):
                ir.TimelineSession.load(legacy).save(also_write_legacy=True)
            imported = ir.TimelineSession.save_import(project(), Path(tmp))
            self.assertNotEqual(imported.path.parent, main.parent)
            main.write_bytes(b'{"external":true}')
            os.utime(main, (100,100))
            with self.assertRaises(FileExistsError):
                session.save(also_write_legacy=True)
            self.assertEqual(main.read_bytes(), b'{"external":true}')
            main.unlink()
            with self.assertRaises(FileExistsError):
                session.save()

    def test_release_manifest(self):
        entries, report = build_release.inspect_release()
        self.assertTrue(report["ok"], report["errors"][:5])
        self.assertEqual(report["total_files"], len(entries))
        self.assertEqual(len(entries), len(set(entries)))
        for directory in ("", "qt_ui", "mad"):
            for path in (build_release.ROOT / directory).glob("*.py"):
                if not path.name.startswith("test_"):
                    self.assertIn(path.relative_to(build_release.ROOT), entries)
        self.assertFalse(any(p.name.startswith("test_") and len(p.parts) == 1
                             or p.parts[:2] == ("mad", "check") for p in entries))

    def test_inventory_rejects_personal_and_duplicate_entries(self):
        entries = [('C:/SecretName/songs/audio.wav', 1), ('b/code.py', 0), ('B/code.py', 1),
                   ('utatsumugi.project.json', 1), ('../extra', 1), ('vendor/a.pem.key', 3),
                   ('lib/__pycache__/cache.pyc', 10)]
        r = audit_inventory(entries, ['b/code.py', 'model.onnx'])
        self.assertFalse(r['ok'])
        self.assertNotIn('SecretName', json.dumps(r))
        self.assertTrue({'empty_required_file','windows_case_conflict','personal_project_file',
                         'private_key_or_secret','absolute_path','path_traversal','missing_required',
                         'cache_or_temp_artifact'} <= {e['code'] for e in r['errors']})
        good = [('runtime/Lib/venv/__init__.py', 12), ('vendor/certifi/cacert.pem', 24),
                ('vendor/dep/tests/test_abc.py', 5), ('models/mad/tokenizer.json', 7)]
        self.assertTrue(audit_inventory(good, [])['ok'])

    def test_save_reopen_diff_is_read_only(self):
        with TemporaryDirectory() as tmp:
            session = ir.TimelineSession(project())
            dest = session.save(Path(tmp)/'mad_project.json')
            self.assertTrue(session.compare_with_disk()['equal'])
            raw = dest.read_bytes()
            session.video_clips[0].update(scale=125, locked=True, frame=10)
            session.audio_tracks.clear()
            before = copy.deepcopy(session.project)
            changes = session.compare_with_disk()['changes']
            self.assertTrue({'scale','locked','frame'} <= {i['path'].split('.')[-1] for i in changes})
            self.assertTrue(any('audio' in i['path'] for i in changes))
            self.assertEqual(raw, dest.read_bytes())
            self.assertEqual(before, session.project)

    def test_comparison_handles_legacy_and_duplicate_ids(self):
        before = ir.from_legacy_timeline(ir.to_legacy_timeline(project()))
        after = copy.deepcopy(before)
        after['updated_at'] = 'later'
        after['ui_state'] = {'zoom': 5}
        self.assertTrue(compare_projects(before, after)['equal'])
        after['media']['videos'][0]['path'] = 'elsewhere/a.mp4'
        clips = after['tracks']['video'][0]['clips']
        clips[1]['id'] = clips[0]['id']
        changes = compare_projects(before, after)['changes']
        self.assertTrue(any(c['kind'] == 'duplicate_id' for c in changes))
        self.assertTrue(any('videos' in c['path'] and c['path'].endswith('.path') for c in changes))

    def test_source_scale(self):
        session = ir.TimelineSession(project())
        op = dict(op="set_source_scale", clip_id="slow", scale=125)
        def scales(s):
            return [c["scale"] for c in s.video_clips]
        session.apply_op(op)
        self.assertEqual(scales(session), [125, 100, 125])
        session.undo()
        self.assertEqual(scales(session), [100] * 3)
        session.video_clips[-1]["locked"] = True
        session.apply_op(op)
        with TemporaryDirectory() as folder:
            saved = session.save(Path(folder) / "project.json")
            restored = ir.TimelineSession.load(saved)
            self.assertEqual(scales(restored), [125, 100, 100])
            restored.apply_op(dict(op, scale=100))
            self.assertEqual(scales(restored), [100] * 3)
            restored.project["tracks"]["video"][0]["locked"] = True
            with self.assertRaises(ValueError):
                restored.apply_op(op)

    def test_busy_xml(self):
        with TemporaryDirectory() as folder:
            dest = Path(folder) / "edit.xml"
            dest.write_bytes(b"original")
            busy = PermissionError()
            busy.winerror = 32
            with patch.object(Path, "replace", side_effect=busy) as replace, patch("atomic_files.time.sleep"):
                with self.assertRaises(PermissionError):
                    interchange.export_fcp7_xml(project(), dest)
                self.assertEqual(replace.call_count, 6)
            self.assertEqual(dest.read_bytes(), b"original")
            self.assertEqual(list(dest.parent.iterdir()), [dest])

    @unittest.skipUnless(os.name == "nt", "Windows rename")
    def test_busy_wav_and_collision(self):
        import backing_vocals as bv
        with TemporaryDirectory() as folder:
            dest = Path(folder) / "mix.wav"
            samples = bv.np.zeros(100)
            busy = PermissionError()
            busy.winerror = 32
            with patch.object(Path, "rename", side_effect=busy) as rename, patch("atomic_files.time.sleep"):
                with self.assertRaises(PermissionError):
                    bv._write_wav_atomic(dest, samples)
                self.assertEqual(rename.call_count, 6)
            self.assertFalse(list(dest.parent.iterdir()))
            dest.write_bytes(b"original")
            with self.assertRaises(FileExistsError):
                bv._write_wav_atomic(dest, samples)
            self.assertEqual(dest.read_bytes(), b"original")
            self.assertEqual(list(dest.parent.iterdir()), [dest])
