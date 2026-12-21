"""Unit tests for portable_check.py (read-only portable workstation self-check)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import portable_check


def _build_mini_workstation(
    root: Path,
    *,
    include_gpu: bool = False,
    include_models: bool = True,
    corrupt_vocab_bytes: bool = False,
    zero_size_mdx: bool = False,
    pth_lines: list[str] | None = None,
) -> Path:
    """Create a tiny synthetic workstation directory tree in a temp directory."""
    root.mkdir(parents=True, exist_ok=True)
    for rel in portable_check.KEY_WORKSTATION_FILES:
        stub = root / rel
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_text(f"# stub {rel}\n", encoding="utf-8")
    for rel in portable_check.KEY_WORKSTATION_DIRS:
        (root / rel).mkdir(parents=True, exist_ok=True)

    # Portable Python stub
    rt = root / "runtime"
    rt.mkdir(parents=True, exist_ok=True)
    (rt / "python.exe").write_bytes(b"MZ_STUB_PY")
    lines = pth_lines if pth_lines is not None else [
        ".",
        "Lib",
        "DLLs",
        "..",
        "../vendor",
        "../audio_vendor",
        "../ui_vendor",
    ]
    (rt / "python313._pth").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Qt plugins stub
    qt_plat = root / "ui_vendor" / "PySide6" / "plugins" / "platforms"
    qt_plat.mkdir(parents=True, exist_ok=True)
    (qt_plat / "qwindows.dll").write_bytes(b"DLL_WIN")
    (qt_plat / "qoffscreen.dll").write_bytes(b"DLL_OFF")
    img_dir = root / "ui_vendor" / "PySide6" / "plugins" / "imageformats"
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "qpng.dll").write_bytes(b"DLL_PNG")

    # Core vendor libs stub
    for base, pkg in portable_check.REQUIRED_VENDOR_PACKAGES:
        pkg_dir = root / base / pkg
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")

    # Bundled FFmpeg stub
    ff_dir = root / "audio_vendor" / "imageio_ffmpeg" / "binaries"
    ff_dir.mkdir(parents=True, exist_ok=True)
    (ff_dir / "ffmpeg-win-x86_64-stub.exe").write_bytes(b"MZ_STUB_FFMPEG")

    # ONNX runtime (CPU always, GPU optional)
    (root / "audio_vendor" / "onnxruntime").mkdir(parents=True, exist_ok=True)
    if include_gpu:
        (root / "gpu_vendor" / "onnxruntime").mkdir(parents=True, exist_ok=True)

    # Optional UI assets
    (root / "ui_assets").mkdir(parents=True, exist_ok=True)
    (root / "vendor" / "tkinterdnd2").mkdir(parents=True, exist_ok=True)

    # Models (use tiny sparse/exact-size or targeted test fixtures without writing hundreds of MB)
    if include_models:
        (root / "models" / "mad").mkdir(parents=True, exist_ok=True)
        # vocab.json is only 1100 bytes; write exact 1100 bytes (corrupted or placeholder)
        vocab_path = root / "models" / "vocab.json"
        if corrupt_vocab_bytes:
            vocab_path.write_bytes(b"X" * 1100)
        else:
            vocab_path.write_bytes(b"0" * 1100)
        if zero_size_mdx:
            (root / "models" / "UVR-MDX-NET-Inst_HQ_3.onnx").write_bytes(b"")
    return root


def _ok_py_probe(providers: list[str] | None = None):
    provs = providers if providers is not None else ["CPUExecutionProvider"]

    def _probe(_py: Path, _root: Path) -> dict:
        return {
            "ok": True,
            "state": "ok",
            "data": {
                "version": "3.13.14",
                "modules": {
                    "PySide6": True,
                    "PIL": True,
                    "numpy": True,
                    "scipy": True,
                    "janome": True,
                    "pykakasi": True,
                    "jaconv": True,
                    "fontTools": True,
                },
                "onnx_providers": provs,
                "onnx_error": "",
            },
        }

    return _probe


def _ok_ffmpeg_probe(libass: bool = True):
    def _probe(_ff: Path, _root: Path) -> dict:
        return {
            "ok": True,
            "state": "ok",
            "version": "9.0.2-test",
            "libass_ass": libass,
            "libass_subtitles": libass,
        }

    return _probe


def _ok_fonts_probe(families: list[str] | None = None):
    fams = families if families is not None else ["Meiryo", "Yu Gothic"]

    def _probe(_root: Path) -> dict:
        return {
            "available_families": list(fams),
            "missing_families": [f for f, _ in portable_check.COMMON_JP_FONTS if f not in fams],
            "sources": {f: "system_fonts" for f in fams},
            "bundled_font_count": 0,
            "system_fonts_checked": True,
            "inaccessible": False,
        }

    return _probe


def _none_external_probe(_spec: dict) -> dict:
    return {"status": "missing", "source": "none", "reason": "not_installed"}


class TestPortableCheck(unittest.TestCase):
    def test_relocated_cpu_only_no_adobe_no_n3_still_core_ready(self) -> None:
        """Relocated CJK/bracket path in CPU-only env without Adobe/GPU/N3 must pass core_ready."""
        with tempfile.TemporaryDirectory() as tmp:
            relocated = Path(tmp) / "[便携] 歌紡ぎ テスト dir"
            _build_mini_workstation(relocated, include_gpu=False, include_models=False)

            path_before = os.environ.get("PATH")
            report = portable_check.check_portable(
                relocated,
                verify_hashes=False,
                probe_runtime=True,
                probe_external=True,
                python_probe=_ok_py_probe(["CPUExecutionProvider"]),
                ffmpeg_probe=_ok_ffmpeg_probe(True),
                fonts_probe=_ok_fonts_probe(["Meiryo"]),
                external_probe=_none_external_probe,
            )
            self.assertEqual(os.environ.get("PATH"), path_before)

            self.assertEqual(report["schema"], portable_check.SCHEMA)
            self.assertTrue(report["target"]["accessible"])
            self.assertEqual(report["target"]["name"], "[便携] 歌紡ぎ テスト dir")
            self.assertTrue(report["summary"]["core_ready"])
            self.assertEqual(report["summary"]["status"], "ready")

            # Four separate sections exist
            self.assertGreaterEqual(len(report["core_required"]), 5)
            self.assertGreaterEqual(len(report["optional_features"]), 2)
            self.assertEqual(len(report["models"]), 10)
            self.assertGreaterEqual(len(report["external_tools"]), 6)

            # GPU and external tools are missing, yet core_ready stayed True
            gpu_item = next(i for i in report["optional_features"] if i["id"] == "gpu_acceleration")
            self.assertEqual(gpu_item["status"], "missing")
            ext_ae = next(i for i in report["external_tools"] if i["id"] == "ext_after_effects")
            ext_n3 = next(i for i in report["external_tools"] if i["id"] == "ext_nicokara")
            self.assertEqual(ext_ae["status"], "missing")
            self.assertEqual(ext_n3["status"], "missing")

            # No unrelated host paths leaked anywhere in serialized JSON
            dumped = json.dumps(report, ensure_ascii=False)
            self.assertNotIn(str(Path(tmp)), dumped)
            user_profile = os.environ.get("USERPROFILE", "")
            if user_profile:
                self.assertNotIn(user_profile, dumped)
            repo_dir = str(Path(__file__).resolve().parent)
            self.assertNotIn(repo_dir, dumped)

    def test_missing_core_files_and_bad_pth_relocation(self) -> None:
        """Missing core executables/Qt plugins or absolute _pth entries must mark core_ready False."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "broken_ws"
            _build_mini_workstation(
                root,
                include_models=False,
                pth_lines=[".", "Lib", r"C:\Hardcoded\OtherMachine\vendor"],
            )
            (root / "ui_vendor" / "PySide6" / "plugins" / "platforms" / "qwindows.dll").unlink()
            (root / "audio_vendor" / "imageio_ffmpeg" / "binaries" / "ffmpeg-win-x86_64-stub.exe").unlink()
            (root / "karaoke.py").unlink()

            report = portable_check.check_portable(
                root,
                probe_runtime=True,
                probe_external=False,
                python_probe=_ok_py_probe(["CPUExecutionProvider"]),
                ffmpeg_probe=_ok_ffmpeg_probe(True),
                fonts_probe=_ok_fonts_probe(["Meiryo"]),
            )
            self.assertFalse(report["summary"]["core_ready"])
            self.assertEqual(report["summary"]["status"], "incomplete")

            by_id = {item["id"]: item for item in report["core_required"]}
            self.assertEqual(by_id["key_files"]["status"], "missing")
            self.assertIn("karaoke.py", by_id["key_files"]["details"]["missing_items"])
            self.assertEqual(by_id["portable_python"]["status"], "incompatible")
            self.assertTrue(by_id["portable_python"]["details"]["pth"]["has_absolute_paths"])
            self.assertEqual(by_id["qt_plugins"]["status"], "missing")
            self.assertEqual(by_id["ffmpeg_libass"]["status"], "missing")
            # Ensure hardcoded absolute _pth path was NOT leaked into report JSON
            dumped = json.dumps(report, ensure_ascii=False)
            self.assertNotIn(r"C:\Hardcoded\OtherMachine\vendor", dumped)

    def test_corrupted_models_size_and_sha256_without_downloading(self) -> None:
        """Detect 0-byte/wrong-size models by default and SHA-256 mismatch with --verify-hashes."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "model_ws"
            _build_mini_workstation(
                root,
                include_models=True,
                corrupt_vocab_bytes=True,
                zero_size_mdx=True,
            )

            # Guard against any network download attempt
            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("Must never download")):
                # Default (size-only): MDX 0-byte fails; vocab 1100-byte passes size check
                r_fast = portable_check.check_portable(
                    root,
                    verify_hashes=False,
                    probe_runtime=False,
                    probe_external=False,
                    fonts_probe=_ok_fonts_probe(["Meiryo"]),
                )
                fast_models = {m["id"]: m for m in r_fast["models"]}
                mdx = fast_models["model_audio_uvr_mdx_net_inst_hq_3_onnx"]
                vocab = fast_models["model_audio_vocab_json"]
                self.assertEqual(mdx["status"], "corrupted")
                self.assertEqual(mdx["details"]["reason"], "empty_file")
                self.assertEqual(vocab["status"], "ok")
                self.assertFalse(vocab["details"]["hash_verified"])

                # With verify_hashes=True: vocab.json exact-size garbage fails SHA-256!
                r_hash = portable_check.check_portable(
                    root,
                    verify_hashes=True,
                    probe_runtime=False,
                    probe_external=False,
                    fonts_probe=_ok_fonts_probe(["Meiryo"]),
                )
                hash_models = {m["id"]: m for m in r_hash["models"]}
                vocab_h = hash_models["model_audio_vocab_json"]
                self.assertEqual(vocab_h["status"], "corrupted")
                self.assertEqual(vocab_h["details"]["reason"], "sha256_mismatch")
                self.assertTrue(vocab_h["details"]["hash_verified"])
                self.assertFalse(vocab_h["details"]["hash_match"])
                # Core workflow still ready even when optional AI models are corrupted
                self.assertTrue(r_hash["summary"]["core_ready"])

    def test_unreadable_directory_and_probe_failure_marked_unknown(self) -> None:
        """PermissionError on subdirectories or failing probes must report 'unknown' without crashing."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "locked_ws"
            _build_mini_workstation(root, include_models=True)
            locked_models = (root / "models").resolve()
            locked_ui = (root / "ui_vendor" / "PySide6").resolve()

            real_stat = os.stat
            real_scandir = os.scandir

            def _guarded_stat(p, *args, **kwargs):
                rp = Path(p).resolve()
                if rp == locked_models or locked_models in rp.parents:
                    raise PermissionError("Access denied to models")
                if rp == locked_ui or locked_ui in rp.parents:
                    raise PermissionError("Access denied to ui_vendor")
                return real_stat(p, *args, **kwargs)

            def _guarded_scandir(p, *args, **kwargs):
                rp = Path(p).resolve()
                if rp == locked_models or locked_models in rp.parents:
                    raise PermissionError("Access denied to models")
                return real_scandir(p, *args, **kwargs)

            def _failing_ffmpeg(_ff: Path, _root: Path) -> dict:
                return {"ok": False, "state": "unknown", "reason": "timeout"}

            with mock.patch("os.stat", side_effect=_guarded_stat), mock.patch(
                "os.scandir", side_effect=_guarded_scandir
            ):
                report = portable_check.check_portable(
                    root,
                    probe_runtime=True,
                    probe_external=False,
                    python_probe=_ok_py_probe(["CPUExecutionProvider"]),
                    ffmpeg_probe=_failing_ffmpeg,
                    fonts_probe=_ok_fonts_probe(["Meiryo"]),
                )

            by_id = {
                item["id"]: item
                for sec in ("core_required", "optional_features", "models")
                for item in report[sec]
            }
            self.assertEqual(by_id["qt_plugins"]["status"], "unknown")
            self.assertEqual(by_id["ffmpeg_libass"]["status"], "unknown")
            self.assertEqual(by_id["ffmpeg_libass"]["details"]["probe_reason"], "timeout")
            self.assertTrue(all(m["status"] == "unknown" for m in report["models"]))
            self.assertGreaterEqual(len(report["unknown"]), 12)
            self.assertFalse(report["summary"]["core_ready"])

    def test_missing_root_directory_and_cli_contract(self) -> None:
        """Verify CLI --help, real read-only check, overwrite guard, CJK/bracket output path, and missing root exit code."""
        py_exe = Path(sys.executable)
        script = Path(__file__).resolve().parent / "portable_check.py"

        # 1) --help
        help_proc = subprocess.run(
            [str(py_exe), "-X", "utf8", str(script), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn("--verify-hashes", help_proc.stdout)

        # 2) Real workstation read-only check + new output file in CJK/[brackets] path
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "[报告] 歌紡ぎ テスト"
            out_file = out_dir / "portable report.json"

            proc = subprocess.run(
                [
                    str(py_exe),
                    "-X",
                    "utf8",
                    str(script),
                    str(Path(__file__).resolve().parent),
                    "--output",
                    str(out_file),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("[portable_check]", proc.stderr)
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed["schema"], portable_check.SCHEMA)
            self.assertTrue(parsed["summary"]["core_ready"])
            self.assertTrue(out_file.is_file())
            saved = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["summary"], parsed["summary"])

            # Verify no host user profile path or absolute workstation drive path leaked
            raw_json = out_file.read_text(encoding="utf-8")
            user_profile = os.environ.get("USERPROFILE", "")
            if user_profile:
                self.assertNotIn(user_profile, raw_json)
            self.assertNotIn(str(Path(__file__).resolve().parent), raw_json)

            # 3) Refuses to overwrite existing --output file
            sentinel = '{"keep": true}\n'
            out_file.write_text(sentinel, encoding="utf-8")
            proc_dup = subprocess.run(
                [
                    str(py_exe),
                    "-X",
                    "utf8",
                    str(script),
                    str(Path(__file__).resolve().parent),
                    "--no-runtime-probe",
                    "--output",
                    str(out_file),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(proc_dup.returncode, 0)
            self.assertEqual(out_file.read_text(encoding="utf-8"), sentinel)

            # 4) Non-existent target directory returns non-zero exit code with valid JSON
            missing_dir = Path(tmp) / "does_not_exist_dir"
            proc_missing = subprocess.run(
                [str(py_exe), "-X", "utf8", str(script), str(missing_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertNotEqual(proc_missing.returncode, 0)
            parsed_missing = json.loads(proc_missing.stdout)
            self.assertFalse(parsed_missing["target"]["accessible"])
            self.assertFalse(parsed_missing["summary"]["core_ready"])

    def test_missing_core_module_not_masked_by_sibling_source_and_probe_env_isolated(self) -> None:
        """Missing core module/entry in candidate copy must fail even with sibling source & polluted env."""
        with tempfile.TemporaryDirectory() as tmp:
            sibling_src = Path(tmp) / "simulated_source_repo"
            candidate = Path(tmp) / "isolated_candidate"
            _build_mini_workstation(sibling_src, include_gpu=False, include_models=False)
            _build_mini_workstation(candidate, include_gpu=False, include_models=False)

            # Remove explicit hardcoded production files from the candidate copy while keeping
            # identical files intact in the sibling simulated source directory.
            removed_targets = ("启动歌紡ぎ.cmd", "delivery_audit.py", "mad/project_compare.py")
            for rel in removed_targets:
                (candidate / rel).unlink()
                self.assertTrue((sibling_src / rel).is_file())

            polluted_env = {
                "PYTHONPATH": str(sibling_src),
                "PYTHONHOME": str(sibling_src / "runtime"),
                "PYTHONSTARTUP": str(sibling_src / "startup.py"),
                "PYTHONUSERBASE": str(sibling_src / "userbase"),
                "VIRTUAL_ENV": str(sibling_src / "venv"),
                "CONDA_PREFIX": str(sibling_src / "conda"),
                "QT_PLUGIN_PATH": str(sibling_src / "ui_vendor" / "PySide6" / "plugins"),
                "QT_QPA_PLATFORM_PLUGIN_PATH": str(
                    sibling_src / "ui_vendor" / "PySide6" / "plugins" / "platforms"
                ),
                "IMAGEIO_FFMPEG_EXE": str(
                    sibling_src / "audio_vendor" / "imageio_ffmpeg" / "binaries" / "ffmpeg-win-x86_64-stub.exe"
                ),
                "PATH": f"{sibling_src / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
            }

            recorded_calls: list[tuple[list[str], str | None, dict[str, str]]] = []

            def _fake_subprocess_run(cmd, *args, **kwargs):
                env_passed = dict(kwargs.get("env") or {})
                recorded_calls.append((list(cmd), kwargs.get("cwd"), env_passed))
                exe_name = Path(cmd[0]).name.lower()
                if exe_name == "python.exe":
                    payload = {
                        "version": "3.13.14",
                        "runtime_in_root": True,
                        "modules": {
                            "PySide6": True,
                            "PIL": True,
                            "numpy": True,
                            "scipy": True,
                            "janome": True,
                            "pykakasi": True,
                            "jaconv": True,
                            "fontTools": True,
                            "imageio_ffmpeg": True,
                        },
                        "external_imports": [],
                        "onnx_providers": ["CPUExecutionProvider"],
                        "onnx_error": "",
                    }
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload) + "\n", stderr="")
                if "-version" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 9.0.2-test\n", stderr="")
                if "-filters" in cmd:
                    flt = (
                        " T.. ass               V->V       Render ASS subtitles\n"
                        " T.. subtitles         V->V       Render text subtitles\n"
                    )
                    return subprocess.CompletedProcess(cmd, 0, stdout=flt, stderr="")
                raise AssertionError(f"Unexpected subprocess command: {cmd}")

            # On Windows patch.dict clears the native environment on exit and
            # can drop unrelated empty Git variables. Only simulate the mapping.
            with mock.patch.object(os, "environ", {**os.environ, **polluted_env}):
                env_before = dict(os.environ)
                with mock.patch.object(portable_check.subprocess, "run", side_effect=_fake_subprocess_run):
                    report = portable_check.check_portable(
                        candidate,
                        probe_runtime=True,
                        probe_external=False,
                        fonts_probe=_ok_fonts_probe(["Meiryo"]),
                    )
                # Parent process environment must remain completely unchanged.
                self.assertEqual(dict(os.environ), env_before)

            # Real default python & ffmpeg probes ran with isolated child environment and -B flag.
            self.assertEqual(len(recorded_calls), 3)
            py_cmd, py_cwd, _ = recorded_calls[0]
            self.assertIn("-B", py_cmd)
            self.assertEqual(py_cwd, str(candidate))

            stripped_upper = {
                "PYTHONPATH",
                "PYTHONHOME",
                "PYTHONSTARTUP",
                "PYTHONUSERBASE",
                "VIRTUAL_ENV",
                "CONDA_PREFIX",
                "QT_PLUGIN_PATH",
                "QT_QPA_PLATFORM_PLUGIN_PATH",
                "IMAGEIO_FFMPEG_EXE",
            }
            for cmd, cwd, child_env in recorded_calls:
                self.assertEqual(cwd, str(candidate), cmd)
                upper_keys = {k.upper() for k in child_env}
                self.assertTrue(upper_keys.isdisjoint(stripped_upper), f"{cmd}: {upper_keys & stripped_upper}")
                self.assertEqual(child_env.get("PYTHONNOUSERSITE"), "1")
                self.assertEqual(child_env.get("PYTHONUTF8"), "1")
                self.assertEqual(child_env.get("QT_QPA_PLATFORM"), "offscreen")
                if os.name == "nt":
                    child_path = child_env.get("PATH", "")
                    self.assertNotIn(str(sibling_src), child_path)
                    self.assertNotIn("simulated_source_repo", child_path)

            # Candidate missing explicit production files must block core_ready and capabilities.
            self.assertFalse(report["summary"]["core_ready"])
            self.assertEqual(report["summary"]["status"], "incomplete")
            core_by_id = {item["id"]: item for item in report["core_required"]}
            self.assertEqual(core_by_id["key_files"]["status"], "missing")
            missing_items = core_by_id["key_files"]["details"]["missing_items"]
            for rel in removed_targets:
                self.assertIn(rel, missing_items)

            caps = {c["id"]: c for c in report["capabilities"]}
            for cid in (
                "core_workstation_gui",
                "lyric_proofing_and_ass",
                "ffmpeg_ass_render",
                "vocal_separation",
                "chorus_and_dereverb",
                "listening_proof_ctc",
                "mad_vision_analysis",
            ):
                self.assertEqual(caps[cid]["status"], "unavailable", cid)
                self.assertFalse(caps[cid]["available"], cid)

            # Serialized JSON must not leak temp directory, candidate path, or sibling source path.
            dumped = json.dumps(report, ensure_ascii=False)
            self.assertNotIn(str(Path(tmp)), dumped)
            self.assertNotIn(str(candidate), dumped)
            self.assertNotIn(str(sibling_src), dumped)
            self.assertNotIn("simulated_source_repo", dumped)

    def test_pth_escape_import_site_external_imports_and_empty_vendor_blocked(self) -> None:
        """_pth escape/import site, external module masking, and empty vendor dirs must fail cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "escaped_candidate"
            _build_mini_workstation(
                candidate,
                include_gpu=False,
                include_models=False,
                pth_lines=[
                    ".",
                    "Lib",
                    "DLLs",
                    "..",
                    "../vendor",
                    "../audio_vendor",
                    "../ui_vendor",
                    "../../simulated_source_repo",
                    "import site",
                ],
            )

            def _external_mask_probe(_py: Path, _root: Path) -> dict:
                return {
                    "ok": True,
                    "state": "ok",
                    "data": {
                        "version": "3.13.14",
                        "runtime_in_root": True,
                        "modules": {
                            "PySide6": False,
                            "PIL": True,
                            "numpy": True,
                            "scipy": True,
                            "janome": False,
                            "pykakasi": True,
                            "jaconv": True,
                            "fontTools": True,
                            "imageio_ffmpeg": True,
                        },
                        "external_imports": ["PySide6", "janome", "onnxruntime"],
                        "onnx_providers": [],
                        "onnx_error": "external_import_blocked",
                    },
                }

            report = portable_check.check_portable(
                candidate,
                probe_runtime=True,
                probe_external=False,
                python_probe=_external_mask_probe,
                ffmpeg_probe=_ok_ffmpeg_probe(True),
                fonts_probe=_ok_fonts_probe(["Meiryo"]),
            )
            self.assertFalse(report["summary"]["core_ready"])
            self.assertEqual(report["summary"]["status"], "incomplete")

            by_id = {
                item["id"]: item
                for sec in ("core_required", "optional_features")
                for item in report[sec]
            }
            self.assertEqual(by_id["portable_python"]["status"], "incompatible")
            self.assertTrue(by_id["portable_python"]["details"]["pth"]["has_parent_escape"])
            self.assertTrue(by_id["portable_python"]["details"]["pth"]["enables_site_packages"])
            self.assertEqual(by_id["qt_plugins"]["status"], "incompatible")
            self.assertTrue(by_id["qt_plugins"]["details"]["redirected"])
            self.assertEqual(by_id["core_vendor_libs"]["status"], "incompatible")
            self.assertEqual(by_id["core_vendor_libs"]["details"]["external_imports"], ["janome"])
            self.assertEqual(by_id["onnx_audio_runtime"]["status"], "incompatible")
            self.assertEqual(by_id["gpu_acceleration"]["status"], "incompatible")
            self.assertFalse(by_id["gpu_acceleration"]["details"]["fallback_to_cpu"])

            dumped = json.dumps(report, ensure_ascii=False)
            self.assertNotIn("simulated_source_repo", dumped)
            self.assertNotIn(str(Path(tmp)), dumped)

            # Emptying a required vendor package directory must be detected as missing (not ok).
            (candidate / "vendor" / "pykakasi" / "__init__.py").unlink()
            rep_empty = portable_check.check_portable(
                candidate,
                probe_runtime=False,
                probe_external=False,
                fonts_probe=_ok_fonts_probe(["Meiryo"]),
            )
            core_empty = {item["id"]: item for item in rep_empty["core_required"]}
            self.assertEqual(core_empty["core_vendor_libs"]["status"], "missing")
            self.assertIn("vendor/pykakasi", core_empty["core_vendor_libs"]["details"]["missing_packages"])

    def test_gpu_only_missing_vs_no_onnx_runtime_and_independent_core_capabilities(self) -> None:
        """Compare missing GPU package (CPU fallback) vs missing both CPU & GPU runtimes (no AI promise)."""
        tiny_catalog = [
            {
                "id": "model_audio_mdx_test",
                "name": "mdx.onnx",
                "rel_path": "models/mdx.onnx",
                "group": "audio",
                "label": "人声分离测试模型",
                "capability": "vocal_separation",
                "expected_size": 16,
                "expected_sha256": "",
            },
            {
                "id": "model_audio_kara_test",
                "name": "kara.onnx",
                "rel_path": "models/kara.onnx",
                "group": "audio",
                "label": "和声分离测试模型",
                "capability": "chorus_and_dereverb",
                "expected_size": 16,
                "expected_sha256": "",
            },
            {
                "id": "model_audio_ctc_test",
                "name": "ctc.onnx",
                "rel_path": "models/ctc.onnx",
                "group": "audio",
                "label": "听音核对测试模型",
                "capability": "listening_proof_ctc",
                "expected_size": 16,
                "expected_sha256": "",
            },
            {
                "id": "model_mad_vision_test",
                "name": "vision.onnx",
                "rel_path": "models/mad/vision.onnx",
                "group": "mad",
                "label": "MAD 视觉测试模型",
                "capability": "mad_vision_analysis",
                "expected_size": 16,
                "expected_sha256": "",
            },
        ]
        ai_cap_ids = (
            "vocal_separation",
            "chorus_and_dereverb",
            "listening_proof_ctc",
            "mad_vision_analysis",
        )
        core_cap_ids = (
            "core_workstation_gui",
            "lyric_proofing_and_ass",
            "ffmpeg_ass_render",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "runtime_degrade_ws"
            _build_mini_workstation(root, include_gpu=False, include_models=False)
            for spec in tiny_catalog:
                p = root / spec["rel_path"]
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"M" * 16)

            with mock.patch.object(portable_check, "_model_catalog", return_value=tiny_catalog):
                # Case 1: Only gpu_vendor missing; local CPU ONNX runtime present -> CPU fallback ready.
                rep_cpu_only = portable_check.check_portable(
                    root,
                    probe_runtime=True,
                    probe_external=True,
                    python_probe=_ok_py_probe(["CPUExecutionProvider"]),
                    ffmpeg_probe=_ok_ffmpeg_probe(True),
                    fonts_probe=_ok_fonts_probe(["Meiryo"]),
                    external_probe=_none_external_probe,
                )
                self.assertTrue(rep_cpu_only["summary"]["core_ready"])
                self.assertEqual(rep_cpu_only["summary"]["status"], "ready")
                opt_cpu = {item["id"]: item for item in rep_cpu_only["optional_features"]}
                self.assertEqual(opt_cpu["onnx_audio_runtime"]["status"], "ok")
                self.assertTrue(opt_cpu["onnx_audio_runtime"]["details"]["cpu_available"])
                self.assertEqual(opt_cpu["gpu_acceleration"]["status"], "missing")
                self.assertTrue(opt_cpu["gpu_acceleration"]["details"]["fallback_to_cpu"])
                self.assertEqual(opt_cpu["gpu_acceleration"]["details"]["gpu_providers"], [])
                self.assertIn("CPU", opt_cpu["gpu_acceleration"]["impact"])

                caps_cpu = {c["id"]: c for c in rep_cpu_only["capabilities"]}
                for cid in core_cap_ids:
                    self.assertEqual(caps_cpu[cid]["status"], "ready", cid)
                    self.assertTrue(caps_cpu[cid]["available"], cid)
                for cid in ai_cap_ids:
                    self.assertEqual(caps_cpu[cid]["status"], "ready", cid)
                    self.assertTrue(caps_cpu[cid]["available"], cid)
                    self.assertIn("CPU 模式", caps_cpu[cid]["notes"], cid)
                self.assertEqual(caps_cpu["gpu_acceleration"]["status"], "unavailable")
                self.assertIn("CPU 模式", caps_cpu["gpu_acceleration"]["notes"])

                # Case 2: Remove CPU ONNX runtime too (neither CPU nor GPU local ONNX present).
                shutil.rmtree(root / "audio_vendor" / "onnxruntime")
                for label, probe_providers in (
                    ("no_providers", []),
                    ("spoofed_external_gpu_providers", ["DmlExecutionProvider", "CPUExecutionProvider"]),
                ):
                    rep_no_ai = portable_check.check_portable(
                        root,
                        probe_runtime=True,
                        probe_external=True,
                        python_probe=_ok_py_probe(probe_providers),
                        ffmpeg_probe=_ok_ffmpeg_probe(True),
                        fonts_probe=_ok_fonts_probe(["Meiryo"]),
                        external_probe=_none_external_probe,
                    )
                    # Core workstation remains independently ready without AI runtimes.
                    self.assertTrue(rep_no_ai["summary"]["core_ready"], label)
                    self.assertEqual(rep_no_ai["summary"]["status"], "ready", label)

                    opt_no_ai = {item["id"]: item for item in rep_no_ai["optional_features"]}
                    self.assertEqual(opt_no_ai["onnx_audio_runtime"]["status"], "missing", label)
                    self.assertFalse(opt_no_ai["onnx_audio_runtime"]["details"]["cpu_available"], label)
                    self.assertIsNone(opt_no_ai["onnx_audio_runtime"]["details"]["providers"], label)
                    self.assertFalse(opt_no_ai["onnx_audio_runtime"]["details"]["audio_vendor_ort_present"], label)
                    self.assertFalse(opt_no_ai["onnx_audio_runtime"]["details"]["gpu_vendor_ort_present"], label)
                    self.assertEqual(opt_no_ai["gpu_acceleration"]["status"], "missing", label)
                    self.assertFalse(opt_no_ai["gpu_acceleration"]["details"]["fallback_to_cpu"], label)
                    self.assertEqual(opt_no_ai["gpu_acceleration"]["details"]["gpu_providers"], [], label)
                    self.assertNotIn("将以 CPU 模式运行", opt_no_ai["gpu_acceleration"]["impact"], label)

                    caps_no_ai = {c["id"]: c for c in rep_no_ai["capabilities"]}
                    for cid in core_cap_ids:
                        self.assertEqual(caps_no_ai[cid]["status"], "ready", f"{label}:{cid}")
                        self.assertTrue(caps_no_ai[cid]["available"], f"{label}:{cid}")
                    for cid in ai_cap_ids:
                        self.assertEqual(caps_no_ai[cid]["status"], "unavailable", f"{label}:{cid}")
                        self.assertFalse(caps_no_ai[cid]["available"], f"{label}:{cid}")
                    self.assertEqual(caps_no_ai["gpu_acceleration"]["status"], "unavailable", label)
                    self.assertNotIn("CPU 模式", caps_no_ai["gpu_acceleration"]["notes"], label)

                # Case 3: Missing Japanese fonts degrades subtitle render only; core GUI stays ready.
                rep_no_fonts = portable_check.check_portable(
                    root,
                    probe_runtime=True,
                    probe_external=False,
                    python_probe=_ok_py_probe([]),
                    ffmpeg_probe=_ok_ffmpeg_probe(True),
                    fonts_probe=_ok_fonts_probe([]),
                )
                self.assertTrue(rep_no_fonts["summary"]["core_ready"])
                self.assertEqual(rep_no_fonts["summary"]["status"], "degraded")
                caps_nf = {c["id"]: c for c in rep_no_fonts["capabilities"]}
                self.assertEqual(caps_nf["core_workstation_gui"]["status"], "ready")
                self.assertTrue(caps_nf["core_workstation_gui"]["available"])
                self.assertEqual(caps_nf["lyric_proofing_and_ass"]["status"], "ready")
                self.assertTrue(caps_nf["lyric_proofing_and_ass"]["available"])
                self.assertEqual(caps_nf["ffmpeg_ass_render"]["status"], "degraded")
                self.assertTrue(caps_nf["ffmpeg_ass_render"]["available"])
                for cid in ai_cap_ids:
                    self.assertEqual(caps_nf[cid]["status"], "unavailable", cid)


if __name__ == "__main__":
    unittest.main()
