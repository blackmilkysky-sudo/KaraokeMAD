"""Unit tests for ae_lyrics (Task H · After Effects Editable Subtitle Layer Exporter)."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import ae_lyrics as ae


class TestAeLyricsTimeline(unittest.TestCase):
    """Tests for pure timeline & proportional width keyframe construction (Stage 1)."""

    def test_fast_same_row_preview_does_not_cover_previous_lyric(self):
        text = ("[01:07.97]声[01:09.85]\n[01:09.96]準[01:10.42]備[01:10.60]ＯＫ！[01:10.68]\n"
                "[01:11.04]来[01:11.30]い[01:11.44]\n")
        rows = ae.build_ae_timeline(text, fps=60)["lines"]
        self.assertEqual(rows[0]["y"], rows[2]["y"])
        self.assertLessEqual(rows[0]["end"], rows[2]["begin"])
        self.assertGreaterEqual(rows[0]["end"], 69.85)
        self.assertLess(rows[2]["begin"], rows[2]["start"])
        self.assertEqual(rows[1]["line_end"], 70.68)

    def test_inter_syllable_pause_holds_progress_and_line_end_time(self) -> None:
        # Run 1: "夢" [1.00..1.50], Pause "" [1.50..3.00], Run 2: "恋" [3.00..4.00]
        lrc = "[00:01.00]夢[00:01.50][00:03.00]恋[00:04.00]\n"
        plan = ae.build_ae_timeline(lrc, fps=60.0)
        self.assertEqual(len(plan["lines"]), 1)
        ln = plan["lines"][0]
        self.assertEqual(ln["start"], 1.0)
        self.assertEqual(ln["line_end"], 4.0)
        self.assertGreater(ln["end"], ln["line_end"])

        kfs = ln["keyframes"]
        # Find ratio at t=1.5 and t=3.0 (pause interval) -> MUST hold identical ratio!
        r_15 = next(k["ratio"] for k in kfs if abs(k["time"] - 1.5) < 1e-4)
        r_30 = next(k["ratio"] for k in kfs if abs(k["time"] - 3.0) < 1e-4)
        self.assertGreater(r_15, 0.0)
        self.assertLess(r_15, 1.0)
        self.assertAlmostEqual(r_15, r_30, places=5)
        # Reaches 1.0 at line_end=4.0 and holds to window end
        r_40 = next(k["ratio"] for k in kfs if abs(k["time"] - 4.0) < 1e-4)
        self.assertAlmostEqual(r_40, 1.0, places=5)
        self.assertAlmostEqual(kfs[-1]["ratio"], 1.0, places=5)
        self.assertEqual(kfs[-1]["time"], ln["end"])

    def test_non_monospace_proportional_prefix_width_not_uniform(self) -> None:
        # "i" is much narrower than "夢" / "W" -> progress after "i" must be strictly < 0.33 (not uniform 1/3!)
        lrc = "[00:01.00]i[00:02.00]W[00:03.00]夢[00:04.00]\n"
        plan = ae.build_ae_timeline(lrc, fps=60.0)
        kfs = plan["lines"][0]["keyframes"]
        r_after_i = next(k["ratio"] for k in kfs if abs(k["time"] - 2.0) < 1e-4)
        r_after_w = next(k["ratio"] for k in kfs if abs(k["time"] - 3.0) < 1e-4)
        width_i = r_after_i
        width_w = r_after_w - r_after_i
        width_kanji = 1.0 - r_after_w
        self.assertLess(width_i, width_w)
        self.assertLess(width_i, width_kanji)
        self.assertLess(width_i, 0.28)

    def test_cross_fps_seconds_invariance(self) -> None:
        lrc = "[00:01.25]青[00:01.80]空[00:02.45][00:03.10]へ[00:03.75]\n"
        p23 = ae.build_ae_timeline(lrc, fps=24000 / 1001)
        p30 = ae.build_ae_timeline(lrc, fps=30.0)
        p60 = ae.build_ae_timeline(lrc, fps=60.0)
        self.assertEqual(p23["lines"][0]["keyframes"], p30["lines"][0]["keyframes"])
        self.assertEqual(p30["lines"][0]["keyframes"], p60["lines"][0]["keyframes"])
        self.assertEqual(p23["lines"][0]["begin"], p60["lines"][0]["begin"])
        self.assertEqual(p23["lines"][0]["end"], p60["lines"][0]["end"])

    def test_singer_roles_dual_ruby_duplicates_and_unsupported_reading(self) -> None:
        lrc = (
            "[00:01.00]青空[00:02.50]\n"
            "[00:04.00]夢見鳥[00:06.00]\n"
            "[00:04.00]夢見鳥[00:06.00]\n"  # duplicate line at same timestamp preserved
        )
        roles = {
            "version": 1,
            "roles": [
                {"id": "lead", "name": "主唱", "before": "#FFFFFF", "after": "#52CDFF"},
                {"id": "duet", "name": "合唱", "before": "#FFF0F5", "after": "#FF6699"},
            ],
            "assignments": {"2": "duet"},
        }
        plan = ae.build_ae_timeline(lrc, reading="both", singer_roles=roles)
        self.assertEqual(len(plan["lines"]), 3)
        self.assertEqual(plan["lines"][0]["after"], "#52CDFF")
        self.assertEqual(plan["lines"][1]["after"], "#FF6699")
        self.assertEqual(plan["lines"][2]["after"], "#52CDFF")
        # Kana aligned to kanji & full-line romaji populated
        self.assertGreater(len(plan["lines"][0]["kana"]), 0)
        self.assertIsNotNone(plan["lines"][0]["romaji"])

        # Unsupported reading mode must raise explicit ValueError
        with self.assertRaises(ValueError):
            ae.build_ae_timeline(lrc, reading="vertical_unsupported")


class TestAeLyricsJsxGeneration(unittest.TestCase):
    """Tests for ExtendScript ES3 escaping, safety guarantees, and CLI (Stage 2)."""

    def test_es3_escaping_special_chars_and_nondestructive_syntax(self) -> None:
        special = 'Say "Hi" \\ \'単\' 夢見鳥\nLine2\tEnd'
        quoted = ae.es3_quote(special)
        self.assertTrue(quoted.startswith('"') and quoted.endswith('"'))
        self.assertIn('\\"', quoted)
        self.assertIn("\\\\", quoted)
        self.assertIn("\\r", quoted)
        self.assertIn("\\u5922", quoted)  # 夢 escaped as ASCII \u5922 for ES3 codepage safety
        self.assertNotIn("\n", quoted)

        lrc = '[00:01.00]Say "Hi" \\ 夢[00:03.00]\n'
        plan = ae.build_ae_timeline(lrc, fps=60.0)
        jsx = ae.render_ae_jsx(plan)

        # Must be strict ES3 (no let/const/arrow functions)
        self.assertNotRegex(jsx, r"\b(?:let|const)\s+[A-Za-z_]")
        self.assertNotIn("=>", jsx)
        # Must use undo group and independent comp; must NEVER save/close/clear/render user project
        self.assertIn("app.beginUndoGroup(", jsx)
        self.assertIn("app.endUndoGroup()", jsx)
        self.assertIn("proj.items.addComp(", jsx)
        self.assertNotIn("project.save", jsx)
        self.assertNotIn("project.close", jsx)
        self.assertNotIn("renderQueue", jsx)

    def test_write_ae_jsx_cli_and_overwrite_protection(self) -> None:
        lrc = "[00:01.00]空[00:01.50]の[00:02.00]星[00:03.00]\n"
        roles = {
            "version": 1,
            "roles": [{"id": "lead", "name": "主唱", "before": "#FFFFFF", "after": "#FF8800"}],
            "assignments": {"1": "lead"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "[AE] 夢見鳥 字幕"
            work.mkdir(parents=True, exist_ok=True)
            lrc_file = work / "song.lrc"
            roles_file = work / "roles.json"
            out_jsx = work / "subtitles.jsx"
            lrc_file.write_text(lrc, encoding="utf-8")
            roles_file.write_text(json.dumps(roles, ensure_ascii=False), encoding="utf-8")

            # CLI --help
            h = subprocess.run(
                [sys.executable, "-X", "utf8", str(Path(ae.__file__).resolve()), "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(h.returncode, 0)
            self.assertIn("--singer-roles", h.stdout)

            # CLI generate .jsx
            c = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(Path(ae.__file__).resolve()),
                    str(lrc_file),
                    str(out_jsx),
                    "--fps",
                    "60",
                    "--reading",
                    "both",
                    "--singer-roles",
                    str(roles_file),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(c.returncode, 0, c.stderr)
            meta = json.loads(c.stdout)
            self.assertEqual(meta["format"], "ae_extendscript_jsx")
            self.assertFalse(meta["verified_in_ae"])
            self.assertTrue(out_jsx.is_file())
            self.assertIn("KaraokeSweep", out_jsx.read_text(encoding="utf-8-sig"))

            # Refuses to overwrite existing .jsx (exit code != 0)
            c2 = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(Path(ae.__file__).resolve()),
                    str(lrc_file),
                    str(out_jsx),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertNotEqual(c2.returncode, 0)

    def test_inline_bracket_harmony_timeline_and_es3_jsx(self) -> None:
        lrc = (
            "[00:01.00]秘[00:01.50]め[00:02.00]た([00:02.50]見[00:03.00]て)[00:03.50]\n"
            "[00:04.00]空門蒼(CV.高森奈津美)[00:06.00]\n"
        )
        roles = {
            "version": 1,
            "roles": [
                {"id": "lead", "name": "主唱", "before": "#FFFFFF", "after": "#52CDFF"},
                {"id": "harmony", "name": "和声", "before": "#F3E8FF", "after": "#C084FC"},
            ],
            "assignments": {},
            "inline_harmony_role": "harmony",
        }
        plan = ae.build_ae_timeline(lrc, fps=60.0, reading="none", singer_roles=roles)
        ln0, ln1 = plan["lines"][0], plan["lines"][1]
        self.assertEqual(len(ln0["inline_spans"]), 1)
        sp = ln0["inline_spans"][0]
        self.assertEqual(sp["text"], "(見て)")
        self.assertGreater(sp["left_ratio"], 0.3)
        self.assertAlmostEqual(sp["right_ratio"], 1.0, places=3)
        self.assertEqual(sp["after"], "#C084FC")
        # Credit CV line has NO inline harmony spans
        self.assertEqual(ln1["inline_spans"], [])

        jsx = ae.render_ae_jsx(plan)
        self.assertIn("addSpanMasks", jsx)
        self.assertIn("_HarmonyBefore_", jsx)
        self.assertIn("_HarmonyAfter_", jsx)
        # Strict ES3 compliance preserved
        self.assertNotIn("const ", jsx)
        self.assertNotIn("let ", jsx)
        self.assertNotIn("=>", jsx)


if __name__ == "__main__":
    unittest.main()
