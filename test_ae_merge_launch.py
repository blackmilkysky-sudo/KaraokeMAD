from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import nle_launcher
import nle_merge


class TestAeMergeLauncher(unittest.TestCase):
    def test_generated_merge_uses_separate_ae_instance(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            movie = root / "背景.mp4"
            movie.touch()
            lrc = root / "逐字.lrc"
            lrc.write_text("[00:00.10]月[00:00.50]光[00:01.00]\n", encoding="utf-8")
            # The shortcut applies to the generated signature, not a filename.
            candidate = root / "different-name.jsx"
            with patch.object(nle_merge, "_build_minimal_project_from_video") as make:
                from mad.project_ir import new_empty_project
                make.return_value = new_empty_project("launcher test")
                nle_merge.export_merged_ae_jsx(lrc, candidate, background_video=movie)
            exe = root / "AfterFX.exe"
            exe.touch()
            with patch.object(nle_launcher.sys, "platform", "win32"), patch.object(
                nle_launcher, "_is_process_running"
            ) as registry:
                result = nle_launcher.launch_tool("ae", candidate, executable=exe, dry_run=True)
            self.assertTrue(result["ok"])
            self.assertEqual(result["command"][1:], ["-m", "-r", str(candidate.resolve())])
            registry.assert_not_called()

    def test_ordinary_jsx_and_aep_keep_previous_behavior(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            exe = root / "AfterFX.exe"
            exe.touch()
            script = root / "MAD_with_Subtitles_AE.jsx"
            script.write_text("// Standalone or third-party script\n", encoding="utf-8")
            project = root / "普通工程.aep"
            project.touch()
            with patch.object(nle_launcher.sys, "platform", "win32"), patch.object(
                nle_launcher, "_is_process_running", return_value=True
            ):
                normal = nle_launcher.launch_tool("ae", script, executable=exe, dry_run=True)
                aep = nle_launcher.launch_tool("ae", project, executable=exe, dry_run=True)
            self.assertEqual(normal["command"][1:], ["-r", str(script.resolve())])
            self.assertEqual(aep["command"][1:], [str(project.resolve())])
            self.assertIn("正在运行", normal["message"])


if __name__ == "__main__":
    unittest.main()
