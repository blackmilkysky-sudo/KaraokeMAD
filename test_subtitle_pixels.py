"""Unit tests for subtitle_pixels (Task G · Actual 1920x1080 libass Pixel Bounds Checker)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import karaoke
import layout
import subtitle_pixels as sp


def _pick_available_font() -> str:
    for cand in ("Meiryo", "Yu Gothic", "MS Gothic", "Microsoft YaHei", "Arial", "Segoe UI"):
        if layout._find_font(cand, "Regular", 48) is not None:
            return cand
    return "Arial"


def _minimal_ass(events: list[str], *, font: str | None = None, size: int = 72) -> str:
    fn = font or _pick_available_font()
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Song,{fn},{size},&H00FFCD52,&H00FFFFFF,&H00452410,&H70000000,0,0,0,0,100,100,0,0,1,4,1,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    return header + "\n".join(events) + "\n"


class TestSubtitlePixels(unittest.TestCase):
    def test_centered_normal_and_dual_ruby(self) -> None:
        font = _pick_available_font()
        lrc = "[00:01.00]青[00:01.60]空[00:02.20]の[00:02.80]星[00:03.60]\n"
        ass_text, _notes = karaoke.make_ass(lrc, karaoke.Style(font=font, size=76, reading="both"))
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "[検証] 字幕 チェック"
            work.mkdir(parents=True, exist_ok=True)
            ass_file = work / "dual_ruby.ass"
            ass_file.write_text(ass_text, encoding="utf-8-sig")
            before_bytes = ass_file.read_bytes()
            sheet = work / "none.png"

            report = sp.inspect_subtitles(ass_file, margin=96, max_samples=8, sheet=sheet)
            self.assertEqual(ass_file.read_bytes(), before_bytes)  # Original ASS strictly read-only
            self.assertEqual(report["checked_count"], 1)
            self.assertEqual(report["uncovered_count"], 0)
            self.assertEqual(report["missing_fonts"], [])

            sample = report["samples"][0]
            self.assertIsNotNone(sample["role_bboxes"].get("body"))
            self.assertIsNotNone(sample["role_bboxes"].get("kana"))
            self.assertIsNotNone(sample["role_bboxes"].get("romaji"))
            # Kana sits above body; romaji sits below body
            self.assertLess(sample["role_bboxes"]["kana"]["top"], sample["role_bboxes"]["body"]["top"])
            self.assertGreater(sample["role_bboxes"]["romaji"]["bottom"], sample["role_bboxes"]["body"]["bottom"])
            # Centered short line has zero edge_touch / safe_area_exceed
            bad = [f for f in report["findings"] if f["code"] in ("edge_touch", "safe_area_exceed", "no_visible_glyph")]
            self.assertEqual(bad, [])

    def test_edge_touch_safe_area_and_collision_with_sheet(self) -> None:
        ass = _minimal_ass(
            [
                # Placed directly at left canvas border (x=4) -> touches left edge!
                r"Dialogue: 0,0:00:01.00,0:00:03.00,Song,,0,0,0,,{\an4\pos(0,540)}EDGE_TOUCH_TEST",
                # Two overlapping body lines at identical coordinate -> inter-line collision!
                r"Dialogue: 0,0:00:04.00,0:00:06.00,Song,,0,0,0,,{\an5\pos(960,540)}OVERLAP_LINE_ONE",
                r"Dialogue: 0,0:00:04.00,0:00:06.00,Song,,0,0,0,,{\an5\pos(960,540)}OVERLAP_LINE_TWO",
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            ass_file = Path(tmp) / "edge_and_collision.ass"
            ass_file.write_text(ass, encoding="utf-8")
            sheet_file = Path(tmp) / "issues.png"

            report = sp.inspect_subtitles(ass_file, margin=96, max_samples=10, sheet=sheet_file)
            codes = {f["code"] for f in report["findings"]}
            self.assertIn("edge_touch", codes)
            self.assertIn("collision", codes)
            edge_hit = next(f for f in report["findings"] if f["code"] == "edge_touch")
            # Must explicitly warn off-canvas overflow is not measurable
            self.assertIn("画面外像素不可见", edge_hit["message"])
            self.assertTrue(sheet_file.is_file())
            self.assertGreater(sheet_file.stat().st_size, 0)

            # Refuses to overwrite existing sheet
            with self.assertRaises(FileExistsError):
                sp.inspect_subtitles(ass_file, sheet=sheet_file)

    def test_long_line_autofit_vs_overflow(self) -> None:
        font = _pick_available_font()
        long_text = "永遠に響き渡るメロディを抱きしめて夜空の果てまで走り続ける約束の歌を今ここで"
        lrc = f"[00:01.00]{long_text}[00:04.00]\n"

        ass_fit, _ = karaoke.make_ass(lrc, karaoke.Style(font=font, size=96, fit=True, reading="none"))
        ass_nofit, _ = karaoke.make_ass(lrc, karaoke.Style(font=font, size=96, fit=False, reading="none"))

        with tempfile.TemporaryDirectory() as tmp:
            p_fit = Path(tmp) / "fit.ass"
            p_nofit = Path(tmp) / "nofit.ass"
            p_fit.write_text(ass_fit, encoding="utf-8")
            p_nofit.write_text(ass_nofit, encoding="utf-8")

            rep_fit = sp.inspect_subtitles(p_fit, margin=80, max_samples=4)
            rep_nofit = sp.inspect_subtitles(p_nofit, margin=80, max_samples=4)

            # With fit=True, line does NOT touch outer canvas edge
            self.assertFalse(any(f["code"] == "edge_touch" for f in rep_fit["findings"]))
            # Without fit, ultra-long line touches edge or exceeds safe area
            self.assertTrue(any(f["code"] in ("edge_touch", "safe_area_exceed") for f in rep_nofit["findings"]))

    def test_blank_pause_invisible_glyph_missing_font_and_max_samples_cap(self) -> None:
        missing_font = "UtatsumugiNonExistentFont_XYZ999"
        ass = _minimal_ass(
            [
                # Pure whitespace pause -> MUST NOT trigger no_visible_glyph
                r"Dialogue: 0,0:00:01.00,0:00:02.00,Song,,0,0,0,,{\an5\pos(960,540)}   ",
                # Non-empty glyph placed off-screen -> MUST trigger no_visible_glyph
                r"Dialogue: 0,0:00:03.00,0:00:04.00,Song,,0,0,0,,{\an5\pos(-600,540)}OFFSCREEN",
                # Extra normal events to test sampling cap
                r"Dialogue: 0,0:00:05.00,0:00:06.00,Song,,0,0,0,,{\an5\pos(960,540)}LINE_3",
                r"Dialogue: 0,0:00:07.00,0:00:08.00,Song,,0,0,0,,{\an5\pos(960,540)}LINE_4",
                r"Dialogue: 0,0:00:09.00,0:00:10.00,Song,,0,0,0,,{\an5\pos(960,540)}LINE_5",
            ],
            font=missing_font,
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "misc.ass"
            p.write_text(ass, encoding="utf-8")

            # Check all 5 samples first
            rep_all = sp.inspect_subtitles(p, margin=96, max_samples=10)
            self.assertIn(missing_font, rep_all["missing_fonts"])
            self.assertTrue(any("回退字体" in w for w in rep_all["warnings"]))
            no_vis = [f for f in rep_all["findings"] if f["code"] == "no_visible_glyph"]
            self.assertEqual(len(no_vis), 1)
            self.assertEqual(no_vis[0]["events"], [1])  # ONLY the offscreen line, NOT the whitespace pause!

            # Check max_samples cap reports checked vs uncovered counts and reason
            rep_cap = sp.inspect_subtitles(p, margin=96, max_samples=2)
            self.assertEqual(rep_cap["checked_count"], 2)
            self.assertEqual(rep_cap["uncovered_count"], 3)
            self.assertIn("max_samples=2", rep_cap["uncovered_reason"])

            # CLI --help & JSON stdout smoke check
            h = subprocess.run(
                [sys.executable, "-X", "utf8", str(Path(sp.__file__).resolve()), "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                creationflags=sp._CREATE_NO_WINDOW,
                timeout=15,
            )
            self.assertEqual(h.returncode, 0)
            self.assertIn("--max-samples", h.stdout)

            c = subprocess.run(
                [sys.executable, "-X", "utf8", str(Path(sp.__file__).resolve()), str(p), "--max-samples", "2"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                creationflags=sp._CREATE_NO_WINDOW,
                timeout=30,
            )
            self.assertEqual(c.returncode, 0, c.stderr)
            parsed_out = json.loads(c.stdout)
            self.assertEqual(parsed_out["checked_count"], 2)
            self.assertEqual(parsed_out["uncovered_count"], 3)


if __name__ == "__main__":
    unittest.main()
