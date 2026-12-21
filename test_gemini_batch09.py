"""Offline regression tests for Gemini Batch 09 (AA: startup/deps, AB: 3-version delivery, AC: release inventory).

Designed purely for isolated offline execution (no network, no real codecs, no external launches,
no user projects/settings/media, no real ZIP builds).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.error

import delivery
import model_kit
from tools import build_release
from tools.release_inventory import audit_inventory


ROOT = Path(__file__).resolve().parent


class _ChunkedCancelStream:
    """In-memory chunked stream that can trigger cancellation right after a chosen chunk."""

    def __init__(
        self,
        chunks: list[bytes],
        *,
        trigger_after: int | None = None,
        flag: list[bool] | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._idx = 0
        self._trigger_after = trigger_after
        self._flag = flag

    def __enter__(self) -> "_ChunkedCancelStream":
        return self

    def __exit__(self, *_exc) -> bool:
        return False

    def read(self, _size: int = -1) -> bytes:
        if self._idx >= len(self._chunks):
            return b""
        data = self._chunks[self._idx]
        self._idx += 1
        if self._trigger_after is not None and self._flag is not None and self._idx == self._trigger_after:
            self._flag[0] = True
        return data


class TestGeminiBatch09(unittest.TestCase):
    def test_aa_space_jp_dir_midstream_cancel_recovery_and_launcher_env_scrub(self) -> None:
        # 1. Both portable .cmd launchers quote %~dp0 for spaces and scrub all 10 host env vars
        for launcher_name in ("启动歌紡ぎ.cmd", "启动歌词助手.cmd"):
            script = (ROOT / launcher_name).read_text(encoding="utf-8")
            for required_line in (
                'set "PYTHONPATH="',
                'set "PYTHONHOME="',
                'set "PYTHONSTARTUP="',
                'set "PYTHONUSERBASE="',
                'set "PYTHONNOUSERSITE=1"',
                'set "VIRTUAL_ENV="',
                'set "CONDA_PREFIX="',
                'set "QT_PLUGIN_PATH="',
                'set "QT_QPA_PLATFORM_PLUGIN_PATH="',
                'set "IMAGEIO_FFMPEG_EXE="',
                'pushd "%~dp0"',
                '"%~dp0runtime\\pythonw.exe" -X utf8 "%~dp0app.py"',
                '"%~dp0runtime\\python.exe" -X utf8 "%~dp0app.py"',
            ):
                self.assertIn(required_line, script, f"{launcher_name} missing {required_line}")

        # 2. Mid-stream cancel inside a space + Japanese folder leaves zero temp residue and recovers cleanly
        m1_name = "part1.onnx"
        m1_bytes = b"ALPHA_MODEL_01" * 16  # 14 * 16 = 224 bytes
        m1_sha = hashlib.sha256(m1_bytes).hexdigest()

        m2_name = "part2.onnx"
        m2_c1 = b"BETA_CHUNK_ONE__" * 32  # 16 * 32 = 512 bytes
        m2_c2 = b"BETA_CHUNK_TWO__" * 32  # 16 * 32 = 512 bytes
        m2_bytes = m2_c1 + m2_c2  # 1024 bytes total
        m2_sha = hashlib.sha256(m2_bytes).hexdigest()

        primary_prefix = "https://primary.invalid/"
        mirror_prefix = "https://mirror.invalid/"
        fake_files = {
            m1_name: (primary_prefix, 224, m1_sha),
            m2_name: (primary_prefix, 1024, m2_sha),
        }
        fake_mirrors = {
            primary_prefix: (primary_prefix, mirror_prefix),
        }

        self.addCleanup(model_kit._check.cache_clear)
        with TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "歌紡ぎ テスト 09" / "models"
            models_dir.mkdir(parents=True)
            # Pre-existing corrupted m2 on disk must stay intact (not half-overwritten) on cancel
            corrupt_target = models_dir / m2_name
            corrupt_target.write_bytes(b"CORRUPT")

            cancel_flag = [False]
            phase1_urls: list[str] = []
            phase1_pcts: list[int] = []

            def _urlopen_phase1(req, timeout=45):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                phase1_urls.append(url)
                if url.endswith(m1_name):
                    return _ChunkedCancelStream([m1_bytes])
                if url.endswith(m2_name):
                    return _ChunkedCancelStream([m2_c1, m2_c2], trigger_after=1, flag=cancel_flag)
                raise AssertionError(f"Unexpected URL in phase 1: {url}")

            with (
                patch.object(model_kit, "FOLDER", models_dir),
                patch.object(model_kit, "FILES", fake_files),
                patch.object(model_kit, "MIRRORS", fake_mirrors),
                patch.object(model_kit, "urlopen", side_effect=_urlopen_phase1),
            ):
                self.assertEqual(model_kit.missing_models([m1_name, m2_name]), [m1_name, m2_name])
                self.assertAlmostEqual(model_kit.missing_size_mb([m1_name, m2_name]), 1248.0 / 1048576.0, places=9)

                with self.assertRaises(InterruptedError):
                    model_kit.install(
                        [m1_name, m2_name],
                        lambda pct, _msg: phase1_pcts.append(pct),
                        cancelled=lambda: cancel_flag[0],
                    )

                # Phase 1 post-cancel assertions: m1 ready, m2 untouched corrupt, mirror NOT attempted, zero temp files
                self.assertEqual(phase1_urls, [primary_prefix + m1_name, primary_prefix + m2_name])
                self.assertIn(50, phase1_pcts)  # 512 / 1024 == 50% reported before cancel
                self.assertTrue(model_kit.ready(m1_name))
                self.assertEqual((models_dir / m1_name).read_bytes(), m1_bytes)
                self.assertFalse(model_kit.ready(m2_name))
                self.assertEqual(corrupt_target.read_bytes(), b"CORRUPT")
                self.assertEqual(model_kit.missing_models([m1_name, m2_name]), [m2_name])
                self.assertAlmostEqual(model_kit.missing_size_mb([m1_name, m2_name]), 1024.0 / 1048576.0, places=9)
                self.assertEqual(sorted(p.name for p in models_dir.iterdir()), [m1_name, m2_name])

                # Phase 2 recovery: retry skips already-ready m1, falls back to mirror on m2, replaces corrupt m2
                phase2_urls: list[str] = []
                phase2_msgs: list[str] = []

                def _urlopen_phase2(req, timeout=45):
                    url = req.full_url if hasattr(req, "full_url") else str(req)
                    phase2_urls.append(url)
                    if url == primary_prefix + m2_name:
                        raise urllib.error.URLError("simulated primary outage")
                    if url == mirror_prefix + m2_name:
                        return _ChunkedCancelStream([m2_c1, m2_c2])
                    raise AssertionError(f"Unexpected URL in phase 2: {url}")

                with patch.object(model_kit, "urlopen", side_effect=_urlopen_phase2):
                    model_kit.install(
                        [m1_name, m2_name],
                        lambda _pct, msg: phase2_msgs.append(msg),
                        cancelled=lambda: False,
                    )

                self.assertEqual(phase2_urls, [primary_prefix + m2_name, mirror_prefix + m2_name])
                self.assertTrue(any("镜像" in m for m in phase2_msgs))
                self.assertTrue(model_kit.ready(m1_name))
                self.assertTrue(model_kit.ready(m2_name))
                self.assertEqual(corrupt_target.read_bytes(), m2_bytes)
                self.assertEqual(model_kit.missing_models([m1_name, m2_name]), [])
                self.assertEqual(model_kit.missing_size_mb([m1_name, m2_name]), 0.0)
                self.assertEqual(sorted(p.name for p in models_dir.iterdir()), [m1_name, m2_name])

    def test_ab_three_version_second_fails_or_cancels_keeps_existing_and_no_residue(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src"
            out = base / "deliveries"
            src.mkdir()
            out.mkdir()

            video = src / "master_video.mp4"
            video.write_bytes(b"VID")
            tracks: dict[str, Path] = {}
            for key in ("on", "off", "chorus"):
                p = src / f"{key}.wav"
                p.write_bytes(f"AUD_{key}".encode("ascii"))
                tracks[key] = p

            keep_note = out / "README_KEEP.txt"
            keep_note.write_bytes(b"KEEP_ORIGINAL_NOTE")
            prev_mp4 = out / "On Vocal.mp4"
            prev_mp4.write_bytes(b"PREVIOUS_MP4_OUTPUT")

            def _fake_stream_ends(_path, kinds, _cancelled=lambda: False):
                return [10.0] * len(kinds)

            # Case 1: 2nd of 3 versions (Off Vocal) fails mid-mux after On Vocal succeeded in staging
            muxed_fail: list[str] = []

            def _run_fail_second(args, _tmp_dir, _cancelled, on_time=None):
                target = Path(args[-1])
                muxed_fail.append(target.name)
                if target.name == "On Vocal.mkv":
                    target.write_bytes(b"STAGED_ON_COMPLETE")
                elif target.name == "Off Vocal.mkv":
                    target.write_bytes(b"PARTIAL_OFF_CORRUPT")
                    raise RuntimeError("simulated encoder failure on Off Vocal")
                else:
                    raise AssertionError(f"Unexpected 3rd version after 2nd failed: {target.name}")

            with (
                patch.object(delivery, "stream_ends", side_effect=_fake_stream_ends),
                patch.object(delivery, "_run", side_effect=_run_fail_second),
            ):
                with self.assertRaisesRegex(RuntimeError, "Off Vocal"):
                    delivery.deliver(video, tracks, out, fmt="mkv")

            self.assertEqual(muxed_fail, ["On Vocal.mkv", "Off Vocal.mkv"])
            self.assertEqual(sorted(p.name for p in out.iterdir()), ["On Vocal.mp4", "README_KEEP.txt"])
            self.assertEqual(keep_note.read_bytes(), b"KEEP_ORIGINAL_NOTE")
            self.assertEqual(prev_mp4.read_bytes(), b"PREVIOUS_MP4_OUTPUT")

            # Case 2: 2nd of 3 versions (Off Vocal) is cancelled mid-mux
            cancel_flag = [False]
            muxed_cancel: list[str] = []

            def _run_cancel_second(args, _tmp_dir, cancelled, on_time=None):
                target = Path(args[-1])
                muxed_cancel.append(target.name)
                if target.name == "On Vocal.mkv":
                    target.write_bytes(b"STAGED_ON_COMPLETE")
                elif target.name == "Off Vocal.mkv":
                    target.write_bytes(b"PARTIAL_OFF_CANCELLED")
                    cancel_flag[0] = True
                    if cancelled():
                        raise InterruptedError("已取消交付")
                else:
                    raise AssertionError(f"Unexpected 3rd version after cancel: {target.name}")

            with (
                patch.object(delivery, "stream_ends", side_effect=_fake_stream_ends),
                patch.object(delivery, "_run", side_effect=_run_cancel_second),
            ):
                with self.assertRaises(InterruptedError):
                    delivery.deliver(video, tracks, out, fmt="mkv", cancelled=lambda: cancel_flag[0])

            self.assertEqual(muxed_cancel, ["On Vocal.mkv", "Off Vocal.mkv"])
            self.assertEqual(sorted(p.name for p in out.iterdir()), ["On Vocal.mp4", "README_KEEP.txt"])
            self.assertEqual(keep_note.read_bytes(), b"KEEP_ORIGINAL_NOTE")
            self.assertEqual(prev_mp4.read_bytes(), b"PREVIOUS_MP4_OUTPUT")

            # Case 3: Late-appearing Off Vocal.mkv right before atomic publish rolls back On Vocal.mkv
            late_off = out / "Off Vocal.mkv"

            def _run_late_collision(args, _tmp_dir, _cancelled, on_time=None):
                target = Path(args[-1])
                target.write_bytes(f"STAGED_{target.name}".encode("utf-8"))
                if target.name == "Backing Vocals.mkv":
                    late_off.write_bytes(b"EXTERNAL_EXISTING_OFF_MKV")

            with (
                patch.object(delivery, "stream_ends", side_effect=_fake_stream_ends),
                patch.object(delivery, "_run", side_effect=_run_late_collision),
            ):
                with self.assertRaises(FileExistsError):
                    delivery.deliver(video, tracks, out, fmt="mkv")

            self.assertEqual(
                sorted(p.name for p in out.iterdir()),
                ["Off Vocal.mkv", "On Vocal.mp4", "README_KEEP.txt"],
            )
            self.assertEqual(late_off.read_bytes(), b"EXTERNAL_EXISTING_OFF_MKV")
            self.assertEqual(keep_note.read_bytes(), b"KEEP_ORIGINAL_NOTE")
            self.assertEqual(prev_mp4.read_bytes(), b"PREVIOUS_MP4_OUTPUT")

    def test_ac_release_inventory_non_mad_modules_nested_tests_and_path_redaction(self) -> None:
        expected_non_mad = {
            "atomic_files.py",
            "batch_projects.py",
            "delivery_audit.py",
            "kana_variants.py",
            "korean_review_state.py",
            "nico_style_transfer.py",
        }
        self.assertTrue(expected_non_mad <= build_release.REQUIRED_MODULES)
        self.assertNotIn("NON_MAD_AUDIT_20261221.md", build_release.GUIDES)
        self.assertNotIn("GEMINI_BATCH_09_HANDOFF.md", build_release.GUIDES)

        # Clean synthetic manifest with hand-calculated bucket totals (100+200+1100+500+400 = 2300 bytes)
        clean_entries = [
            ("app.py", 100),
            ("batch_projects.py", 200),
            ("models/vocab.json", 1100),
            ("runtime/python.exe", 500),
            ("启动歌紡ぎ.cmd", 400),
        ]
        clean_req = [
            "app.py",
            "batch_projects.py",
            "models/vocab.json",
            "runtime/python.exe",
            "启动歌紡ぎ.cmd",
        ]
        ok_report = audit_inventory(clean_entries, clean_req)
        self.assertTrue(ok_report["ok"], ok_report["errors"])
        self.assertEqual(ok_report["errors"], [])
        self.assertEqual(ok_report["warnings"], [])
        self.assertEqual(ok_report["total_files"], 5)
        self.assertEqual(ok_report["total_bytes"], 2300)
        self.assertEqual(ok_report["sizes"]["source"], {"files": 2, "bytes": 300})
        self.assertEqual(ok_report["sizes"]["models"], {"files": 1, "bytes": 1100})
        self.assertEqual(ok_report["sizes"]["runtimes"]["runtime"], {"files": 1, "bytes": 500})
        self.assertEqual(ok_report["sizes"]["runtimes_total"], {"files": 1, "bytes": 500})
        self.assertEqual(ok_report["sizes"]["other"], {"files": 1, "bytes": 400})

        # Polluted synthetic manifest catches missing required module, nested test, internal doc,
        # dev tool, runtime-tree cache file, and redacted personal absolute path
        dirty_entries = [
            ("app.py", 100),
            ("qt_ui/test_nested_leak.py", 64),
            ("docs/NON_MAD_AUDIT_20261221.md", 128),
            ("tools/run_tests.py", 96),
            ("vendor/Thumbs.db", 16),
            (r"D:\PrivateUser\KaraokeMAD-tests\secret_clip.mp4", 42),
        ]
        dirty_report = audit_inventory(dirty_entries, ["app.py", "batch_projects.py"])
        self.assertFalse(dirty_report["ok"])
        err_codes = {e["code"] for e in dirty_report["errors"]}
        warn_codes = {w["code"] for w in dirty_report["warnings"]}
        self.assertTrue(
            {"missing_required", "test_artifact", "cache_or_temp_artifact", "absolute_path"} <= err_codes
        )
        self.assertTrue({"internal_doc_included", "dev_tool_included"} <= warn_codes)
        dumped = json.dumps(dirty_report, ensure_ascii=False)
        self.assertNotIn("PrivateUser", dumped)
        self.assertNotIn("KaraokeMAD-tests", dumped)


if __name__ == "__main__":
    unittest.main()
